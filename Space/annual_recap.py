"""Year-end activity statistics. Personal results never include message bodies."""
import hashlib
import json
from collections import Counter
from datetime import datetime, time, timedelta, timezone as datetime_timezone
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db.models import Case, Count, DateTimeField, ExpressionWrapper, F, Max, Q, Sum, TimeField, Value, When
from django.db.models.functions import Cast, ExtractHour, TruncDate, TruncSecond
from django.utils import timezone

from Chat.models import Chat, ChatMemberStatusChoice, ChatPurposeChoice, ChatTypeChoice
from Message.models import Message, MessageTypeChoice
from Square.models import Statement, StatementComment, StatementLike, StatementVisibilityChoice
from Sticker.library import global_explore_assets
from Sticker.models import ManagedResource, StickerAsset, StickerSeries
from Activity.models import FourPlayerResult, LandlordRoundResult
from Chat.voice_models import VoiceCall, GroupVoiceParticipant
from Friendship.models import Friendship, FriendshipStatusChoice
from TravelMap.models import MapCheckIn


YEAR = 2026
SHANGHAI = ZoneInfo('Asia/Shanghai')
START = datetime(YEAR, 1, 1, tzinfo=SHANGHAI)
CUTOFF = datetime(YEAR, 12, 24, tzinfo=SHANGHAI)
MESSAGE_FORMATS = {
    MessageTypeChoice.TEXT: 'text',
    MessageTypeChoice.IMAGE: 'image',
    MessageTypeChoice.FLASH_IMAGE: 'image',
    MessageTypeChoice.VIDEO: 'video',
    MessageTypeChoice.AUDIO: 'audio',
    MessageTypeChoice.STICKER: 'sticker',
    MessageTypeChoice.FILE: 'file',
    MessageTypeChoice.LOCATION: 'location',
    MessageTypeChoice.FORWARD_BUNDLE: 'share',
    MessageTypeChoice.STATEMENT: 'share',
    MessageTypeChoice.ACTIVITY: 'share',
    MessageTypeChoice.PROFILE: 'share',
    MessageTypeChoice.RESEARCH_TASK: 'share',
    MessageTypeChoice.RESEARCH_COMMENT: 'share',
    MessageTypeChoice.RESEARCH_REPLY: 'share',
}


def chat_activity(messages, daily_totals, wall_clock):
    activity = {
        'first_day': None, 'busiest_day': None, 'longest_streak': None, 'peak_hour': None,
        'night_count': 0, 'direct_count': 0, 'group_count': 0,
        'formats': dict.fromkeys(MESSAGE_FORMATS.values(), 0),
    }
    if not daily_totals:
        return activity

    activity['first_day'] = daily_totals[0]['day'].isoformat()
    busiest = max(daily_totals, key=lambda row: row['count'])
    activity['busiest_day'] = {'date': busiest['day'].isoformat(), 'count': busiest['count']}

    streak_start = previous = daily_totals[0]['day']
    for row in daily_totals:
        day = row['day']
        if day - previous != timedelta(days=1):
            streak_start = day
        days = (day - streak_start).days + 1
        if activity['longest_streak'] is None or days > activity['longest_streak']['days']:
            activity['longest_streak'] = {
                'days': days, 'start': streak_start.isoformat(), 'end': day.isoformat(),
            }
        previous = day

    hours = list(messages.annotate(hour=ExtractHour(wall_clock, tzinfo=datetime_timezone.utc)).values(
        'hour',
    ).annotate(count=Count('id')).order_by('hour'))
    if hours:
        activity['peak_hour'] = max(hours, key=lambda row: row['count'])
    activity['night_count'] = sum(row['count'] for row in hours if row['hour'] < 6)

    chats = {ChatTypeChoice.DIRECT: 'direct_count', ChatTypeChoice.GROUP: 'group_count'}
    for row in messages.order_by().values('type', 'chat__chat_type').annotate(count=Count('id')):
        activity['formats'][MESSAGE_FORMATS[row['type']]] += row['count']
        channel = chats.get(row['chat__chat_type'])
        if channel:
            activity[channel] += row['count']
    return activity


