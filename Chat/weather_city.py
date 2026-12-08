import json
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.views import View

from Activity.record_shop import decorate_message
from Chat.models import Chat, ChatPurposeChoice, ChatUserPreference
from Chat.research import fail
from Message.models import Message, MessageEvent, MessageEventTypeChoice, MessageTypeChoice
from Message.validators import MessageErrors
from User.home_city import city_weather, place_payload
from User.home_city_views import _body, _private_result
from utils import auth


CITY_REQUEST_EVENT = 'weather_city_request'
CITY_REQUEST_PREFIX = '{"kind":"system","event":"weather_city_request",'


def latest_share(chat_id, user_id):
    return Message.objects.filter(
        Q(type=MessageTypeChoice.WEATHER_CITY_REQUEST) | Q(type=MessageTypeChoice.SYSTEM, content__startswith=CITY_REQUEST_PREFIX),
        chat_id=chat_id, user_id=user_id, content__contains='"weather_city_status":"shared"',
    ).order_by('-id')


def shared_city_name(message, payload, viewer):
    city_id = payload.pop('weather_city_id', '')
    if payload.get('weather_city_status') != 'shared' or getattr(viewer, 'pk', None) not in (
        message.user_id, payload.get('weather_city_recipient_id'),
    ):
        return None
    if not city_id:
        # Only the most recent old share has a known city.
        latest_id = latest_share(message.chat_id, message.user_id).values_list('id', flat=True).first()
        if latest_id == message.pk:
            city_id = preferences(message.chat, message.user).get('shared', '')
    city = place_payload(city_id, viewer.language)
    return city.get('city', city['region']) if city else None


def visible_chat(user, chat_id, *, lock=False):
    chats = Chat.objects.select_for_update() if lock else Chat.objects
    chat = chats.filter(pk=chat_id, space_id=user.space_id, is_deleted=False).exclude(purpose=ChatPurposeChoice.SUBMISSION).first()
    return chat if chat and chat.has_active_member(user) else None


def direct_peer(chat, user):
    if chat.direct and chat.purpose == ChatPurposeChoice.NORMAL:
        return chat.active_members().exclude(user_id=user.pk).first()
    return None


def preferences(chat, user):
    return ChatUserPreference.objects.filter(chat=chat, user=user).values_list('weather_city', flat=True).first() or {}


def save(chat, user, value):
    preference = ChatUserPreference.ensure(chat, user)
    preference.weather_city = value
    preference.save(update_fields=['weather_city', 'updated_at'])


@transaction.atomic
def recall_city_request(message, user):
    chat = visible_chat(user, message.chat_id, lock=True)
    if chat is None:
        raise MessageErrors.NOT_A_MEMBER
    message = Message.objects.select_for_update().filter(pk=message.pk, is_deleted=False).first()
    if message is None:
        raise MessageErrors.NOT_EXISTS
    if message.user_id != user.pk:
        raise MessageErrors.NOT_OWNER
    if message.pins.exists():
        raise MessageErrors.MESSAGE_LOCKED
    window = Message.VIP_RECALL_WINDOW if user.is_permanent_vip else timedelta(minutes=2)
    if timezone.now() - message.created_at > window:
        raise MessageErrors.RECALL_WINDOW_EXPIRED
    message.remove()
    value = preferences(chat, user)
    if value.get('pending') == message.pk:
        value.pop('pending')
        value.pop('apply', None)
        save(chat, user, value)
    Message.create_system(chat, user, 'message_recalled')


def report(chat, user, value, *, live=False):
    language = user.language
    source = value.get('source', 'self')
    shared = place_payload(value.get('shared', ''), language) if chat.direct else None
    if source == 'shared' and shared is None:
        source = 'self'
    place_id = {'self': user.home_city_id, 'custom': value.get('custom', ''), 'shared': shared and shared['id']}[source]
    city = place_payload(place_id or '', language)
    return {
        'source': source,
        'city': city,
        'shared_city': shared,
        'pending_request_id': value.get('pending'),
        'weather': city_weather(place_id) if live and city else None,
    }


