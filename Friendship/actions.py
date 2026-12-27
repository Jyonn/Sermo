"""Read projections only; each response still goes through its owning feature."""
import datetime
import json
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View
from Activity.models import NumberDuel, LandlordTable, FourPlayerTable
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
    for message in messages:
        if message.pk not in visible:
            continue
        try:
            ref=json.loads(message.content)
        except ValueError:
            continue
        if not isinstance(ref,dict) or ref.get('response_to'):
            continue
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
            table={'landlord_room':LandlordTable,'table_room':FourPlayerTable,'number_duel_room':NumberDuel}.get(ref.get('kind'))
            if not table or not ref.get('room_code'):
                continue
            kind='game'
            room=table.objects.filter(code=ref['room_code'],status='waiting').first()
            status='expired' if not room else 'open'
            if room and ((table is NumberDuel and user.pk in (room.host_id,room.guest_id))
                         or (table is not NumberDuel and room.seats.filter(user=user).exists())):
                status='joined'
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
