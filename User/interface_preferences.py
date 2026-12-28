"""Account-scoped preferences for the web interface."""
import json
import re

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views import View

from User.models import ListeningPresence, User
from User.presence import (
    automatic_busy_until, change_invisibility, chronelle_bound, effective_presence_mode, invisible_quota,
)
from utils import auth

CHOICES = {
    'offline_display': ('exact', 'approximate'),
    'presence_mode': ('online', 'invisible', 'busy', 'auto'),
    'appearance': ('system', 'light', 'dark'),
    'liquid_glass_material': ('terrazzo', 'paper', 'ink', 'christmas'),
    'mobile_voice_input': ('hold', 'tap'),
    'weather_background_source': ('self', 'peer'),
    'square_entry': ('friends', 'explore'),
    'square_layout_mode': ('unified', 'per-channel'),
    **{f'square_layout_{channel}': ('list', 'masonry') for channel in ('explore', 'friends', 'user')},
}
THEMES = ('default', 'christmas-2026', 'birthday-botanical', 'liquid-glass')
TOKEN = re.compile(r'[A-Za-z0-9:_-]{1,120}')
MAX_SEEN = 20


def normalize_liquid_glass_material(values):
    # Keep existing records and clients on the new default after retiring the weave.
    if values.get('liquid_glass_material') == 'weave':
        values['liquid_glass_material'] = 'terrazzo'


def valid_setting(key, value):
    if key in CHOICES:
        return isinstance(value, str) and value in CHOICES[key]
    if key in ('christmas_background_override', 'share_home_weather', 'show_game_status', 'show_music_status'):
        return isinstance(value, bool)
    if key in ('offline_display_seen', 'annual_letter_2026_seen', 'invisible_hours_seen', 'skip_invisible_exit_confirm'):
        return value is True
    if key == 'liquid_glass_birthday_token':
        return value is None or (
            isinstance(value, str) and value.startswith('birthday:')
            and len(value) > len('birthday:') and TOKEN.fullmatch(value) is not None
        )
    if key == 'personal_theme':
        return (isinstance(value, dict) and set(value) == {'theme', 'period'}
                and value['theme'] in THEMES and isinstance(value['period'], str)
                and 1 <= len(value['period']) <= 365
                and all(TOKEN.fullmatch(token) for token in value['period'].split('|')))
    if key == 'seen_theme_tokens':
        return (isinstance(value, list) and len(value) <= MAX_SEEN
                and all(isinstance(token, str) and TOKEN.fullmatch(token) for token in value))
    return False


def snapshot(user, now=None):
    now = now or timezone.now()
    saved = user.interface_preferences or {}
    preferences = {key: value for key, value in saved.items() if not key.startswith('_')}
    normalize_liquid_glass_material(preferences)
    revision = preferences.pop('revision', 0)
    if 'presence_mode' in saved:
        preferences['presence_mode'] = effective_presence_mode(saved, now)
    return {
        'values': preferences,
        'revision': revision,
        'invisible': {**invisible_quota(saved, now), 'supports_exit_preference': True},
        'automatic_busy_until': automatic_busy_until(saved, now),
        'chronelle_bound': chronelle_bound(user),
    }


class InterfacePreferencesView(View):
    @auth.require_user
    def get(self, request):
        return snapshot(request.user)

    @auth.require_user
    def post(self, request):
        try:
            if len(request.body) > 8192:
                raise ValueError()
            payload = json.loads(request.body)
            if not isinstance(payload, dict) or len(payload) != 1:
                raise ValueError()
            operation, changes = next(iter(payload.items()))
            if operation not in ('patch', 'migrate') or not isinstance(changes, dict) or not changes:
                raise ValueError()
            if 'invisible_hours_seen' in changes and (operation != 'patch' or changes.get('presence_mode') != 'invisible'):
                raise ValueError()
            if 'skip_invisible_exit_confirm' in changes and (
                operation != 'patch' or changes.get('presence_mode') not in ('online', 'busy', 'auto')
            ):
                raise ValueError()
            normalize_liquid_glass_material(changes)
            if not all(valid_setting(key, value) for key, value in changes.items()):
                raise ValueError()
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid interface preferences'}, status=400)
        if changes.get('presence_mode') == 'auto' and not chronelle_bound(request.user):
            return JsonResponse({'error': 'Chronelle binding required'}, status=409)

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            now = timezone.now()
            saved = user.interface_preferences or {}
            updated = dict(saved)
            normalize_liquid_glass_material(updated)
            previous_mode = effective_presence_mode(saved, now)
            expired = saved.get('presence_mode') == 'invisible' and previous_mode == 'online'
            if expired:
                updated['presence_mode'] = 'online'
            for key, value in changes.items():
                if key == 'seen_theme_tokens':
                    updated[key] = list(dict.fromkeys([*saved.get(key, []), *value]))[-MAX_SEEN:]
                elif operation == 'patch' or key not in saved:
                    if key == 'liquid_glass_birthday_token' and value is None:
                        updated.pop(key, None)
                    else:
                        updated[key] = value
            if expired or updated.get('presence_mode', 'online') != previous_mode:
                updated.pop('_presence_refresh_at', None)
                updated.pop('_chronelle_busy_until', None)
                if not change_invisibility(saved, updated, now, user.last_heartbeat):
                    return JsonResponse({'identifier': 'PRESENCE@WEEKLY_LIMIT'}, status=429)
            if updated != saved:
                updated['revision'] = saved.get('revision', 0) + 1
                user.interface_preferences = updated
                user.save(update_fields=['interface_preferences'])
                if updated.get('show_music_status') is False or updated.get('presence_mode') == 'invisible':
                    ListeningPresence.objects.filter(user=user).delete()
            return snapshot(user, now)
