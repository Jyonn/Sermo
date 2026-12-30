"""Aggregate only messages already visible in this friendship."""
import datetime as dt
import json
from collections import Counter, defaultdict

from django.db.models import Case, When, TextField
from django.utils import timezone

from Message.models import MessageTypeChoice as Kind
from Sticker.models import StickerAsset

SHANGHAI = dt.timezone(dt.timedelta(hours=8))
GAP = dt.timedelta(minutes=30)
FORMATS = {Kind.TEXT: 'text', Kind.STICKER: 'sticker', Kind.IMAGE: 'photo',
           Kind.VIDEO: 'video', Kind.AUDIO: 'audio'}
RANGES = ('30', '90', 'year', 'all')


def ranked_stickers(counts, request):
    groups = {}
    shared = {k: counts[0][k] + counts[1][k] for k in counts[0].keys() & counts[1].keys()}
    for key, scores in [('mine', counts[0]), ('peer', counts[1]), ('shared', shared)]:
        ranked = sorted(scores, key=lambda k: (-scores[k], k))
        winners = []
        for offset in range(0, len(ranked), 100):
            batch = ranked[offset:offset + 100]
            assets = StickerAsset.objects.only('pk').in_bulk(batch)
            for k in batch:
                if k in assets:
                    winners.append(dict(uri=assets[k].resource_uri(request), count=scores[k]))
                if len(winners) == 3:
                    break
            if len(winners) == 3:
                break
        groups[key] = winners
    return groups


def statistics(rows, viewer, since, period, request):
    now = timezone.now()
    today = now.astimezone(SHANGHAI).date()
    first = since.astimezone(SHANGHAI).date()
    if period == 'year':
        first = max(first, today.replace(month=1, day=1))
    elif period != 'all':
        first = max(first, today - dt.timedelta(days=int(period) - 1))
    boundary = dt.datetime.combine(first, dt.time.min, SHANGHAI)
    # Include just enough context to avoid awarding a new opener at midnight.
    rows = rows.filter(created_at__gte=boundary - GAP, created_at__lte=now)
    sticker = Case(When(type=Kind.STICKER, then='content'), output_field=TextField())
    stream = rows.order_by('created_at', 'pk').annotate(sticker_data=sticker).values_list(
        'created_at', 'user_id', 'type', 'sticker_data')
    hours = [[0, 0] for _ in range(24)]
    weekdays = [[0, 0] for _ in range(7)]
    formats = {key: [0, 0] for key in [*FORMATS.values(), 'other']}
    stickers = [Counter(), Counter()]
    openers = {key: [0, 0] for key in ('sessions', 'days', 'weekend', 'late')}
    # Insertion order preserves the first speaker on each day.
    dates = defaultdict(dict)
    nights = defaultdict(set)
    crossings = set()
    longest = busiest = None
    start = previous = None
    size = starter = 0
    mutual = False

    def finish():
        nonlocal longest, busiest
        if not mutual or start < boundary:
            return
        openers['sessions'][starter] += 1
        if start.weekday() >= 5:
            openers['weekend'][starter] += 1
        if start.hour < 5 or start.hour >= 23:
            openers['late'][starter] += 1
        for offset in range((previous.date() - start.date()).days):
            crossings.add(previous.date() - dt.timedelta(days=offset))
        record = dict(start=int(start.timestamp()), end=int(previous.timestamp()), count=size)
        if longest is None or record['end'] - record['start'] > longest['end'] - longest['start']:
            longest = record
        if busiest is None or size > busiest['count']:
            busiest = record

    for timestamp, sender, kind, payload in stream.iterator(chunk_size=2000):
        at = timestamp.astimezone(SHANGHAI)
        side = int(sender != viewer)
        if previous is None or at - previous >= GAP:
            finish()
            start, starter, size, mutual = at, side, 0, False
        previous = at
        mutual |= side != starter
        size += 1
        if at < boundary:
            continue
        hours[at.hour][side] += 1
        weekdays[at.weekday()][side] += 1
        formats[FORMATS.get(kind, 'other')][side] += 1
        dates[at.date()].setdefault(side, None)
        if at.hour < 5:
            nights[at.date()].add(side)
        if payload:
            try:
                data = json.loads(payload)
            except (ValueError, TypeError):
                continue
            if isinstance(data, dict):
                pk = data.get('asset_id', data.get('sticker_id'))
                if type(pk) is int and 0 < pk < 2**63:
                    stickers[side][pk] += 1
    finish()
    streak = best = 0
    last = None
    for day, sides in dates.items():
        if len(sides) < 2:
            continue
        openers['days'][next(iter(sides))] += 1
        streak = streak + 1 if last and (day - last).days == 1 else 1
        best = max(streak, best)
        last = day
    return dict(first=first.isoformat(), today=today.isoformat(), hours=hours, weekdays=weekdays,
                formats=formats, openers=openers, longest=longest, busiest=busiest, streak=best,
                nights=sum(len(sides) == 2 for sides in nights.values()), crossings=len(crossings),
                stickers=ranked_stickers(stickers, request))
