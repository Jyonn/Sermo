import datetime
import json
import re
from collections import defaultdict

from django.db import transaction
from django.db.models import Q, Count, F, ExpressionWrapper, DateTimeField
from django.db.models.functions import ExtractHour, TruncDate
from django.utils import timezone
from django.views import View

from Chat.models import Chat, ChatTypeChoice, ChatMemberStatusChoice, ChatPurposeChoice
from Friendship.chat_stats import RANGES, statistics
from Friendship.models import Friendship, SavedReference, SharedMemory, PrivateContact
from Friendship.validators import FriendshipErrors
from Message.models import Message, MessageTypeChoice as Kind
from PlatformAdmin.operations import require_feature
from Square.models import Statement
from utils import auth
from utils.content_safety import ContentSafetyScene, check_user_text


def body(request):
    try:
        data = json.loads(request.body) if len(request.body) <= 32768 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise FriendshipErrors.INVALID_TARGET
    return data


def valid_id(value):
    return type(value) is int and 0 < value < 2**63


def label(value, maximum):
    if not isinstance(value, str) or len(value) > maximum:
        raise FriendshipErrors.INVALID_TARGET
    return value.strip()


def originals(user, refs):
    # Resolve the live source on every read, including after recall, hidden
    # history, removed friendships and changes to Square audiences.
    found = {}
    posts = [ref.original for ref in refs if ref.source == 'post']
    if posts and user.space.group_square_enabled and user.space.verification_tier != 'email':
        for post in Statement.visible_for(user).filter(pk__in=posts):
            found['post', post.pk] = dict(category='post', text=post.text, chat=None)
    ids = [ref.original for ref in refs if ref.source == 'chat']
    if not user.space.chat_enabled or not ids:
        return found
    groups = defaultdict(list)
    for mid, cid in Message.objects.filter(pk__in=ids,chat__space=user.space).values_list('pk','chat_id'):
        groups[cid].append(mid)
    for chat in Chat.objects.filter(pk__in=groups, is_deleted=False,space=user.space):
        if chat.submission or not chat.has_active_member(user):
            continue
        for msg in Message.visible_for_user(chat,user).filter(pk__in=groups[chat.pk]).exclude(
                type__in=(Kind.FLASH_IMAGE,Kind.SYSTEM,Kind.VOICE_CALL,Kind.OFFICIAL_NOTICE)).prefetch_related('chat_mentions__user'):
            category = {Kind.IMAGE:'photo',Kind.VIDEO:'video',Kind.AUDIO:'audio',Kind.FILE:'file',
                        Kind.STICKER:'sticker',Kind.LOCATION:'place',Kind.TEXT:'text'}.get(msg.type,'card')
            text = msg.readable_text() if msg.type==Kind.TEXT else ''
            if re.search(r'https?://', text, flags=re.I):
                category = 'music' if re.search(r'music\.163\.com|y\.qq\.com|pocklo\.',text,re.I) else 'link'
            if msg.type == Kind.FILE:
                text = str(Message._parse_payload(msg.content).get('file_name') or '')
            found['chat',msg.pk] = dict(category=category,text=text,chat=chat.pk)
    return found


def serialize(ref, sources):
    source = sources.get((ref.source,ref.original))
    data = dict(id=ref.original,source=ref.source,note=ref.note,tags=ref.tags,available=bool(source),
                saved_at=ref.created_at.timestamp())
    if source:
        text = source['text']
        if ref.excerpt:
            start = ref.excerpt['start']
            text = text[start:start+ref.excerpt['length']]
        data.update({**source,'text':text[:1000]})
    return data


