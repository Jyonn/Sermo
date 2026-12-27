"""Read projections only; each response still goes through its owning feature."""
import datetime
import json
from django.db.models import Q, Prefetch
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View
from Activity.models import NumberDuel, LandlordTable, FourPlayerTable, LandlordSeat, FourPlayerSeat, SpaceActivity
from Activity.table_activity import waiting_members, joinable_tables, same_player, eligible, open_campaign_rooms, FOUR_PLAYER_MODES
from Chat.models import ChatMember, ChatMemberStatusChoice as Member, ChatPurposeChoice, ChatTypeChoice, SubmissionInvite
from Friendship.models import Friendship, FriendshipStatusChoice as Relation
from Message.models import Message, MessageTypeChoice as Kind
from PlatformAdmin.operations import require_feature
from utils import auth


def expired(value):
    try:
        if isinstance(value,(float,int)):
            return value < timezone.now().timestamp()
        instant = parse_datetime(value)
        return bool(instant and timezone.is_aware(instant) and instant <= timezone.now())
    except (TypeError,ValueError):
        return False


ROOMS = ('landlord_room','table_room','number_duel_room')


def invitation_rooms(user, refs):
    from Activity.room_lifecycle import expired as offline
    from Activity.four_player import _capacity
    now = timezone.now()
    keys = {ref.get('activity_key') for ref in refs if isinstance(ref.get('activity_key'),str)}
    if not keys:
        return
    for run in SpaceActivity.objects.select_related('campaign').filter(
            space=user.space,campaign__key__in=keys,campaign__enabled=True):
        if not run.is_active(now):
            continue
        mode = run.campaign.config.get('mode')
        if mode not in (*FOUR_PLAYER_MODES,'landlord','number_duel'):
            continue
        key = run.campaign.key
        codes = {r.get('room_code') for r in refs if r.get('activity_key')==key and isinstance(r.get('room_code'),str)}
        if mode=='number_duel':
            query = open_campaign_rooms(NumberDuel.objects.filter(code__in=codes),run,now)
            for room in query.filter(status='waiting',deadline__gt=now,guest=None).select_related('host'):
                if offline(room,room.host_id,now) or not eligible(room.host,allow_verified_contact=True):
                    continue
                if room.host_id==user.pk:
                    yield (key,room.code),'joined'
                elif not same_player(room.host,user):
                    yield (key,room.code),'open'
            continue
        table, seat, seats = (LandlordTable,LandlordSeat,3) if mode=='landlord' else (FourPlayerTable,FourPlayerSeat,_capacity(mode))
        query = joinable_tables(table.objects.filter(code__in=codes),run,now)
        for room in query.prefetch_related(Prefetch('seats',queryset=seat.objects.select_related('user'))):
            if any(s.user_id==user.pk and not offline(room,user.pk,now) for s in room.seats.all()):
                yield (key,room.code),'joined'
            elif waiting_members(room,user,now,seats)[0]:
                yield (key,room.code),'open'