def public_sticker_ids():
    public_ids = {
        asset_id
        for snapshot in StickerSeries.objects.exclude(published_snapshot=None).values_list('published_snapshot', flat=True).iterator()
        for asset_id in snapshot.get('asset_ids', ())
    }
    # Include community uploads and collected images even if the reader owns
    # them. Only the message query, never the uploader, determines the space.
    public_ids.update(global_explore_assets().order_by().values_list('pk', flat=True))
    public_ids.update(ManagedResource.objects.filter(
        collection__published=True, collection__category='emoji', enabled=True, sticker_asset__isnull=False,
    ).values_list('sticker_asset_id', flat=True))
    return public_ids


def sticker_ranking(messages, *, allowed=None, limit=1):
    if allowed is not None and not allowed:
        return []
    counts = Counter()
    rows = messages.filter(type=MessageTypeChoice.STICKER).order_by().values('content').annotate(count=Count('id'))
    for row in rows.iterator():
        try:
            payload = json.loads(row['content'])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        asset_id = payload.get('asset_id', payload.get('sticker_id'))
        if type(asset_id) is int and 0 < asset_id < 2**63 and (allowed is None or asset_id in allowed):
            counts[asset_id] += row['count']
    ranked = sorted(counts, key=lambda key: (-counts[key], key))
    result = []
    for offset in range(0, len(ranked), 100):
        batch = ranked[offset:offset + 100]
        existing = set(StickerAsset.objects.filter(pk__in=batch).values_list('pk', flat=True))
        result.extend((key, counts[key]) for key in batch if key in existing)
        if len(result) >= limit:
            break
    return result[:limit]


def sticker_items(ranking, request):
    return [{'uri': StickerAsset(pk=pk).resource_uri(request), 'count': count} for pk, count in ranking]


def letter_portrait(user):
    return user.dictify('name', 'avatar_uri', 'avatar_cache_key')


def personal_pages(user, end, report, *, portraits=None):
    """The same positive-only projection drives the reader and the share allowlist."""
    pages = []

    def page(key, **values):
        fields = {k: v for k, v in values.items() if v}
        if fields:
            pages.append({'id': key, 'fields': fields})

    a = report['chat_activity']
    if report['personal_message_count']:
        page('flight', first=a['first_day'], messages=report['personal_message_count'],
             chats=report['conversation_count'])
        streak = a['longest_streak']
        busiest = a['busiest_day']
        page('days', days=report['active_days'], streak=streak['days'] if streak['days'] > 1 else None,
             busiest=busiest['date'], peak=busiest['count'])
        peak = a['peak_hour']
        page('clock', hour=f"{peak['hour']:02}:00" if peak else None, nights=a['night_count'],
             late=report['latest_local_time'][11:16] if a['night_count'] else None)
        page('album', **{k: a['formats'][k] for k in ('image', 'video', 'sticker', 'share')})
        page('words', **{k: a['formats'][k] for k in ('text', 'audio', 'file', 'location')})
        favorite = report['favorite_chat']
        # A conversation title or another member's name stays in the author's copy.
        page('company', direct=a['direct_count'], group=a['group_count'], favorite=favorite['count'])

    friendships = Friendship.objects.filter(
        Q(user_low=user) | Q(user_high=user), space_id=user.space_id, status=FriendshipStatusChoice.ACCEPTED,
        user_low__is_deleted=False, user_high__is_deleted=False, is_system_locked=False,
        responded_at__gte=START, responded_at__lt=end,
    )
    page('friends', friends=friendships.count())
    if portraits is not None:
        recent = friendships.select_related('user_low', 'user_high').order_by('-responded_at', '-id')[:6]
        portraits['friends'] = [
            letter_portrait(pair.user_high if pair.user_low_id == user.pk else pair.user_low)
            for pair in recent
        ]
    calls = VoiceCall.objects.filter(Q(caller=user) | Q(callee=user), connected_at__gte=START,
                                     ended_at__lt=end, duration_seconds__gt=0).aggregate(
        calls=Count('id'), seconds=Sum('duration_seconds'), longest=Max('duration_seconds'))
    group_seconds = GroupVoiceParticipant.objects.filter(
        user=user, joined_at__gte=START, left_at__lt=end,
    ).aggregate(total=Sum('duration_seconds'))['total']
    page('voice', **calls, groupSeconds=group_seconds)
    page('square', **(report['square'] or {}))
    games = [model.objects.filter(user=user, finished_at__gte=START, finished_at__lt=end).aggregate(
        rounds=Count('id'), wins=Count('id', filter=Q(won=True)),
    ) for model in (LandlordRoundResult, FourPlayerResult)]
    page('games', rounds=sum(g['rounds'] for g in games), wins=sum(g['wins'] for g in games))
    places = MapCheckIn.objects.filter(user=user, checked_at__gte=START, checked_at__lt=end)
    page('travel', regions=places.count(), countries=places.values('country_code').order_by().distinct().count())
    return pages


