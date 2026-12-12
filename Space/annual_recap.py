"""Year-end activity statistics. Personal results never include message bodies."""
from datetime import datetime, time, timezone as datetime_timezone
from zoneinfo import ZoneInfo

from django.db.models import Case, Count, DateTimeField, ExpressionWrapper, F, TimeField, Value, When
from django.db.models.functions import Cast, TruncDate, TruncSecond
from django.utils import timezone

from Chat.models import Chat, ChatMemberStatusChoice, ChatPurposeChoice
from Message.models import Message, MessageTypeChoice
from Square.models import Statement, StatementComment, StatementLike
from Sticker.models import ManagedResource, StickerAsset, StickerSeries


YEAR = 2026
SHANGHAI = ZoneInfo('Asia/Shanghai')
START = datetime(YEAR, 1, 1, tzinfo=SHANGHAI)
CUTOFF = datetime(YEAR, 12, 21, tzinfo=SHANGHAI)
MESSAGE_TYPES = (
    MessageTypeChoice.TEXT, MessageTypeChoice.IMAGE, MessageTypeChoice.FILE,
    MessageTypeChoice.VIDEO, MessageTypeChoice.AUDIO, MessageTypeChoice.LOCATION,
    MessageTypeChoice.STICKER, MessageTypeChoice.FORWARD_BUNDLE,
    MessageTypeChoice.STATEMENT, MessageTypeChoice.ACTIVITY, MessageTypeChoice.PROFILE,
    MessageTypeChoice.RESEARCH_TASK, MessageTypeChoice.RESEARCH_COMMENT,
    MessageTypeChoice.RESEARCH_REPLY, MessageTypeChoice.FLASH_IMAGE,
)


def favorite_public_sticker(messages, request):
    public_ids = {
        asset_id
        for snapshot in StickerSeries.objects.exclude(published_snapshot=None).values_list('published_snapshot', flat=True).iterator()
        for asset_id in snapshot.get('asset_ids', ())
    }
    public_ids.update(ManagedResource.objects.filter(
        collection__published=True, collection__category='emoji', enabled=True, sticker_asset__isnull=False,
    ).values_list('sticker_asset_id', flat=True))
    if not public_ids:
        return None
    counts = {}
    rows = messages.filter(type=MessageTypeChoice.STICKER).order_by().values('content').annotate(count=Count('id'))
    for row in rows.iterator():
        asset_id = Message._parse_payload(row['content']).get('asset_id')
        if isinstance(asset_id, int) and asset_id in public_ids:
            counts[asset_id] = counts.get(asset_id, 0) + row['count']
    if not counts:
        return None
    asset_id = min(counts, key=lambda key: (-counts[key], key))
    asset = StickerAsset.objects.filter(pk=asset_id).first()
    return {'uri': asset.resource_uri(request), 'count': counts[asset_id]} if asset else None


def summarize(user, *, now=None, request=None):
    end = min(now or timezone.now(), CUTOFF)
    space_messages = Message.objects.filter(
        chat__space_id=user.space_id, chat__is_deleted=False, chat__purpose=ChatPurposeChoice.NORMAL,
        is_deleted=False, type__in=MESSAGE_TYPES, created_at__gte=START, created_at__lt=end,
    )
    own_messages = space_messages.filter(
        user=user, chat__chat_members__user=user, chat__chat_members__status=ChatMemberStatusChoice.ACTIVE,
    )
    # The report uses the fixed Shanghai offset over its 2026 interval.
    # Shift UTC timestamps before truncating so MySQL needs no named timezone tables.
    wall_clock = ExpressionWrapper(F('created_at') + START.utcoffset(), output_field=DateTimeField())
    conversation_totals = list(own_messages.order_by().values('chat_id').annotate(
        count=Count('id'),
    ).order_by('-count', 'chat_id'))
    favorite_chat = conversation_totals[0] if conversation_totals else None
    if favorite_chat:
        chat = Chat.objects.get(pk=favorite_chat['chat_id'])
        favorite_chat['name'] = chat.title
        if chat.direct:
            favorite_chat['name'] = chat.chat_members.filter(
                status=ChatMemberStatusChoice.ACTIVE, user__is_deleted=False,
            ).exclude(user=user).order_by('id').values_list('user__name', flat=True).first()
    # Rank times after midnight as part of the previous night. For equal
    # clock seconds, keep the most recent actual message.
    latest = own_messages.annotate(
        local_clock=Cast(TruncSecond(wall_clock, tzinfo=datetime_timezone.utc), output_field=TimeField()),
    ).annotate(after_midnight=Case(
        When(local_clock__lt=time(6), then=Value(1)), default=Value(0),
    )).order_by('-after_midnight', '-local_clock', '-created_at').values_list('created_at', flat=True).first()

    daily_totals = list(own_messages.order_by().annotate(
        day=TruncDate(wall_clock, tzinfo=datetime_timezone.utc),
    ).values('day').annotate(count=Count('id')))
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
    return {
        'year': YEAR,
        'through': end.isoformat(),
        'space_message_count': space_messages.count(),
        'personal_message_count': sum(monthly_counts),
        'active_days': len(daily_totals),
        'monthly_message_counts': monthly_counts,
        'conversation_count': len(conversation_totals),
        'square': square,
        'favorite_chat': favorite_chat,
        'favorite_public_sticker': favorite_public_sticker(space_messages, request),
        'latest_local_time': latest.astimezone(SHANGHAI).isoformat() if latest else None,
    }
