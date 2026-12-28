import datetime
import json
import re
from collections import defaultdict

from django.db import transaction
from django.db.models import Q, Count, Min, Max
from django.utils import timezone
from django.views import View

from Chat.models import Chat, ChatTypeChoice, ChatMemberStatusChoice, ChatPurposeChoice
from Friendship.models import Friendship, SavedReference, SharedMemory, PrivateContact
from Friendship.validators import FriendshipErrors
from Message.models import LinkPreview, LinkPreviewStatusChoice, Message, MessageTypeChoice as Kind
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


def music_summary(content):
    """Read share metadata without resolving URLs or starting preview jobs."""
    match = LinkPreview.URL_RE.search(content)
    url = match.group().rstrip(LinkPreview.TRAILING_PUNCTUATION) if match else ''
    try:
        song = LinkPreview._netease_song_id_from_url(url)
    except ValueError:
        song = None
    key = f'https://y.music.163.com/m/song?id={song}' if song else url.split('#', 1)[0]
    label = re.search(r'分享([^《\n]{1,100}?)的单曲《([^》\n]{1,150})》', content)
    return LinkPreview.hash_url(key), (label[2], label[1]) if label else ('', '')


def moment_page(request, category, subset, limit):
    if category == 'photo':
        subset = subset.select_related('media_resource__asset')
    items = list(subset.order_by('-created_at', '-pk')[:limit+1])
    summaries = {}
    previews = {}
    if category == 'music':
        summaries = {m.pk: music_summary(m.content) for m in items[:limit]}
        previews = {p.url_hash: p for p in LinkPreview.objects.filter(
            url_hash__in=[key for key, _ in summaries.values()], status=LinkPreviewStatusChoice.READY
        ).only('url_hash', 'provider_data', 'title', 'image_url')}
    moments = []
    for item in items[:limit]:
        row = dict(id=item.pk, category=category, at=item.created_at.timestamp(), text='', thumbnail='')
        if category == 'photo':
            row['video'] = item.type == Kind.VIDEO
            if item.media_resource_id:
                row['thumbnail'] = item.media_blob_uri(request, thumbnail=True)
        elif category == 'place':
            try:
                location = json.loads(item.content)
            except (ValueError, TypeError):
                location = {}
            if isinstance(location, dict) and isinstance(location.get('address'), str):
                row['text'] = location['address'].strip()[:500]
        else:
            key, (title, artist) = summaries[item.pk]
            preview = previews.get(key)
            if preview:
                info = preview.provider_data if isinstance(preview.provider_data, dict) else {}
                title = info.get('title') or title or preview.title
                artists = info.get('artists')
                if isinstance(artists, list):
                    artist = ' / '.join(a for a in artists if isinstance(a, str)) or artist
                cover = info.get('cover_url') or preview.image_url
                if isinstance(cover, str) and cover.startswith('https://'):
                    row['thumbnail'] = cover
            for field, value in [('text', title), ('artist', artist)]:
                row[field] = value.strip()[:200] if isinstance(value, str) and not LinkPreview.URL_RE.search(value) else ''
        moments.append(row)
    return moments, len(items) > limit


class TogetherView(View):
    @auth.require_user
    def get(self, request, peer_id):
        user = request.user
        relation = pair(user,peer_id)
        since = relation.responded_at or relation.created_at
        paging = 'category' in request.GET
        if paging:
            result = dict(moments=[], more=False)
        else:
            shared = SharedMemory.objects.filter(friendship=relation, created_at__gte=since)
            result = dict(since=since.timestamp(), entries=[memory(item, user) for item in shared.order_by('done','day','-pk')],
                          chat=None, counts={}, moments=[])
        if not user.space.chat_enabled:
            return result
        def active(uid):
            return Q(chat_members__user_id=uid,chat_members__status=ChatMemberStatusChoice.ACTIVE)
        chat = Chat.objects.filter(active(user.pk),space=user.space,is_deleted=False,
            chat_type=ChatTypeChoice.DIRECT,purpose=ChatPurposeChoice.NORMAL).filter(active(peer_id)).first()
        if not chat or not chat.has_active_member(user):
            return result
        # A timeline is viewer-specific. Only shared notes are written back.
        rows = Message.visible_for_user(chat,user).filter(created_at__gte=since,is_anonymous=False).exclude(
            type__in=[Kind.FLASH_IMAGE,Kind.SYSTEM,Kind.VOICE_CALL])
        categories = {
            'photo': rows.filter(type__in=[Kind.IMAGE, Kind.VIDEO]),
            'place': rows.filter(type=Kind.LOCATION),
            'music': rows.filter(type=Kind.TEXT).filter(
                Q(content__icontains='music.163.com') | Q(content__icontains='y.qq.com') |
                Q(content__icontains='pocklo.') | Q(content__icontains='163cn.tv/')),
        }
        if paging:
            category = request.GET['category']
            raw = request.GET.get('before', '')
            if category not in categories or not re.fullmatch('[0-9]{1,18}', raw):
                raise FriendshipErrors.INVALID_TARGET
            subset = categories[category]
            cursor = subset.filter(pk=int(raw)).only('pk', 'created_at').first()
            if not cursor:
                raise FriendshipErrors.INVALID_TARGET
            older = subset.filter(Q(created_at__lt=cursor.created_at) |
                                  Q(created_at=cursor.created_at, pk__lt=cursor.pk))
            moments, more = moment_page(request, category, older, 24)
            return dict(moments=moments, more=more)
        stats = rows.aggregate(count=Count('pk'),first=Min('created_at'),last=Max('created_at'))
        if stats['first']:
            result.update(first=stats['first'].timestamp(),last=stats['last'].timestamp(),
                          first_id=rows.order_by('created_at','pk').values_list('pk',flat=True).first())
        result.update(chat=chat.pk,count=stats['count'])
        for category, subset in categories.items():
            result['counts'][category] = subset.count()
            if result['counts'][category]:
                moments, _ = moment_page(request, category, subset, 12)
                result['moments'].extend(moments)
        return result

    @auth.require_user
    @transaction.atomic
    def post(self, request, peer_id):
        user,data=request.user,body(request)
        relation=pair(user,peer_id,True)
        shared=SharedMemory.objects.filter(friendship=relation,created_at__gte=relation.responded_at or relation.created_at)
        if valid_id(data.get('id')):
            item=shared.filter(pk=data['id']).first()
            if not item:
                raise FriendshipErrors.REQUEST_FORBIDDEN
            if data.get('remove') is True and item.author_id==user.pk:
                item.delete()
                return {}
            if item.kind!='task' or type(data.get('done')) is not bool:
                raise FriendshipErrors.REQUEST_FORBIDDEN
            item.done=data['done']
            item.save(update_fields=['done'])
        else:
            kind,title=data.get('kind'),label(data.get('title'),100)
            if kind not in ('task','date','note') or not title or shared.count()>=200:
                raise FriendshipErrors.INVALID_TARGET
            try:
                day=datetime.date.fromisoformat(data.get('day')) if kind=='date' else None
            except (TypeError,ValueError):
                raise FriendshipErrors.INVALID_TARGET
            check_user_text(request,title,ContentSafetyScene.SOCIAL)
            item=SharedMemory.objects.create(friendship=relation,author=user,day=day,kind=kind,title=title)
        return memory(item,user)
