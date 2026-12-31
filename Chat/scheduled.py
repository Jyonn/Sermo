"""Conversation reservations. Only deliver() may enter the message timeline."""
import json
import logging
from datetime import datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views import View
from smartdjango import Error

from Activity.record_shop import equipped_message_bubble
from Chat.models import Chat, ChatPurposeChoice, ChatUserPreference, ScheduledMessage
from Message.models import Message, MessageTypeChoice
from Message.validators import MessageErrors
from User.models import NotificationEvent, User, UserStateEvent, UserStateEventKindChoice
from utils import auth
from utils.content_safety import check_user_text, ContentSafetyScene

logger = logging.getLogger(__name__)
BEIJING = ZoneInfo('Asia/Shanghai')
CHANGED = UserStateEventKindChoice.SCHEDULED_CHANGED
YEAR_LIMIT = 10


def quota(user, now):
    local = now.astimezone(BEIJING)
    start = datetime(local.year, 1, 1, tzinfo=BEIJING)
    used = ScheduledMessage.objects.filter(
        user=user, created_at__gte=start, created_at__lt=start.replace(year=start.year + 1),
    ).exclude(status='cancelled').count()
    try:
        latest = local.replace(year=local.year + 1)
    except ValueError:  # Feb 29
        latest = local.replace(year=local.year + 1, day=28)
    return dict(vip=user.is_permanent_vip, year=start.year, limit=YEAR_LIMIT,
                remaining=max(0, YEAR_LIMIT - used), latest=int(latest.timestamp()),
                max_length=Message.vldt.MAX_CONTENT_LENGTH)


def conversation(user, chat_id):
    chat = Chat.objects.filter(pk=chat_id, space_id=user.space_id, is_deleted=False,
                               purpose=ChatPurposeChoice.NORMAL).first()
    if not chat or user.is_deleted or not chat.has_active_member(user):
        raise MessageErrors.NOT_A_MEMBER
    user.space.require_chat_enabled()
    if chat.group:
        user.space.require_group_join_allowed(user)
    return chat


def require_sender(user, chat):
    if chat.group:
        user.space.require_group_send_allowed(user)
    chat.require_user_message_allowed(user)
    user.require_capability('chat.message.send.text')


def changed(item, was_public=False):
    # A change of audience must invalidate the *previous* recipients too.
    if item.visibility == 'private' and not was_public:
        UserStateEvent.emit(item.user, CHANGED, item.chat_id)
    else:
        UserStateEvent.emit_many(item.chat.active_members().values_list('user_id', flat=True),
                                 CHANGED, item.chat_id)


def report(user, chat):
    now = timezone.now()
    policy = quota(user, now)
    hidden = ChatUserPreference.objects.filter(chat=chat, user=user, hide_scheduled_messages=True).exists()
    rows = ScheduledMessage.objects.filter(chat=chat, user__is_deleted=False).filter(
        Q(user=user, status__in=['pending', 'failed']) |
        Q(status='pending', visibility__in=['visible', 'reveal'],
          user_id__in=chat.active_members().values('user_id'))
    ).select_related('user').order_by('scheduled_at', 'id')
    items, authors = [], {}
    for row in rows:
        mine = row.user_id == user.pk
        if row.user_id not in authors:
            author = row.user.tiny_json()
            # Preview the equipped style without awarding activity items or
            # advancing the album chain of real messages.
            preference = equipped_message_bubble(chat, row.user)
            if preference:
                artist = preference.equipped
                portrait = preference.progress.space_activity.campaign.config.get('portraits', {}).get(artist)
                if portrait:
                    author['record_shop'] = dict(artist=artist, portrait=portrait)
            authors[row.user_id] = author
        items.append(dict(
            id=row.pk, author=authors[row.user_id], mine=mine, visibility=row.visibility,
            scheduled_at=int(row.scheduled_at.timestamp()), version=row.version, status=row.status,
            content=row.content if mine or row.visibility == 'visible' else None,
        ))
    return response(dict(now=int(now.timestamp()), quota=policy, hidden=hidden, items=items))


def response(body=None, *, status=200, reason='OK'):
    result = JsonResponse(dict(identifier=reason, message=reason, code=status, body=body), status=status)
    result['Cache-Control'] = 'private, no-store'
    return result


def reject(reason, status=400):
    return response(status=status, reason='SCHEDULE@' + reason)


def deliver(item, user, chat):
    # Caller holds the reservation lock. Message, notifications and retirement
    # of the reservation commit together, even after a worker restart.
    require_sender(user, chat)
    message = Message.create(chat=chat, user=user, message_type=MessageTypeChoice.TEXT,
                             content=item.content, client_message_id='schedule-' + item.delivery_id.hex)
    if message._was_created:
        NotificationEvent.emit_message_notifications(message, actor=user)
    item.status = 'sent'
    item.content = ''
    item.version += 1
    item.save(update_fields=['status', 'content', 'version'])
    changed(item)


