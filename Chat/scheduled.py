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
from Message.models import MediaResource, Message, MessageTypeChoice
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


def require_sender(user, chat, message_type):
    if chat.group:
        user.space.require_group_send_allowed(user)
    chat.require_user_message_allowed(user)
    Message.require_composer_capability(user, message_type)


def changed(item, was_public=False):
    # A change of audience must invalidate the *previous* recipients too.
    if item.visibility == 'private' and not was_public:
        UserStateEvent.emit(item.user, CHANGED, item.chat_id)
    else:
        UserStateEvent.emit_many(item.chat.active_members().values_list('user_id', flat=True),
                                 CHANGED, item.chat_id)


def preview(row, request):
    # Use the regular serializer only for resolved, visible attachments. Never
    # let a pending text trigger link parsing, notifications or activity awards.
    message = Message(chat=row.chat, user=row.user, type=row.message_type,
                      content=row.content, media_resource=row.media_resource)
    data = dict(type=row.message_type, content=row.content if row.message_type == MessageTypeChoice.TEXT else None)
    if row.sticker_id:
        data['payload'] = dict(kind='sticker', **row.sticker.jsonl(request=request))
    elif row.message_type != MessageTypeChoice.TEXT:
        data['payload'] = message._payload_for_type(request=request)
    else:
        options = row.reply_options or {}
        if options.get('reply_to_message_id'):
            target = Message.objects.filter(chat=row.chat, pk=options['reply_to_message_id']).first()
            if target:
                message.reply_to = target
                message.reply_excerpt = options.get('excerpt')
                data['reply_to'] = message._reply_to_payload(request)
        ids = Message.mention_user_ids_from_content(row.content)
        if ids:
            members = row.chat.active_members().filter(user_id__in=ids).select_related('user')
            data['mentions'] = [member.user.tiny_json() for member in members]
    return data


def report(request, chat):
    user = request.user
    now = timezone.now()
    policy = quota(user, now)
    hidden = ChatUserPreference.objects.filter(chat=chat, user=user, hide_scheduled_messages=True).exists()
    rows = ScheduledMessage.objects.filter(chat=chat, user__is_deleted=False).filter(
        Q(user=user, status__in=['pending', 'failed']) |
        Q(status='pending', visibility__in=['visible', 'reveal'],
          user_id__in=chat.active_members().values('user_id'))
    ).select_related('user', 'media_resource__asset', 'sticker').order_by('scheduled_at', 'id')
    items, authors = [], {}
    for row in rows:
        row.chat = chat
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
            **(preview(row, request) if mine or row.visibility == 'visible' else dict(content=None)),
        ))
    return response(dict(now=int(now.timestamp()), quota=policy, hidden=hidden, items=items))


def response(body=None, *, status=200, reason='OK'):
    result = JsonResponse(dict(identifier=reason, message=reason, code=status, body=body), status=status)
    result['Cache-Control'] = 'private, no-store'
    return result


def reject(reason, status=400):
    return response(status=status, reason='SCHEDULE@' + reason)


def retire(item, status):
    resource = item.media_resource
    item.status = status
    item.content = ''
    item.media_resource = item.sticker = item.reply_options = None
    item.version += 1
    item.save(update_fields=['status', 'content', 'version', 'media_resource', 'sticker', 'reply_options'])
    if resource:
        resource.recalculate_reference_count()
    changed(item)


def reply_target(chat, user, options):
    if not options or not options.get('reply_to_message_id'):
        return None
    target = Message.visible_for_user(chat, user).filter(pk=options['reply_to_message_id'], is_deleted=False).first()
    if not target:
        raise MessageErrors.REPLY_TARGET_INVALID
    return target


def deliver(item, user, chat):
    # Caller holds the reservation lock. Message, notifications and retirement
    # of the reservation commit together, even after a worker restart.
    require_sender(user, chat, item.message_type)
    options = item.reply_options or {}
    message = Message.create(chat=chat, user=user, message_type=item.message_type,
                             media_resource=item.media_resource, reply_to=reply_target(chat, user, options),
                             excerpt=options.get('excerpt'),
                             content=item.content, client_message_id='schedule-' + item.delivery_id.hex)
    if message._was_created:
        NotificationEvent.emit_message_notifications(message, actor=user)
    retire(item, 'sent')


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
        return report(request, conversation(request.user, chat_id))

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
        elif action == 'batch':
            # A multi-file selection gets one confirmation. Either all items
            # reserve their own credit, or none do, even on a stale quota.
            parts = data.get('items')
            if not isinstance(parts, list) or not 1 <= len(parts) <= YEAR_LIMIT:
                return reject('INVALID')
            with transaction.atomic():
                for part in parts:
                    if not isinstance(part, dict):
                        transaction.set_rollback(True)
                        return reject('INVALID')
                    result = mutate(request, chat, 'create', dict(
                        part, scheduled_at=data.get('scheduled_at'), visibility=data.get('visibility', 'private')))
                    if result is not None:
                        transaction.set_rollback(True)
                        return result
        elif action in ('create', 'edit', 'cancel', 'send'):
            result = mutate(request, chat, action, data)
            if result is not None:
                return result
        else:
            return reject('INVALID')
        return report(request, chat)