def invitation_messages(user, since):
    messages = Message.objects.filter(chat__chat_members__user=user, chat__chat_members__status=Member.ACTIVE,
        chat__space=user.space,chat__is_deleted=False,is_deleted=False,created_at__gte=since,chat__purpose=ChatPurposeChoice.NORMAL,
        type__in=[Kind.SUBMISSION_INVITE,Kind.CHRONELLE_INVITE,Kind.WEATHER_CITY_REQUEST,Kind.ACTIVITY]).exclude(
        hidden_states__user=user).select_related('chat','user').order_by('-pk')[:300]
    grouped={}
    for message in messages:
        grouped.setdefault(message.chat,[]).append(message.pk)
    visible=set()
    for chat, ids in grouped.items():
        if chat.has_active_member(user):
            visible.update(Message.visible_for_user(chat,user).filter(pk__in=ids).values_list('pk',flat=True))
    refs={}
    for message in messages:
        if message.pk not in visible:
            continue
        try:
            ref=json.loads(message.content)
        except ValueError:
            continue
        if not isinstance(ref,dict) or ref.get('response_to'):
            continue
        refs[message.pk]=ref
    rooms=dict(invitation_rooms(user,[ref for ref in refs.values() if ref.get('kind') in ROOMS]))
    for message in messages:
        if message.pk not in refs:
            continue
        ref=refs[message.pk]
        own=message.user_id==user.pk
        title=''
        if message.type==Kind.WEATHER_CITY_REQUEST:
            if not own and ref.get('weather_city_recipient_id')!=user.pk:
                continue
            kind,status='city',ref.get('weather_city_status')
        elif message.type==Kind.SUBMISSION_INVITE:
            record=SubmissionInvite.objects.select_related('chat').filter(pk=ref.get('invitation_id'),chat__space=user.space,
                chat__is_deleted=False).filter(Q(invitee=user)|Q(inviter=user)).first()
            if not record or (record.chat.research and not user.space.research_enabled):
                continue
            kind='research' if record.chat.research else 'submission'
            status=record.effective_status
        elif message.type==Kind.CHRONELLE_INVITE:
            kind='open' if ref.get('open_signup') else 'calendar'
            if kind=='calendar' and not own and ref.get('recipient_id')!=user.pk:
                continue
            title=str(ref.get('title',''))[:120]
            status=ref.get('status','pending')
            if user.pk in (ref.get('joined_user_ids') or []):
                status='joined'
            elif status in ('pending','open') and expired(ref.get('end')):
                status='expired'
        else:
            if ref.get('kind') not in ROOMS or not ref.get('room_code'):
                continue
            kind='game'
            status=rooms.get((str(ref.get('activity_key')),str(ref['room_code'])),'expired')
        yield dict(kind=kind,id=message.pk,chat=chat.pk,at=message.created_at.timestamp(),
                   who='' if message.is_anonymous else message.user.name,title=title,own=own,
                   status=status if status in ('pending','open','declined','expired','joined','accepted','shared','cancelled') else 'closed')


class ActionsView(View):
    @auth.require_user
    def get(self,request):
        user=request.user
        require_feature('inbox',user)
        since=timezone.now()-datetime.timedelta(days=90)
        rows=[]
        friends=Friendship.objects.filter(space=user.space,user_low__is_deleted=False,user_high__is_deleted=False,is_system_locked=False,
            status__in=[Relation.PENDING,Relation.ACCEPTED,Relation.REJECTED]).filter(
            Q(user_low=user)|Q(user_high=user)).filter(Q(status=Relation.PENDING)|Q(updated_at__gte=since)).exclude(
            requested_by=None).select_related('user_low','user_high').order_by('status','-updated_at')[:150]
        for row in friends:
            peer=row.user_high if row.user_low_id==user.pk else row.user_low
            rows.append(dict(kind='friend',id=peer.pk,who=peer.name,own=row.requested_by_id==user.pk,
                             at=row.updated_at.timestamp(),status={Relation.PENDING:'pending',
                             Relation.ACCEPTED:'accepted',Relation.REJECTED:'declined'}[row.status]))
        if user.space.chat_enabled:
            groups=ChatMember.objects.filter(user=user,chat__space=user.space,chat__is_deleted=False,chat__chat_type=ChatTypeChoice.GROUP,
                chat__purpose=ChatPurposeChoice.NORMAL,invited_by__isnull=False).filter(
                Q(status=Member.PENDING)|Q(updated_at__gte=since,status__in=[Member.ACTIVE,Member.REJECTED])
            ).select_related('chat','invited_by').order_by('status','-updated_at')[:150]
            for row in groups:
                rows.append(dict(kind='group',id=row.chat_id,who=row.invited_by.name,title=row.chat.title,
                    at=row.updated_at.timestamp(),own=False,status={Member.PENDING:'pending',Member.ACTIVE:'accepted',
                                                                  Member.REJECTED:'declined'}[row.status]))
            rows.extend(invitation_messages(user,since))
        if user.space.research_enabled:
            from Chat.research_inbox import inbox
            for event in inbox(user).filter(is_read=False).order_by('-created_at')[:50]:
                data=event.payload
                rows.append(dict(kind='task',id=event.pk,project=data.get('project_id'),task=data.get('task_id'),
                                 title=data.get('task_title') or data.get('project_title'),who='',own=False,
                                 at=event.created_at.timestamp(),status='pending'))
        return dict(items=sorted(rows,key=lambda row:row['at'],reverse=True))
