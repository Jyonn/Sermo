"""Manage this account's live logins, never expose bearer or renewal credentials."""
from uuid import uuid4
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.core.cache import cache

from django.db import transaction
from django.utils import timezone
from django.views import View
from smartdjango import OK

from User.models import RefreshToken, User, WebPushSubscription, AccountRoutine
from utils import auth


def active_logins(request):
    # Same lock order as refresh and push registration. Check access again
    # under the lock so a concurrently removed device cannot remove another.
    User.objects.select_for_update().get(pk=request.user.pk)
    tokens = RefreshToken.objects.filter(
        user=request.user, revoked_at__isnull=True, expires_at__gt=timezone.now(),
    )
    if not tokens.filter(login_id=request.login_id).exists():
        raise auth.AuthErrors.REVOKED
    return tokens


class LoginDevicesView(View):
    @auth.require_user
    @transaction.atomic
    def get(self, request):
        devices = []
        aliases = AccountRoutine.objects.filter(user=request.user).values_list('aliases',flat=True).first() or {}
        for token in active_logins(request).order_by('-created_at'):
            # Older, dormant devices have no metadata until their next renewal.
            if token.login_id is None:
                token.login_id = uuid4()
                token.save(update_fields=['login_id'])
            devices.append(dict(
                id=str(token.login_id), current=token.login_id == request.login_id,
                client=token.client_label or '', site=token.login_site or '',
                login_at=token.login_at.timestamp() if token.login_at else None,
                verified_at=token.created_at.timestamp(),
                **({'alias':aliases[str(token.login_id)]} if str(token.login_id) in aliases else {}),
            ))
        return sorted(devices, key=lambda item: not item['current'])

    @auth.require_user
    @transaction.atomic
    def delete(self, request):
        others = active_logins(request).exclude(login_id=request.login_id)
        others.update(revoked_at=timezone.now())
        WebPushSubscription.objects.filter(user=request.user).exclude(login_id=request.login_id).update(
            enabled=False, opted_in=False)
        return OK

    @auth.require_user
    @transaction.atomic
    def post(self, request):
        ids = {str(key) for key in active_logins(request).values_list('login_id',flat=True) if key}
        data = options(request)
        alias, key = data.get('alias'), data.get('id')
        if not isinstance(key,str) or key not in ids or not isinstance(alias,str) or len(alias)>32:
            raise auth.AuthErrors.FORMAT
        settings, _ = AccountRoutine.objects.get_or_create(user=request.user)
        settings.aliases[key] = alias.strip()
        settings.aliases = {k:v for k,v in settings.aliases.items() if k in ids and v}
        settings.save(update_fields=['aliases'])
        return OK


def options(request):
    try:
        value = json.loads(request.body) if len(request.body)<1024 else None
    except ValueError:
        value = None
    if not isinstance(value,dict):
        raise auth.AuthErrors.FORMAT
    return value


def quiet_hours(uid):
    return AccountRoutine.objects.filter(user_id=uid).values_list('quiet',flat=True).first() or {}


def is_quiet(uid, now=None):
    hours = quiet_hours(uid)
    if not hours:
        return False
    clock = (now or timezone.now()).astimezone(ZoneInfo(hours['zone']))
    minute = clock.hour*60 + clock.minute
    return (minute-hours['start'])%1440 < (hours['end']-hours['start'])%1440


def device_state(user, login_id):
    key = f'account:device-status:{user.pk}'
    snapshot = cache.get(key) if not transaction.get_connection().in_atomic_block else None
    if snapshot is None:
        recent = RefreshToken.objects.filter(user=user,revoked_at=None,expires_at__gt=timezone.now(),
            login_at__isnull=False).order_by('-login_at').values_list('login_at','login_id').first()
        snapshot = dict(last_login=recent[0].timestamp() if recent else 0,
                        latest=str(recent[1]) if recent else '',quiet=quiet_hours(user.pk))
        if not transaction.get_connection().in_atomic_block:
            cache.set(key,snapshot,20)
    return dict(last_login=snapshot['last_login'], current=snapshot['latest']==str(login_id), quiet=snapshot['quiet'])


class QuietHoursView(View):
    @auth.require_user
    def get(self,request):
        return dict(quiet=quiet_hours(request.user.pk))

    @auth.require_user
    @transaction.atomic
    def post(self,request):
        data = options(request)
        quiet = {}
        if data.get('enabled') is not False:
            start, end, zone = data.get('start'), data.get('end'), data.get('zone')
            if not all(type(v) is int and 0<=v<1440 for v in (start,end)) or start==end or not isinstance(zone,str):
                raise auth.AuthErrors.FORMAT
            try:
                ZoneInfo(zone)
            except (ValueError,ZoneInfoNotFoundError):
                raise auth.AuthErrors.FORMAT
            quiet=dict(start=start,end=end,zone=zone)
        active_logins(request)
        AccountRoutine.objects.update_or_create(user=request.user,defaults=dict(quiet=quiet))
        transaction.on_commit(lambda:cache.delete(f'account:device-status:{request.user.pk}'))
        return dict(quiet=quiet)


class RemoveLoginDeviceView(View):
    @auth.require_user
    @transaction.atomic
    def delete(self, request, login_id):
        if login_id == request.login_id:
            raise auth.AuthErrors.FORMAT
        # Idempotent for expired, previously removed and unrelated IDs.
        active_logins(request).filter(login_id=login_id).update(revoked_at=timezone.now())
        WebPushSubscription.objects.filter(user=request.user, login_id=login_id).update(
            enabled=False, opted_in=False,
        )
        return OK