def community_report(messages, end, wall_clock, *, space_id=None):
    """A short opening and independent, anonymous chapters for each audience."""
    if space_id:
        totals = messages.aggregate(messages=Count('id'), speakers=Count('user_id', distinct=True),
                                    chats=Count('chat_id', distinct=True))
    else:
        totals = messages.aggregate(messages=Count('id'), spaces=Count('chat__space_id', distinct=True))
    pages = []

    def page(key, **values):
        fields = {k: v for k, v in values.items() if v}
        if fields:
            pages.append({'id': key, 'fields': fields})

    if totals['messages']:
        daily = list(messages.order_by().annotate(day=TruncDate(wall_clock, tzinfo=datetime_timezone.utc))
                     .values('day').annotate(total=Count('id')).order_by('-total', 'day'))
        if daily:
            page('calendar', sharedDays=len(daily), sharedDate=daily[0]['day'].isoformat(), sharedPeak=daily[0]['total'])
        formats = dict.fromkeys(MESSAGE_FORMATS.values(), 0)
        for row in messages.order_by().values('type').annotate(total=Count('id')):
            formats[MESSAGE_FORMATS[row['type']]] += row['total']
        page('postbag', texts=formats['text'], voices=formats['audio'], files=formats['file'])
        page('souvenirs', photos=formats['image'], videos=formats['video'],
             stickers=formats['sticker'], cards=formats['share'])

    scope = {'space_id': space_id} if space_id else {}
    friendships = Friendship.objects.filter(
        **scope, status=FriendshipStatusChoice.ACCEPTED, is_system_locked=False,
        user_low__is_deleted=False, user_high__is_deleted=False, responded_at__gte=START, responded_at__lt=end,
    )
    public = Statement.objects.filter(
        **scope, space__group_square_enabled=True, is_deleted=False, visibility=StatementVisibilityChoice.PUBLIC,
        created_at__gte=START, created_at__lt=end,
    )
    page('gathering', bonds=friendships.count(), publicPosts=public.count(),
         publicLikes=StatementLike.objects.filter(statement__in=public, created_at__gte=START,
                                                  created_at__lt=end).exclude(user_id=F('statement__user_id')).count())
    return totals, pages