class ChatWeatherCityView(View):
    @auth.require_user
    def get(self, request, chat_id):
        chat = visible_chat(request.user, chat_id)
        if chat is None:
            return fail('weather_chat_unavailable', 404)
        return _private_result(report(chat, request.user, preferences(chat, request.user), live=request.GET.get('live') == '1'))

    @auth.require_user
    def post(self, request, chat_id):
        body = _body(request)
        source, place_id = body.get('source'), body.get('city_id')
        if set(body) - {'source', 'city_id'} or source not in ('self', 'custom', 'shared'):
            return fail('weather_city_invalid')
        if source == 'custom' and (not isinstance(place_id, str) or not place_payload(place_id, request.user.language)):
            return fail('weather_city_invalid')
        with transaction.atomic():
            chat = visible_chat(request.user, chat_id, lock=True)
            if chat is None:
                return fail('weather_chat_unavailable', 404)
            value = preferences(chat, request.user)
            if source == 'shared' and (not chat.direct or not value.get('shared')):
                return fail('weather_city_unavailable', 409)
            value.update(source=source, apply=False)
            if source == 'custom':
                value['custom'] = place_id
            save(chat, request.user, value)
        return _private_result(report(chat, request.user, value))


class ChatWeatherRequestView(View):
    @auth.require_user
    def post(self, request, chat_id):
        with transaction.atomic():
            chat = visible_chat(request.user, chat_id, lock=True)
            peer = direct_peer(chat, request.user) if chat else None
            if peer is None:
                return fail('weather_chat_unavailable', 404)
            chat.require_user_message_allowed(request.user)
            value = preferences(chat, request.user)
            pending = value.get('pending')
            message = Message.objects.filter(pk=pending, chat=chat, user=request.user, is_deleted=False).first() if pending else None
            if message is None:
                payload = dict(kind=CITY_REQUEST_EVENT, weather_city_recipient_id=peer.user_id, weather_city_status='pending')
                message = Message.objects.create(chat=chat, user=request.user, type=MessageTypeChoice.WEATHER_CITY_REQUEST,
                                                 content=json.dumps(payload, separators=(',', ':')))
                decorate_message(message)
                MessageEvent.record_created(message)
                Chat.objects.filter(pk=chat.pk).update(last_chat_at=message.created_at)
                value.update(pending=message.pk, apply=True)
                save(chat, request.user, value)
        return _private_result({'message': message.jsonl(request)})


class ChatWeatherResponseView(View):
    @auth.require_user
    def post(self, request, chat_id, message_id):
        body = _body(request)
        action = body.get('action')
        if set(body) - {'action', 'city_id'} or action not in ('decline', 'home', 'location'):
            return fail('weather_city_invalid')
        with transaction.atomic():
            chat = visible_chat(request.user, chat_id, lock=True)
            peer = direct_peer(chat, request.user) if chat else None
            if peer is None:
                return fail('weather_chat_unavailable', 404)
            message = Message.objects.select_for_update().filter(
                pk=message_id, chat=chat, user_id=peer.user_id, is_deleted=False,
            ).first()
            payload = Message._parse_payload(message.content) if message and message.is_weather_city_request else {}
            if payload.get('weather_city_recipient_id') != request.user.pk or not message.is_visible_to(request.user):
                return fail('weather_request_unavailable', 404)
            if payload.get('weather_city_status') != 'pending':
                return fail('weather_request_answered', 409)
            value = preferences(chat, peer.user)
            if value.get('pending') != message.pk:
                return fail('weather_request_unavailable', 404)
            city_id = ''
            if action != 'decline':
                city_id = body.get('city_id')
                if action == 'home' and city_id != request.user.home_city_id:
                    return fail('weather_city_changed', 409)
                if not isinstance(city_id, str) or not place_payload(city_id, request.user.language):
                    return fail('weather_city_invalid')
            if city_id:
                if value.get('shared') and not value.get('shared_request'):
                    earlier = latest_share(chat.pk, peer.user_id).first()
                    earlier_payload = Message._parse_payload(earlier.content) if earlier else {}
                    if earlier and not earlier_payload.get('weather_city_id'):
                        earlier_payload['weather_city_id'] = value['shared']
                        earlier.content = json.dumps(earlier_payload, ensure_ascii=False, separators=(',', ':'))
                        earlier.save(update_fields=['content'])
                value['shared'] = city_id
                value['shared_request'] = message.pk
                payload['weather_city_id'] = city_id
                if value.get('apply'):
                    value['source'] = 'shared'
            value.pop('pending')
            value.pop('apply', None)
            save(chat, peer.user, value)
            payload['weather_city_status'] = 'shared' if city_id else 'declined'
            message.content = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            message.save(update_fields=['content'])
            MessageEvent.objects.create(message=message, chat=chat, actor=request.user, type=MessageEventTypeChoice.UPDATED)
            response = Message.create_invitation_response(message, request.user, 'city', payload['weather_city_status'])
        return _private_result({'message': message.jsonl(request), 'response_message': response.jsonl(request)})
