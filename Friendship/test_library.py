import json
from django.test import TestCase
from Chat.models import Chat
from Message.models import LinkPreview, LinkPreviewStatusChoice, Message, MessageTypeChoice as Kind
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

    def test_private_notes_not_shared_with_contact(self):
        route='contact/'+str(self.peer.pk)
        note=self.call(self.me,route,note='sunday',tags=['team','team'])
        self.assertEqual(note,dict(note='sunday',tags=['team']))
        self.assertEqual(self.call(self.me,route),note)
        self.assertEqual(self.call(self.peer,'contact/'+str(self.me.pk))['note'],'')
        self.assertIsNone(self.call(self.other,route,note='write',tags=[]))
        self.relation.delete()
        self.assertIsNone(self.call(self.me,route))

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

    def test_private_timeline_and_shared_todo(self):
        mine='together/'+str(self.peer.pk)
        theirs='together/'+str(self.me.pk)
        self.assertEqual(self.call(self.me,mine)['count'],1)
        self.message.hide_for(self.me)
        self.assertEqual(self.call(self.me,mine)['count'],0)
        self.assertEqual(self.call(self.peer,theirs)['count'],1)
        self.assertIsNone(self.call(self.other,mine))
        row=self.call(self.me,mine,kind='task',title='picnic')
        self.assertTrue(self.call(self.peer,theirs,done=True,id=row['id'])['done'])
        self.assertIsNone(self.call(self.peer,theirs,remove=True,id=row['id']))
        self.relation.status=FriendshipStatusChoice.DELETED
        self.relation.save()
        self.assertIsNone(self.call(self.me,mine))

    def test_memory_labels_expose_only_preview_fields(self):
        url = 'https://y.music.163.com/m/song?id=123'
        LinkPreview.objects.create(url=url, url_hash=LinkPreview.hash_url(url),
            status=LinkPreviewStatusChoice.READY,
            provider_data=dict(title='Song', artists=['Alice', 'Bob'], cover_url='https://example.org/a.png',
                               audio_url='private'))
        for text in [url+'&tracking=1', '分享A的单曲《B》https://music.163.com/song?id=456',
                     'https://pocklo.jyonn.space/share/secret']:
            Message.objects.create(chat=self.chat, user=self.peer, type=Kind.TEXT, content=text)
        result = self.call(self.me, 'together/'+str(self.peer.pk))
        unknown, parsed, cached = result['moments']
        self.assertEqual(unknown['text'], '')
        self.assertEqual((parsed['text'], parsed['artist']), ('B', 'A'))
        self.assertEqual((cached['text'], cached['artist']), ('Song', 'Alice / Bob'))
        self.assertEqual(cached['thumbnail'], 'https://example.org/a.png')
        self.assertNotIn('private', str(result))
        self.assertNotIn('secret', str(result))

    def test_place_history_cursor_is_scoped_and_stable(self):
        route = 'together/'+str(self.peer.pk)
        places = [Message.objects.create(chat=self.chat, user=self.peer, type=Kind.LOCATION,
            content=json.dumps(dict(address='Place '+str(i), latitude=1))) for i in range(39)]
        Message.objects.filter(chat=self.chat, type=Kind.LOCATION).update(created_at=places[-1].created_at)
        places[1].hide_for(self.me)
        first = self.call(self.me, route)
        self.assertEqual(first['counts']['place'], 38)
        self.assertEqual(len(first['moments']), 12)
        self.assertEqual(first['moments'][0]['text'], 'Place 38')
        self.assertNotIn('latitude', str(first))
        path = route+'?category=place&before='
        next_path = path+str(first['moments'][-1]['id'])
        self.assertIsNone(self.call(self.other, next_path))
        self.assertIsNone(self.call(self.me, path+str(places[1].pk)))
        second = self.call(self.me, next_path)
        self.assertTrue(second['more'])
        last = self.call(self.me, path+str(second['moments'][-1]['id']))
        self.assertFalse(last['more'])
        self.assertEqual([row['id'] for row in first['moments']+second['moments']+last['moments']],
                         [p.pk for p in reversed(places) if p != places[1]])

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