def summarize(user, *, now=None, request=None, personal_only=False):
    end = min(now or timezone.now(), CUTOFF)
    messages = Message.objects.filter(
        chat__is_deleted=False, chat__purpose=ChatPurposeChoice.NORMAL,
        is_deleted=False, type__in=tuple(MESSAGE_FORMATS), created_at__gte=START, created_at__lt=end,
    )
    space_messages = messages.filter(chat__space_id=user.space_id)
    own_messages = space_messages.filter(
        user=user, chat__chat_members__user=user, chat__chat_members__status=ChatMemberStatusChoice.ACTIVE,
    )
    # The report uses the fixed Shanghai offset over its 2026 interval.
    # Shift UTC timestamps before truncating so MySQL needs no named timezone tables.
    wall_clock = ExpressionWrapper(F('created_at') + START.utcoffset(), output_field=DateTimeField())
    conversation_totals = list(own_messages.order_by().values('chat_id').annotate(
        count=Count('id'),
    ).order_by('-count', 'chat_id'))
    # Portraits belong to the reader, never to a shareable page or the shared aggregate cache.
    portraits = None
    if not personal_only:
        official = user.space.official_user
        portraits = {'self': letter_portrait(user),
                     'space': letter_portrait(official) if official and not official.is_deleted else None}
    favorite_chat = conversation_totals[0] if conversation_totals else None
    if favorite_chat and portraits is not None:
        chat = Chat.objects.get(pk=favorite_chat['chat_id'])
        members = chat.ordered_members()
        favorite_chat['name'] = chat.title
        if chat.direct:
            peer = members.exclude(user=user).first()
            favorite_chat['name'] = peer.user.name if peer else None
            portraits['peer'] = letter_portrait(peer.user) if peer else None
        else:
            portraits['group'] = [letter_portrait(m.user) for m in members[:4]]
    # Rank times after midnight as part of the previous night. For equal
    # clock seconds, keep the most recent actual message.
    latest = own_messages.annotate(
        local_clock=Cast(TruncSecond(wall_clock, tzinfo=datetime_timezone.utc), output_field=TimeField()),
    ).annotate(after_midnight=Case(
        When(local_clock__lt=time(6), then=Value(1)), default=Value(0),
    )).order_by('-after_midnight', '-local_clock', '-created_at').values_list('created_at', flat=True).first()

    daily_totals = list(own_messages.order_by().annotate(
        day=TruncDate(wall_clock, tzinfo=datetime_timezone.utc),
    ).values('day').annotate(count=Count('id')).order_by('day'))
    monthly_counts = [0] * 12
    for row in daily_totals:
        monthly_counts[row['day'].month - 1] += row['count']
    square = None
    if user.space.group_square_enabled:
        period = {'created_at__gte': START, 'created_at__lt': end}
        statements = Statement.objects.filter(space_id=user.space_id, user=user, is_deleted=False, **period)
        square = {
            'posts': statements.count(),
            'comments': StatementComment.objects.filter(
                user=user, is_deleted=False, statement__in=Statement.visible_for(user), **period,
            ).count(),
            'received_likes': StatementLike.objects.filter(statement__in=statements, **period).exclude(user=user).count(),
        }
    report = {
        'year': YEAR,
        'through': end.isoformat(),
        'personal_message_count': sum(monthly_counts),
        'active_days': len(daily_totals),
        'monthly_message_counts': monthly_counts,
        'conversation_count': len(conversation_totals),
        'chat_activity': chat_activity(own_messages, daily_totals, wall_clock),
        'square': square,
        'favorite_chat': favorite_chat,
        'latest_local_time': latest.astimezone(SHANGHAI).isoformat() if latest else None,
    }
    report['pages'] = personal_pages(user, end, report, portraits=portraits)
    favorites = sticker_ranking(own_messages, limit=3) if report['chat_activity']['formats']['sticker'] else []
    report['top_stickers'] = sticker_items(favorites, request)
    if not personal_only:
        report['portraits'] = portraits
        public_ids = public_sticker_ids()
        catalog = hashlib.sha256(str(sorted(public_ids)).encode()).hexdigest()[:16]

        def winner(rows, scope):
            if not public_ids:
                return None

            def compute():
                return sticker_ranking(rows, allowed=public_ids)
            # Changing publication status invalidates both winners immediately.
            key = f'letter:sticker:{end.isoformat()}:{scope}:{catalog}'
            ranking = cache.get_or_set(key, compute, 3600) if end == CUTOFF else compute()
            return sticker_items(ranking, request)[0] if ranking else None

        def collective(rows, space_id=None):
            def compute():
                return community_report(rows, end, wall_clock, space_id=space_id)
            # Cache anonymous aggregates only. Keep the public sticker URL request-local.
            if end != CUTOFF:
                return compute()
            return cache.get_or_set(f'letter:collective:{end.isoformat()}:{space_id or "site"}', compute, 3600)

        totals, space_pages = collective(space_messages, user.space_id)
        site_totals, site_pages = collective(messages)
        report.update(space_message_count=totals['messages'], space_totals=totals,
                      favorite_public_sticker=winner(space_messages, user.space_id),
                      site_favorite_public_sticker=winner(messages, 'site'),
                      site_totals=site_totals, space_pages=space_pages, site_pages=site_pages)
    return report
