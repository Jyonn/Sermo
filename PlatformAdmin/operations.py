"""Coarse, bounded operational metrics. Never store raw URLs, payloads or exception strings."""
import datetime
import hashlib
import json
import math
import re
import threading
import time
from collections import Counter

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.views import View
from PlatformAdmin.models import OperationsBatch, ReleaseSwitch
from PlatformAdmin.validators import PlatformAdminErrors
from utils import auth

SWITCHES = ('outbox', 'resumable', 'organizer', 'relationships', 'favorites', 'club', 'inbox', 'profile', 'faults')
CONFIG_KEY = 'operations:switches:1'
BOUNDS = (50, 100, 250, 500, 1000, 2000, 5000, 10000)
_lock = threading.Lock()
_samples = Counter()
_flushed = time.monotonic()


def configuration():
    return {row.key: dict(enabled=row.enabled, percent=row.percent, spaces=row.spaces, revision=row.revision)
            for row in ReleaseSwitch.objects.all() if row.key in SWITCHES}


def enabled(key, user, config):
    rule = config.get(key)
    if not rule:
        return key in SWITCHES
    if not rule['enabled'] or (rule['spaces'] and user.space_id not in rule['spaces']):
        return False
    cohort = hashlib.sha256(f'{key}.{user.space_id}.{user.pk}'.encode()).digest()
    return int.from_bytes(cohort[:4], 'big') % 10000 < rule['percent'] * 100


def flags_for(user):
    config = cache.get_or_set(CONFIG_KEY, configuration, 15)
    return {key: enabled(key, user, config) for key in SWITCHES}


def require_feature(key, user):
    if not flags_for(user).get(key):
        raise PlatformAdminErrors.ACCESS_DENIED


def record(route, status, duration, flush=False):
    # Aggregate inside a worker. No per-request database writes.
    global _flushed
    now = time.monotonic()
    with _lock:
        if route:
            bucket = sum(duration > limit for limit in BOUNDS)
            _samples[(route, status, bucket)] += 1
        if (now - _flushed < 30 and not flush) or not _samples:
            return
        values = [[*key, n] for key, n in _samples.items()]
        _samples.clear()
        _flushed = now
    OperationsBatch.objects.create(kind='api', metrics=values)
    if cache.add('ops:gc', True, 3600):
        OperationsBatch.objects.filter(created_at__lt=timezone.now()-datetime.timedelta(days=7)).delete()


class HealthMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        start = time.monotonic()
        response = self.get_response(request)
        match = getattr(request, 'resolver_match', None)
        if match and request.method in ('GET', 'POST', 'PATCH', 'PUT', 'DELETE'):
            try:
                status = response.status_code
                if status < 400 and getattr(response,'application_error',False):
                    status = -1
                record(f'{request.method} {match.route[:150]}', status,
                       int((time.monotonic() - start) * 1000))
            except Exception:
                # Reporting must never fail a user's request.
                pass
        return response


def parse(request):
    if len(request.body) <= 2048:
        try:
            value = json.loads(request.body)
            if isinstance(value, dict):
                return value
        except (ValueError, UnicodeError):
            pass
    raise PlatformAdminErrors.DEBUG_REPORT_INVALID


class ClientFaultView(View):
    @auth.require_user
    def post(self, request):
        data = parse(request)
        values = {k: data.get(k) for k in ('area','kind','release','browser','line','column','react')}
        if (values['area'] not in ('chat','square','contacts','research','menu','game','other')
                or values['kind'] not in ('TypeError','RangeError','ReferenceError','SyntaxError','Error','chunk','promise','render')
                or values['browser'] not in ('webkit','chromium','gecko','other')
                or not re.fullmatch(r'\d{4}\.\d{2}\.\d{2}\.\d{1,5}|dev', str(values['release']))
                or any(type(values[k]) is not int or not 0 <= values[k] <= 10000000 for k in ('line','column','react'))):
            raise PlatformAdminErrors.DEBUG_REPORT_INVALID
        require_feature('faults', request.user)
        if cache.add(f'ops:fault:{request.user.pk}', True, 15):
            OperationsBatch.objects.create(kind='fault', metrics=values)
        return {}


class ReleaseSwitchView(View):
    @auth.require_platform_admin
    def post(self, request):
        from PlatformAdmin.views import _audit
        data = parse(request)
        key, spaces, percent = data.get('key'), data.get('spaces'), data.get('percent')
        if (key not in SWITCHES or type(data.get('enabled')) is not bool or type(percent) is not int
                or not 0 <= percent <= 100 or not isinstance(spaces, list) or len(spaces)>100
                or any(type(s) is not int or not 0 < s < 2**53 for s in spaces)
                or type(data.get('revision')) is not int):
            raise PlatformAdminErrors.DEBUG_REPORT_INVALID
        with transaction.atomic():
            row, _ = ReleaseSwitch.objects.select_for_update().get_or_create(key=key)
            if data['revision'] != row.revision:
                raise PlatformAdminErrors.DEBUG_REPORT_INVALID
            before = configuration().get(key)
            row.enabled, row.percent, row.spaces = data['enabled'], percent, sorted(set(spaces))
            row.revision += 1
            row.save()
            after = configuration()[key]
            _audit(request,'operations.rollout','release_switch',row.pk,key,{'before':before,'after':after})
            transaction.on_commit(lambda: cache.delete(CONFIG_KEY))
        return after


class OperationsView(View):
    @auth.require_platform_admin
    def get(self, request):
        record(None, 0, 0, True)
        hours = {'1':1, '6':6, '24':24}.get(request.GET.get('hours'), 1)
        since = timezone.now() - datetime.timedelta(hours=hours)
        routes, faults = {}, {}
        for batch in OperationsBatch.objects.filter(created_at__gte=since).order_by('-created_at').iterator():
            if batch.kind == 'fault':
                key = tuple(sorted(batch.metrics.items()))
                item = faults.setdefault(key, dict(**batch.metrics, last=batch.created_at.timestamp(), count=0))
                item['count'] += 1
                continue
            for route, code, bucket, count in batch.metrics:
                item = routes.setdefault(route, dict(route=route, count=0, errors=0, rejected=0, business=0, slow=0,
                                                     histogram=[0]*(len(BOUNDS)+1)))
                item['count'] += count
                item['errors'] += count if code >= 500 else 0
                item['business'] += count if code == -1 else 0
                item['rejected'] += count if 400 <= code < 500 else 0
                item['slow'] += count if bucket >= 5 else 0
                item['histogram'][bucket] += count
        for item in routes.values():
            rank = math.ceil(item['count'] * .95)
            for i, n in enumerate(item.pop('histogram')):
                rank -= n
                if rank <= 0:
                    item['p95'] = BOUNDS[i] if i < len(BOUNDS) else None
                    break
        order = sorted(routes.values(), key=lambda r:(r['errors'],r['slow'],r['count']), reverse=True)
        config = configuration()
        return dict(health=order, faults=sorted(faults.values(), key=lambda f:f['count'], reverse=True)[:100],
                    switches={k:config.get(k,dict(enabled=True, percent=100, spaces=[], revision=0)) for k in SWITCHES})