class FavoritesView(View):
    @auth.require_user
    def get(self, request):
        user = request.user
        require_feature('favorites',user)
        refs = SavedReference.objects.filter(owner=user)
        if request.GET.get('posts') == '1':
            return dict(ids=list(refs.filter(source='post').values_list('original',flat=True)))
        if request.GET.get('before'):
            raw = request.GET['before']
            if not raw.isdecimal() or len(raw)>18:
                raise FriendshipErrors.INVALID_TARGET
            refs = refs.filter(pk__lt=int(raw))
        page = list(refs.order_by('-pk')[:51])
        sources = originals(user,page[:50])
        return dict(items=[serialize(r,sources) for r in page[:50]],before=page[49].pk if len(page)>50 else None)

    @auth.require_user
    def post(self, request):
        user = request.user
        require_feature('favorites',user)
        data = body(request)
        if 'import_posts' in data:
            ids = data['import_posts']
            if not isinstance(ids,list) or len(ids)>100 or not all(valid_id(i) for i in ids):
                raise FriendshipErrors.INVALID_TARGET
            user.space.require_square_enabled()
            visible = list(Statement.visible_for(user).filter(pk__in=ids).values_list('pk',flat=True))
            SavedReference.objects.bulk_create([SavedReference(owner=user,original=i,source='post')
                                                for i in reversed(ids) if i in visible],ignore_conflicts=True)
            return dict(ids=visible)
        source, pk = data.get('source'), data.get('id')
        if source not in ('post','chat') or not valid_id(pk):
            raise FriendshipErrors.INVALID_TARGET
        key = dict(owner=user,source=source,original=pk)
        if data.get('remove') is True:
            SavedReference.objects.filter(**key).delete()
            return {}
        sources = originals(user,[SavedReference(**key)])
        if (source,pk) not in sources:
            raise FriendshipErrors.REQUEST_FORBIDDEN
        attrs = {}
        if 'note' in data:
            attrs['note'] = label(data['note'],500)
        if 'tags' in data:
            tags = data['tags']
            if not isinstance(tags,list) or len(tags)>10:
                raise FriendshipErrors.INVALID_TARGET
            attrs['tags'] = list(dict.fromkeys(label(t,24) for t in tags if label(t,24)))
        if 'excerpt' in data:
            excerpt = data['excerpt']
            start = excerpt.get('start') if isinstance(excerpt,dict) else None
            length = excerpt.get('length') if isinstance(excerpt,dict) else None
            if (source!='chat' or type(start) is not int or start<0 or not valid_id(length)
                    or start+length>len(sources[source,pk]['text'])):
                raise FriendshipErrors.INVALID_TARGET
            attrs['excerpt'] = dict(start=start,length=length)
        elif data.get('whole') is True:
            attrs['excerpt'] = {}
        ref,_ = SavedReference.objects.update_or_create(**key,defaults=attrs)
        return serialize(ref,sources)


def pair(user, peer, writing=False, feature='relationships'):
    require_feature(feature,user)
    if not valid_id(peer) or peer==user.pk:
        raise FriendshipErrors.REQUEST_FORBIDDEN
    queryset = Friendship.accepted_relations_of(user)
    if writing:
        queryset = queryset.select_for_update()
    friendship = queryset.filter(user_low_id=min(user.pk,peer),user_high_id=max(user.pk,peer)).first()
    if not friendship:
        raise FriendshipErrors.REQUEST_FORBIDDEN
    return friendship


class ContactView(View):
    @auth.require_user
    def get(self, request, peer_id):
        relation = pair(request.user,peer_id,feature='profile')
        note = PrivateContact.objects.filter(owner=request.user,friendship=relation).values('note','tags').first()
        return note or dict(note='',tags=[])

    @auth.require_user
    @transaction.atomic
    def post(self, request, peer_id):
        relation = pair(request.user,peer_id,writing=True,feature='profile')
        data = body(request)
        note = label(data.get('note'),300)
        tags = data.get('tags')
        if not isinstance(tags,list) or len(tags)>8:
            raise FriendshipErrors.INVALID_TARGET
        tags = list(dict.fromkeys(label(t,16) for t in tags if label(t,16)))
        key = dict(owner=request.user, friendship=relation)
        if not note and not tags:
            PrivateContact.objects.filter(**key).delete()
        else:
            PrivateContact.objects.update_or_create(**key,defaults=dict(note=note,tags=tags))
        return dict(note=note,tags=tags)


def memory(row, user):
    return dict(id=row.pk,kind=row.kind,title=row.title,day=row.day.isoformat() if row.day else '',
                done=row.done,mine=user.pk==row.author_id)


