from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View

from utils import auth

INVISIBLE_LIMIT = 2
INVISIBLE_DURATION = timedelta(hours=12).total_seconds()
BEIJING = ZoneInfo('Asia/Shanghai')


def invisible_starts(preferences):
    if '_invisible_starts' in preferences:
        return preferences['_invisible_starts']
    legacy_heartbeat = preferences.get('_invisible_heartbeat')
    return [legacy_heartbeat] if preferences.get('presence_mode') == 'invisible' and legacy_heartbeat is not None else []


def invisible_until(preferences):
    starts = invisible_starts(preferences)
    if preferences.get('presence_mode') == 'invisible' and starts:
        return starts[-1] + INVISIBLE_DURATION
    return 0


def effective_presence_mode(preferences, now):
    mode = preferences.get('presence_mode', 'online')
    return 'online' if mode == 'invisible' and invisible_until(preferences) <= now.timestamp() else mode


def invisible_quota(preferences, now):
    local_midnight = now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = local_midnight - timedelta(days=local_midnight.weekday())
    starts_at = week_start.timestamp()
    resets_at = (week_start + timedelta(days=7)).timestamp()
    used = sum(starts_at <= started < resets_at for started in invisible_starts(preferences))
    expires_at = invisible_until(preferences)
    return {
        'remaining': max(0, INVISIBLE_LIMIT - used),
        'resets_at': resets_at,
        'expires_at': expires_at if expires_at > now.timestamp() else None,
    }


def automatic_busy_until(preferences, now):
    if preferences.get('presence_mode') == 'auto':
        deadline = preferences.get('_chronelle_busy_until', 0)
        if deadline > now.timestamp():
            return deadline
    return None


def public_presence(user, now=None):
    from Activity.room_lifecycle import gaming
    now = now or timezone.now()
    preferences = user.interface_preferences or {}
    mode = effective_presence_mode(preferences, now)
    if mode == 'invisible' or not user.is_alive_at(now):
        status = 'offline'
    elif gaming(user.pk, now):
        status = 'gaming'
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
