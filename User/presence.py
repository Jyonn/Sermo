from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View

from utils import auth

INVISIBLE_WEEKLY_SECONDS = 24 * 3600
INVISIBLE_EXIT_SECONDS = 2 * 3600
BEIJING = ZoneInfo('Asia/Shanghai')


def invisible_until(preferences):
    if preferences.get('presence_mode') != 'invisible':
        return 0
    if '_invisible_until' in preferences:
        return preferences['_invisible_until']
    # Keep the promised deadline of an existing pre-upgrade session.
    starts = preferences.get('_invisible_starts')
    start = starts[-1] if starts else preferences.get('_invisible_heartbeat')
    return start + 12 * 3600 if start else 0


def effective_presence_mode(preferences, now):
    mode = preferences.get('presence_mode', 'online')
    return 'online' if mode == 'invisible' and invisible_until(preferences) <= now.timestamp() else mode


def invisible_quota(preferences, now):
    midnight = now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    week = midnight - timedelta(days=midnight.weekday())
    start = week.timestamp()
    stamp = now.timestamp()
    deadline = invisible_until(preferences)
    used = preferences.get('_invisible_used', 0) if preferences.get('_invisible_week') == start else 0
    if deadline:
        # Include elapsed time even if no request arrived when the timer expired.
        since = preferences.get('_invisible_since')
        if since is None and deadline > stamp:
            since = deadline - 12 * 3600
        if since is not None:
            used += max(0, min(stamp, deadline) - max(start, since))
    return {
        'weekly_seconds': INVISIBLE_WEEKLY_SECONDS,
        'exit_cost_seconds': INVISIBLE_EXIT_SECONDS,
        'remaining_seconds': max(0, INVISIBLE_WEEKLY_SECONDS - used),
        'resets_at': (week + timedelta(days=7)).timestamp(),
        'expires_at': deadline if deadline > stamp else None,
    }


def change_invisibility(saved, updated, now, last_heartbeat):
    """Settle only a real transition, under the caller's user row lock."""
    entering = updated.get('presence_mode') == 'invisible'
    if not entering and saved.get('presence_mode') != 'invisible':
        return True
    quota = invisible_quota(saved, now)
    remaining = quota['remaining_seconds']
    if entering and remaining <= 0:
        return False
    if not entering and quota['expires_at'] is not None:
        remaining = max(0, remaining - quota['exit_cost_seconds'])
    for key in ('_invisible_starts', '_invisible_heartbeat', '_invisible_until', '_invisible_since'):
        updated.pop(key, None)
    updated['_invisible_week'] = quota['resets_at'] - 7 * 86400
    updated['_invisible_used'] = quota['weekly_seconds'] - remaining
    if entering:
        stamp = now.timestamp()
        deadline = stamp + remaining
        # A session still active at the weekly reset draws from the new week.
        if deadline > quota['resets_at']:
            deadline = quota['resets_at'] + quota['weekly_seconds']
        updated.update(_invisible_since=stamp, _invisible_until=deadline,
                       _invisible_heartbeat=min(last_heartbeat, now).timestamp())
    return True


def automatic_busy_until(preferences, now):
    if preferences.get('presence_mode') == 'auto':
        deadline = preferences.get('_chronelle_busy_until', 0)
        if deadline > now.timestamp():
            return deadline
    return None


def public_presence(user, now=None):
    now = now or timezone.now()
    preferences = user.interface_preferences or {}
    mode = effective_presence_mode(preferences, now)
    if mode == 'invisible' or not user.is_alive_at(now):
        status = 'offline'
    elif mode == 'busy' or automatic_busy_until(preferences, now) is not None:
        status = 'busy'
    else:
        status = 'online'
    return {'presence_status': status, 'is_alive': status != 'offline'}


def friend_presence(user, viewer):
    now = timezone.now()
    preferences = user.interface_preferences or {}
    result = public_presence(user, now)
    heartbeat = user.last_heartbeat.timestamp()
    if effective_presence_mode(preferences, now) == 'invisible':
        heartbeat = preferences.get('_invisible_heartbeat', 0)
    exact = viewer is not None and (
        viewer.pk == user.pk or (viewer.is_official and viewer.space_id == user.space_id)
    )
    if not exact and preferences.get('offline_display') == 'approximate' and now.timestamp() - heartbeat < 86400:
        heartbeat = 0
        if not result['is_alive']:
            result['last_active_bucket'] = 'day'
    result['last_heartbeat'] = heartbeat
    return result


def chronelle_bound(user):
    from User.chronelle_account import BindingFailure, unpack
    from User.models import ChronelleAccount

    account = ChronelleAccount.objects.filter(user=user).first()
    if not account:
        return False
    try:
        value = unpack(account)
        return value.get('protocol') == 'oauth-v1' and bool(value.get('binding'))
    except BindingFailure:
        return False


def current_calendar_busy_until(user, base, now):
    from User.chronelle_account import BindingFailure, credentials, remote

    value = credentials(user, base)
    horizon = now + timedelta(minutes=2)
    rows = remote(base, '/api/oauth/calendar/busy/', method='GET', token=value['access_token'],
                  params={'start': now.isoformat(), 'end': horizon.isoformat()})
    if not isinstance(rows, list):
        raise BindingFailure('chronelle_unavailable', 503)
    latest_end = now
    for row in rows:
        start, end = (parse_datetime(row[key]) for key in ('start', 'end'))
        if not start or not end or timezone.is_naive(start) or timezone.is_naive(end):
            raise BindingFailure('chronelle_unavailable', 503)
        if start <= now < end:
            latest_end = max(latest_end, end)
    return min(latest_end, horizon).timestamp()


class PresenceRefreshView(View):
    @auth.require_user
    def post(self, request):
        from User.chronelle_account import BindingFailure
        from User.chronelle_origins import authorization_site
        from User.interface_preferences import snapshot
        from User.models import User

        def response(user):
            current_time = timezone.now()
            return {**public_presence(user, current_time), 'preferences': snapshot(user, current_time)}

        now = timezone.now()
        stamp = now.timestamp()
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            preferences = dict(user.interface_preferences or {})
            if preferences.get('presence_mode') != 'auto' or stamp - preferences.get('_presence_refresh_at', 0) < 55:
                return response(user)
            preferences['_presence_refresh_at'] = stamp
            user.interface_preferences = preferences
            user.save(update_fields=['interface_preferences'])
        try:
            base, _ = authorization_site(request)
            busy_until = current_calendar_busy_until(user, base, now)
        except (BindingFailure, ValueError, TypeError, KeyError):
            user.refresh_from_db()
            return response(user)
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            preferences = dict(user.interface_preferences or {})
            if preferences.get('presence_mode') == 'auto' and preferences.get('_presence_refresh_at') == stamp:
                preferences['_chronelle_busy_until'] = busy_until
                user.interface_preferences = preferences
                user.save(update_fields=['interface_preferences'])
        return response(user)