def valid_id(value):
    return type(value) is int and 0 < value < 2**63


def prepare(item, data, request):
    kind = item.message_type
    resource_id = data.get('resource_id')
    content = data.get('content', '')
    if not isinstance(content, str) or len(content) > 8192:
        raise MessageErrors.PAYLOAD_INVALID
    if kind != MessageTypeChoice.TEXT and ('reply_to_message_id' in data or 'excerpt' in data):
        raise MessageErrors.REPLY_TEXT_ONLY
    if kind in Message.MEDIA_KIND_BY_TYPE:
        if not valid_id(resource_id) or content:
            raise MessageErrors.MEDIA_ASSET_INVALID
        resource = MediaResource.objects.select_for_update().select_related('asset').filter(pk=resource_id).first()
        Message.validate_media_resource(item.user, kind, resource)
        item.media_resource = resource
        return
    if resource_id is not None:
        raise MessageErrors.MEDIA_ASSET_INVALID
    if kind == MessageTypeChoice.STICKER:
        item.sticker = Message.sticker_asset_for(item.user, content)
        item.content = json.dumps(dict(kind='sticker', asset_id=item.sticker_id), separators=(',', ':'))
    elif kind == MessageTypeChoice.LOCATION:
        item.content = Message.normalize_content(kind, content)
    elif kind == MessageTypeChoice.TEXT:
        item.content = Message.normalize_content(kind, content)
        check_user_text(request, item.content, ContentSafetyScene.COMMENT)
        if 'reply_to_message_id' in data or 'excerpt' in data:
            if not valid_id(data.get('reply_to_message_id')):
                raise MessageErrors.REPLY_TARGET_INVALID
            item.reply_options = dict(reply_to_message_id=data['reply_to_message_id'])
            target = reply_target(item.chat, item.user, item.reply_options)
            if 'excerpt' in data:
                if not isinstance(data['excerpt'], dict):
                    raise MessageErrors.PAYLOAD_INVALID
                item.reply_options['excerpt'] = target.verify_excerpt(data['excerpt'])
    else:
        raise MessageErrors.TYPE_INVALID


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
        kind = data.get('type', MessageTypeChoice.TEXT)
        if type(kind) is not int or kind not in (*Message.MEDIA_KIND_BY_TYPE, MessageTypeChoice.TEXT,
                                                  MessageTypeChoice.LOCATION, MessageTypeChoice.STICKER):
            return reject('INVALID')
        item = ScheduledMessage(user=user, chat=chat, request_id=request_id, message_type=kind)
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
            retire(item, 'cancelled')
            return

    now = timezone.now()
    policy = quota(user, now)
    if not policy['vip']:
        return reject('VIP', 403)
    if action == 'send':
        deliver(item, user, chat)
        return
    require_sender(user, chat, item.message_type)
    scheduled_at = data.get('scheduled_at')
    if type(scheduled_at) is not int or not now.timestamp() < scheduled_at <= policy['latest']:
        return reject('TIME')
    visibility = data.get('visibility', 'private')
    if visibility not in ('private', 'visible', 'reveal'):
        return reject('INVALID')
    if action == 'create':
        previous = ScheduledMessage.objects.filter(user=user, request_id=request_id).first()
        if not previous and not policy['remaining']:
            return reject('LIMIT', 409)
        prepare(item, data, request)
        if previous:
            if (previous.status == 'pending' and previous.visibility == visibility
                    and previous.scheduled_at.timestamp() == scheduled_at
                    and all(getattr(previous, key) == getattr(item, key) for key in (
                        'chat_id', 'message_type', 'content', 'media_resource_id', 'sticker_id', 'reply_options'))):
                return
            return reject('STALE', 409)
        item.created_at = now
    else:
        # Attachments and the original quote are immutable when rescheduling.
        if any(key in data for key in ('type', 'resource_id', 'reply_to_message_id', 'excerpt')):
            return reject('INVALID')
        if item.message_type == MessageTypeChoice.TEXT:
            prepare(item, data, request)
        elif data.get('content'):
            return reject('INVALID')
        item.version += 1
    item.visibility = visibility
    item.scheduled_at = item.next_attempt_at = datetime.fromtimestamp(scheduled_at, tz=BEIJING)
    item.status = 'pending'
    item.attempts = 0
    item.save()
    if item.media_resource_id:
        item.media_resource.recalculate_reference_count()
    changed(item, was_public)
