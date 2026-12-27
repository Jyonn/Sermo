import json

from django.http import HttpResponse
from django.middleware.gzip import GZipMiddleware
from django.utils.functional import Promise
from django.utils.cache import patch_vary_headers

from smartdjango.error import Error, OK

from User.growth_notifications import (
    begin_growth_awards,
    growth_award_total,
    reset_growth_awards,
)


def _safe_error_eq(self, other):
    if not isinstance(other, Error):
        return False
    return self.identifier == other.identifier


Error.__eq__ = _safe_error_eq


class ChatListCompression(GZipMiddleware):
    """Compress high-volume read endpoints, using Django's safeguards."""

    def process_response(self, request, response):
        match = getattr(request, 'resolver_match', None)
        if request.method != 'GET' or getattr(match, 'url_name', None) not in {'chat_list', 'message', 'user growth acknowledgement', 'user me'} or response.status_code != 200:
            return response
        return super().process_response(request, response)


class GrowthAwardHeader:
    header_name = 'X-Sermo-Growth-Award'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = begin_growth_awards()
        try:
            response = self.get_response(request)
            awarded = growth_award_total()
            if 200 <= response.status_code < 400 and awarded > 0:
                response[self.header_name] = str(awarded)
            return response
        finally:
            reset_growth_awards(token)


def _to_jsonable(value):
    if isinstance(value, Promise):
        return str(value)
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_jsonable(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_to_jsonable(item) for item in value)
    return value


class APIPacker:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request, *args, **kwargs):
        response = self.get_response(request, *args, **kwargs)
        if not isinstance(response, HttpResponse):
            response = self.pack(response, getattr(request, 'wechat_content_safety', None))
        private_paths = {
            '/chats',
            '/users/me/login-devices',
            '/messages/video-quality',
            '/users/refresh', '/users/logout',
            '/users/me', '/users/me/chat-quick-actions', '/users/me/permissions-quotas',
            '/users/me/interface-preferences', '/users/me/presence/refresh', '/users/me/presence/music',
            '/friends', '/friends/search', '/friends/operators', '/chats/submissions/recipients',
        }
        research_calendar = request.path.startswith('/research/') and (
            request.path.endswith('/calendar/') or '/chronelle/' in request.path
        )
        square_quality = request.path.startswith('/square/videos/') and request.path.rstrip('/').endswith('/quality')
        activities = request.path.startswith('/users/') and request.path.rstrip('/').endswith('/presence/activities')
        if request.path.rstrip('/') in private_paths or request.path.startswith('/users/me/chronelle') or research_calendar or square_quality or activities:
            response['Cache-Control'] = 'no-store, private'
        if getattr(request, '_varies_on_message_accept', False):
            patch_vary_headers(response, ['Accept'])
        return response

    @classmethod
    def process_exception(cls, request, error):
        if isinstance(error, Error):
            debug = getattr(error, 'wechat_content_safety', None) or getattr(request, 'wechat_content_safety', None)
            return cls.pack(error, debug)
        return None

    @staticmethod
    def pack(response, wechat_content_safety=None):
        if isinstance(response, Error):
            body, error = None, response
        else:
            body, error = response, OK

        payload = error.json()
        payload['body'] = body
        if wechat_content_safety:
            payload['wechat_content_safety'] = wechat_content_safety
        payload = _to_jsonable(payload)
        serialized = json.dumps(payload, ensure_ascii=False, default=str)

        result = HttpResponse(
            serialized,
            status=error.code,
            content_type='application/json; encoding=utf-8',
        )
        result.application_error = isinstance(response, Error)
        return result
