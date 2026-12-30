import json
from django.test import TestCase
from django.urls import resolve, Resolver404
from Chat.models import Chat, ChatReadState
from Message.models import Message, MessageTypeChoice as Kind
from Space.models import Space
from User.models import User
from Friendship.models import Friendship, FriendshipStatusChoice, SavedReference
from utils import auth


class LibraryTests(TestCase):
    def setUp(self):
        space=Space.objects.create(name='Home',slug='home',email='test@example.org')
        self.me,self.peer,self.other=[User.create(space,name,verified=True) for name in ('A','B','C')]
        self.relation=Friendship.objects.create(space=space,user_low=self.me,user_high=self.peer,status=FriendshipStatusChoice.ACCEPTED)
        self.chat=Chat.get_or_create_direct(self.me,self.peer)
        self.message=Message.create(self.chat,self.peer,Kind.TEXT,'A🐱你好')
        self.tokens={u.pk:auth.get_login_token(u)['auth'] for u in [self.me,self.peer,self.other]}

    def call(self,user,path='favorites',**payload):
        headers={'HTTP_AUTHORIZATION':'Bearer '+self.tokens[user.pk]}
        url='/friends/'+path
        response=self.client.post(url,data=json.dumps(payload),content_type='application/json',**headers) if payload else self.client.get(url,**headers)
        return response.json()['body']

    def test_private_contact_endpoint_removed(self):
        with self.assertRaises(Resolver404):
            resolve('/friends/contact/'+str(self.peer.pk))

    def test_anniversary_notice_is_chat_activity_only_on_creation(self):
        route = 'together/'+str(self.peer.pk)
        fields = dict(kind='date', title='picnic', day='2024-02-29')
        self.assertTrue(self.call(self.me, route)['announces_dates'])
        self.assertIsNone(self.call(self.other, route, **fields))
        self.assertIsNone(self.call(self.me, route, **{**fields, 'day':'bad'}))
        self.assertFalse(Message.objects.filter(type=Kind.SYSTEM).exists())
        entry = self.call(self.me, route, **fields)
        notice = Message.objects.get(chat=self.chat, type=Kind.SYSTEM)
        self.assertEqual(notice.user_id, self.me.pk)
        self.assertEqual(json.loads(notice.content)['event'], 'anniversary_added')
        self.assertEqual(notice.sync_events.count(), 1)
        self.assertEqual(Message.latest_preview_for_user(self.chat, self.peer), notice)
        self.assertEqual(ChatReadState.unread_count(self.chat, self.peer), 1)
        self.assertIn('picnic', notice.system_message_text(self.peer))
        self.assertIn('2024-02-29', notice.system_message_text(self.me))
        self.assertEqual(self.call(self.me, route+'?overview=1')['count'], 1)
        self.call(self.me, route, id=entry['id'], **{**fields, 'title':'trip'})
        self.call(self.me, route, id=entry['id'], remove=True)
        self.assertEqual(Message.objects.filter(type=Kind.SYSTEM).count(), 1)

    def test_first_anniversary_respects_space_chat_setting(self):
        Friendship.objects.create(space=self.me.space, user_low=self.me, user_high=self.other,
                                  status=FriendshipStatusChoice.ACCEPTED)
        route = 'together/'+str(self.other.pk)
        fields = dict(kind='date', title='first day', day='2025-12-30')
        before = Chat.objects.count()
        Space.objects.filter(pk=self.me.space_id).update(chat_enabled=False)
        self.assertFalse(self.call(self.me, route)['announces_dates'])
        self.assertEqual(self.call(self.me, route, **fields)['title'], 'first day')
        self.assertEqual(Chat.objects.count(), before)
        self.assertFalse(Message.objects.filter(type=Kind.SYSTEM).exists())
        Space.objects.filter(pk=self.me.space_id).update(chat_enabled=True)
        self.call(self.me, route, **{**fields, 'title':'second day'})
        notice = Message.objects.get(type=Kind.SYSTEM)
        self.assertTrue(notice.chat.has_active_member(self.other))
        self.assertTrue(notice.chat.has_active_member(self.me))
        self.assertFalse(notice.chat.has_active_member(self.peer))

    def test_scope_and_revocation(self):
        args=dict(id=self.message.pk,source='chat')
        self.assertIsNone(self.call(self.other,**args))
        self.assertEqual(self.call(self.me,excerpt=dict(start=1,length=2),**args)['text'],'🐱你')
        self.assertEqual(self.call(self.me,note='note',tags=['tag','tag'],**args)['tags'],['tag'])
        self.assertEqual(SavedReference.objects.count(),1)
        self.assertEqual(self.call(self.peer)['items'],[])
        self.message.is_deleted=True
        self.message.save(update_fields=['is_deleted'])
        item=self.call(self.me)['items'][0]
        self.assertFalse(item['available'])
        self.assertNotIn('text',item)
        self.call(self.me,remove=True,**args)
        self.assertFalse(SavedReference.objects.exists())

    def test_daily_counts_are_visible_private_and_local(self):
        import datetime
        mine = 'together/'+str(self.peer.pk)
        theirs = 'together/'+str(self.me.pk)
        self.relation.created_at = datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
        self.relation.responded_at = self.relation.created_at
        self.relation.save()
        for minute, user in enumerate([self.peer, self.me, self.peer]):
            row = Message.objects.create(chat=self.chat, user=user, type=Kind.TEXT, content='secret')
            Message.objects.filter(pk=row.pk).update(created_at=datetime.datetime(
                2024, 1, 1, 15, 59, tzinfo=datetime.timezone.utc)+datetime.timedelta(minutes=minute))
        self.message.hide_for(self.me)
        for kind in (Kind.SYSTEM, Kind.FLASH_IMAGE, Kind.VOICE_CALL):
            Message.objects.create(chat=self.chat, user=self.me, type=kind)
        value = self.call(self.me, mine)
        self.assertEqual(value['daily'], [dict(day='2024-01-01', total=1, mine=0),
                                         dict(day='2024-01-02', total=2, mine=1)])
        self.assertEqual(value['count'], 3)
        self.assertEqual(self.call(self.peer, theirs)['count'], 4)
        self.assertNotIn('secret', str(value))
        self.assertIsNone(self.call(self.other, mine))

    def test_chat_statistics_and_overview(self):
        import datetime as dt
        from Sticker.models import StickerAsset
        base = dt.datetime(2024, 1, 6, 15, 50, tzinfo=dt.timezone.utc)  # Saturday 23:50
        self.relation.responded_at = base
        self.relation.save()
        self.message.hide_for(self.me)
        asset = StickerAsset.objects.create(content_hash='a'*64, storage_key='a.png')
        payload = json.dumps(dict(asset_id=asset.pk))
        for minute, sender, kind in [(0,self.peer,Kind.TEXT), (12,self.me,Kind.STICKER),
                                     (15,self.peer,Kind.STICKER), (45,self.me,Kind.IMAGE),
                                     (55,self.peer,Kind.TEXT), (120,self.me,Kind.VIDEO),
                                     (1450,self.peer,Kind.AUDIO), (1451,self.me,Kind.AUDIO),
                                     (1452,self.me,Kind.SYSTEM), (1452,self.me,Kind.FLASH_IMAGE),
                                     (1452,self.me,Kind.VOICE_CALL)]:
            m = Message.objects.create(chat=self.chat, user=sender, type=kind,
                                       content=payload if kind==Kind.STICKER else 'private')
            Message.objects.filter(pk=m.pk).update(created_at=base+dt.timedelta(minutes=minute))
        route = 'together/'+str(self.peer.pk)
        overview = self.call(self.me,route+'?overview=1')
        data = self.call(self.me,route+'?stats=all')
        self.assertEqual(overview['count'], 8)
        self.assertEqual(data['hours'], overview['hours'])
        self.assertEqual(data['hours'][23], [0,1])
        self.assertEqual(data['weekdays'][6], [3,2])
        self.assertEqual(data['formats']['sticker'], [1,1])
        self.assertEqual(data['openers'], dict(sessions=[1,2], days=[1,1], weekend=[1,1], late=[1,2]))
        self.assertEqual(data['streak'], 2)
        self.assertEqual(data['nights'], 2)
        self.assertEqual(data['crossings'], 1)
        self.assertEqual(data['busiest']['count'], 3)
        self.assertEqual(data['longest']['end']-data['longest']['start'], 900)
        self.assertEqual(data['stickers']['shared'],[dict(uri='http://testserver'+asset.resource_uri(),count=2)])
        self.assertNotIn('private', str(data))
        self.assertIsNone(self.call(self.other,route+'?stats=all'))
        self.assertIsNone(self.call(self.me,route+'?stats=bad'))

    def test_period_boundary_and_private_stickers(self):
        import datetime as dt
        from Sticker.models import StickerAsset
        asset = StickerAsset.objects.create(content_hash='e'*64,storage_key='e.png')
        base = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(
            hour=0,minute=0,second=0,microsecond=0)-dt.timedelta(days=29)
        self.relation.responded_at = base-dt.timedelta(days=2)
        self.relation.save()
        self.message.hide_for(self.me)
        for i, offset in enumerate([-5, 0, 1, 2, 3, 4]):
            m=Message.objects.create(chat=self.chat,user=self.me if i%2 else self.peer,type=Kind.STICKER,
                                     content=json.dumps(dict(asset_id=asset.pk)),is_anonymous=i==3)
            Message.objects.filter(pk=m.pk).update(created_at=base+dt.timedelta(minutes=offset))
            if i==2:
                m.hide_for(self.me)
            if i==4:
                Message.objects.filter(pk=m.pk).update(is_deleted=True)
        route='together/'+str(self.peer.pk)+'?stats='
        stats=self.call(self.me,route+'30')
        self.assertEqual(stats['first'],base.date().isoformat())
        self.assertEqual(stats['openers']['sessions'],[0,0])
        self.assertEqual(stats['stickers']['mine'][0]['count'],2)
        self.assertEqual(stats['stickers']['shared'],[])
        self.assertEqual(self.call(self.me,route+'90')['openers']['sessions'],[0,1])
        self.assertEqual(self.call(self.me,route+'year')['today'],stats['today'])

    def test_only_owner_can_edit_or_remove_shared_dates(self):
        mine = 'together/'+str(self.peer.pk)
        theirs = 'together/'+str(self.me.pk)
        for kind in ['task','note']:
            self.assertIsNone(self.call(self.me, mine, kind=kind, title='old'))
        fields = dict(kind='date', title='picnic', day='2024-02-29')
        row = self.call(self.me, mine, **fields)
        self.assertEqual(self.call(self.peer, theirs)['entries'][0]['day'], fields['day'])
        fields.update(title='trip', id=row['id'])
        self.assertIsNone(self.call(self.peer, theirs, **fields))
        self.assertEqual(self.call(self.me, mine, **fields)['title'], 'trip')
        self.assertIsNone(self.call(self.peer, theirs, remove=True, id=row['id']))
        self.call(self.me, mine, remove=True, id=row['id'])
        self.assertEqual(self.call(self.peer, theirs)['entries'], [])
        self.relation.status=FriendshipStatusChoice.DELETED
        self.relation.save()
        self.assertIsNone(self.call(self.me,mine))

    def test_inbox_scoped_and_tracks_source(self):
        row=Message.objects.create(chat=self.chat,user=self.peer,type=Kind.WEATHER_CITY_REQUEST,content=json.dumps(
            dict(weather_city_recipient_id=self.me.pk,weather_city_status='pending',weather_city_id='hidden')))
        items=self.call(self.me,'inbox')['items']
        self.assertEqual(items[0]['status'],'pending')
        self.assertNotIn('hidden',str(items))
        self.assertFalse(any(item['kind']=='city' for item in self.call(self.other,'inbox')['items']))
        row.is_deleted=True
        row.save()
        self.assertFalse(any(item['kind']=='city' for item in self.call(self.me,'inbox')['items']))

    def test_flash_never_saved(self):
        Message.objects.filter(pk=self.message.pk).update(type=Kind.FLASH_IMAGE)
        self.assertIsNone(self.call(self.me,id=self.message.pk,source='chat'))
        self.assertFalse(SavedReference.objects.exists())