def anniversaries(relation):
    return SharedMemory.objects.filter(friendship=relation, kind='date', day__isnull=False,
                                       created_at__gte=relation.responded_at or relation.created_at)


class TogetherView(View):
    @auth.require_user
    def get(self, request, peer_id):
        user = request.user
        relation = pair(user, peer_id)
        since = relation.responded_at or relation.created_at
        period = request.GET.get('stats')
        if period is not None and period not in RANGES:
            raise FriendshipErrors.INVALID_TARGET
        # Keep empty collection fields for clients still running the old drawer.
        result = dict(since=since.timestamp(), entries=[] if period else [memory(item, user) for item in
                      anniversaries(relation).order_by('day', 'pk')], chat=None, counts={}, moments=[], daily=[])
        if not user.space.chat_enabled:
            return result

        def active(uid):
            return Q(chat_members__user_id=uid, chat_members__status=ChatMemberStatusChoice.ACTIVE)

        chat = Chat.objects.filter(active(user.pk), space=user.space, is_deleted=False,
            chat_type=ChatTypeChoice.DIRECT, purpose=ChatPurposeChoice.NORMAL).filter(active(peer_id)).first()
        if not chat or not chat.has_active_member(user):
            return result
        rows = Message.visible_for_user(chat, user).filter(
            created_at__gte=since, is_anonymous=False, user_id__in=(user.pk, peer_id)
        ).exclude(type__in=[Kind.FLASH_IMAGE, Kind.SYSTEM, Kind.VOICE_CALL])
        if period:
            return statistics(rows, user.pk, since, period, request)
        # Same Shanghai calendar as message search, even without MySQL time zone tables.
        wall_clock = ExpressionWrapper(F('created_at') + datetime.timedelta(hours=8), output_field=DateTimeField())
        if request.GET.get('overview') == '1':
            hours = [[0, 0] for _ in range(24)]
            hour = ExtractHour(wall_clock, tzinfo=datetime.timezone.utc)
            for row in rows.order_by().annotate(hour=hour).values('hour', 'user_id').annotate(total=Count('pk')):
                hours[row['hour']][int(row['user_id'] != user.pk)] = row['total']
            result.update(chat=chat.pk, hours=hours, count=sum(map(sum, hours)),
                          first_id=rows.order_by('created_at', 'pk').values_list('pk', flat=True).first())
            return result
        days = rows.order_by().annotate(day=TruncDate(wall_clock, tzinfo=datetime.timezone.utc)).values('day').annotate(
            total=Count('pk'), mine=Count('pk', filter=Q(user_id=user.pk))).order_by('day')
        result['daily'] = [dict(day=row['day'].isoformat(), total=row['total'], mine=row['mine']) for row in days]
        result.update(chat=chat.pk, count=sum(row['total'] for row in result['daily']))
        if result['daily']:
            result['first_id'] = rows.order_by('created_at', 'pk').values_list('pk', flat=True).first()
        return result

    @auth.require_user
    @transaction.atomic
    def post(self, request, peer_id):
        user, data = request.user, body(request)
        relation = pair(user, peer_id, True)
        shared = anniversaries(relation)
        if 'id' in data:
            if not valid_id(data['id']):
                raise FriendshipErrors.INVALID_TARGET
            item = shared.filter(pk=data['id'], author=user).first()
            if not item:
                raise FriendshipErrors.REQUEST_FORBIDDEN
            if data.get('remove') is True:
                item.delete()
                return {}
        else:
            if shared.count() >= 200:
                raise FriendshipErrors.INVALID_TARGET
            item = SharedMemory(friendship=relation, author=user, kind='date')
        title = label(data.get('title'), 100)
        if data.get('kind') != 'date' or not title:
            raise FriendshipErrors.INVALID_TARGET
        try:
            item.day = datetime.date.fromisoformat(data.get('day'))
        except (TypeError, ValueError):
            raise FriendshipErrors.INVALID_TARGET
        check_user_text(request, title, ContentSafetyScene.SOCIAL)
        item.title = title
        item.save()
        return memory(item, user)