@transaction.atomic
def dispatch(item_id):
    item = ScheduledMessage.objects.select_for_update().filter(
        pk=item_id, status='pending', next_attempt_at__lte=timezone.now(),
    ).first()
    if not item:
        return
    try:
        with transaction.atomic():
            chat = conversation(item.user, item.chat_id)
            if item.user.is_permanent_vip:
                deliver(item, item.user, chat)
                return
    except Error:
        # Lost membership, revoked capabilities or a mute require sender action.
        pass
    except Exception:
        logger.exception('Delivery failed for reservation %s', item_id)
        if item.attempts < 3:
            item.next_attempt_at = timezone.now() + timedelta(seconds=(5, 30, 120)[item.attempts])
            item.attempts += 1
            item.save(update_fields=['attempts', 'next_attempt_at'])
            return
    item.status = 'failed'
    item.version += 1
    item.save(update_fields=['status', 'version'])
    changed(item)


def dispatch_batch(size=100):
    ids = list(ScheduledMessage.objects.filter(status='pending', next_attempt_at__lte=timezone.now())
               .order_by('next_attempt_at', 'id').values_list('pk', flat=True)[:size])
    for pk in ids:
        dispatch(pk)
    return len(ids)


class ScheduledMessagesView(View):
    @auth.require_user
    def get(self, request, chat_id):
        return report(request.user, conversation(request.user, chat_id))

    @auth.require_user
    def post(self, request, chat_id):
        user = request.user
        chat = conversation(user, chat_id)
        try:
            data = json.loads(request.body)
        except (ValueError, UnicodeDecodeError):
            return reject('INVALID')
        if not isinstance(data, dict):
            return reject('INVALID')
        action = data.get('action')
        if action == 'hide' and isinstance(data.get('hidden'), bool):
            with transaction.atomic():
                pref = ChatUserPreference.ensure(chat, user)
                pref.hide_scheduled_messages = data['hidden']
                pref.save(update_fields=['hide_scheduled_messages', 'updated_at'])
                UserStateEvent.emit(user, CHANGED, chat.pk)
        elif action in ('create', 'edit', 'cancel', 'send'):
            result = mutate(request, chat, action, data)
            if result is not None:
                return result
        else:
            return reject('INVALID')
        return report(user, chat)


@transaction.atomic
def mutate(request, chat, action, data):
    user = request.user
    was_public = False
    if action == 'create':
        try:
            request_id = UUID(str(data.get('request_id')))
        except ValueError:
            return reject('INVALID')
        # Serialize quota checks across all conversations and devices.
        user = User.objects.select_for_update().get(pk=user.pk, is_deleted=False)
        previous = ScheduledMessage.objects.filter(user=user, request_id=request_id).first()
        if previous:
            if (previous.chat_id == chat.id and previous.status == 'pending'
                    and previous.content == str(data.get('content')).strip()
                    and previous.visibility == data.get('visibility', 'private')
                    and previous.scheduled_at.timestamp() == data.get('scheduled_at')):
                return
            return reject('STALE', 409)
        item = ScheduledMessage(user=user, chat=chat, request_id=request_id)
    else:
        if type(data.get('id')) is not int or not 0 < data['id'] < 2**63:
            return reject('INVALID')
        item = ScheduledMessage.objects.select_for_update().filter(
            pk=data['id'], chat=chat, user=user, status__in=['pending', 'failed'],
        ).first()
        if not item or item.version != data.get('version'):
            return reject('STALE', 409)
        was_public = item.visibility != 'private'
        if action == 'cancel':
            item.status = 'cancelled'
            item.content = ''
            item.version += 1
            item.save(update_fields=['status', 'content', 'version'])
            changed(item)
            return

    now = timezone.now()
    policy = quota(user, now)
    if not policy['vip']:
        return reject('VIP', 403)
    if action == 'send':
        deliver(item, user, chat)
        return
    require_sender(user, chat)
    if action == 'create' and not policy['remaining']:
        return reject('LIMIT', 409)
    scheduled_at = data.get('scheduled_at')
    if type(scheduled_at) is not int or not now.timestamp() < scheduled_at <= policy['latest']:
        return reject('TIME')
    visibility = data.get('visibility', 'private')
    if visibility not in ('private', 'visible', 'reveal') or not isinstance(data.get('content'), str):
        return reject('INVALID')
    content = Message.normalize_content(MessageTypeChoice.TEXT, data['content'])
    check_user_text(request, content, ContentSafetyScene.COMMENT)
    if action == 'create':
        item.created_at = now
    else:
        item.version += 1
    item.content = content
    item.visibility = visibility
    item.scheduled_at = item.next_attempt_at = datetime.fromtimestamp(scheduled_at, tz=BEIJING)
    item.status = 'pending'
    item.attempts = 0
    item.save()
    changed(item, was_public)
