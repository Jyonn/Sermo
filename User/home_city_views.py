import json
import math

from django.db import transaction
from django.http import JsonResponse
from django.utils.translation import gettext_lazy as _
from django.views import View
from smartdjango import Code, Error

from Chat.models import Chat, ChatPurposeChoice, ChatTypeChoice
from User.home_city import WEATHER_BACKGROUND_STYLES, WEATHER_FRAME_STYLES, city_weather, locate_place, place_payload, search_places
from User.models import User
from utils import auth


INVALID = Error(message=_('Invalid city or location'), code=Code.BadRequest)


def _body(request):
    try:
        value = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise INVALID
    if not isinstance(value, dict):
        raise INVALID
    return value


def _private_result(value):
    response = JsonResponse({'message': 'OK', 'code': 200, 'identifier': 'OK', 'body': value})
    response['Cache-Control'] = 'private, no-store'
    return response


class HomeCityView(View):
    @auth.require_user
    def get(self, request):
        return search_places(request.GET.get('q', '').strip()[:80], request.user.language)

    @auth.require_user
    def post(self, request):
        place_id = _body(request).get('id')
        if not isinstance(place_id, str) or not place_payload(place_id, request.user.language):
            raise INVALID
        User.objects.filter(pk=request.user.pk).update(home_city_id=place_id)
        request.user.home_city_id = place_id
        return request.user.json_me()

    @auth.require_user
    def delete(self, request):
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            fields = ['home_city_id']
            user.home_city_id = ''
            if user.avatar_frame_style in WEATHER_FRAME_STYLES:
                user.avatar_frame_style = 'none'
                fields.append('avatar_frame_style')
            if user.chat_background_theme in WEATHER_BACKGROUND_STYLES:
                user.chat_background_theme = 'default'
                fields.append('chat_background_theme')
            user.save(update_fields=fields)
        return user.json_me()


class HomeCityLocationView(View):
    @auth.require_user
    def post(self, request):
        body = _body(request)
        coordinates = (body.get('latitude'), body.get('longitude'))
        if not all(type(value) in (int, float) and abs(value) <= bound and math.isfinite(value)
                   for value, bound in zip(coordinates, (90, 180))):
            raise INVALID
        return _private_result(locate_place(*coordinates, request.user.language))


class HomeCityWeatherView(View):
    @auth.require_user
    def get(self, request):
        return _private_result(city_weather(request.user.home_city_id))


class ChatPeerWeatherView(View):
    @auth.require_user
    def get(self, request, chat_id):
        chat = Chat.objects.filter(
            pk=chat_id, space_id=request.user.space_id, chat_type=ChatTypeChoice.DIRECT,
            purpose=ChatPurposeChoice.NORMAL, is_deleted=False,
        ).first()
        if chat is None or not chat.has_active_member(request.user):
            return _private_result(None)

        peer = chat.active_members().exclude(user_id=request.user.pk).first()
        if peer is None or (peer.user.interface_preferences or {}).get('share_home_weather') is not True:
            return _private_result(None)
        place_id = peer.user.home_city_id
        city = place_payload(place_id, request.user.language)
        if not city:
            return _private_result(None)
        weather = city_weather(place_id)
        return _private_result({'city': city, 'weather': weather} if weather else None)
