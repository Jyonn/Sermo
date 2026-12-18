import json
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from Activity.models import ActivityCampaign, ActivityService, RecordShopDiscovery
from Activity.record_shop import award, claim_singer, set_equipped_singer
from Chat.models import Chat
from Friendship.models import Friendship
from Message.models import ForwardBundleItem, MediaAsset, MediaResource, Message, MessageTypeChoice
from Space.models import Space
from User.models import User
from utils import auth


class MessageForwardingTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(
            name='Forwarding', slug='forwarding', email='admin@example.com', admin_phone_verified_at=timezone.now(),
        )
        self.user = User.create(self.space, 'Sender', email='sender@example.com', verified=True)
        self.peer = User.create(self.space, 'Peer', email='peer@example.com', verified=True)
        self.target_peer = User.create(self.space, 'Target', email='target@example.com', verified=True)
        Friendship.ensure_locked_friendship(self.user, self.peer)
        Friendship.ensure_locked_friendship(self.user, self.target_peer)
        self.source_chat = Chat.get_or_create_direct(self.user, self.peer)
        self.target_chat = Chat.get_or_create_direct(self.user, self.target_peer)

    def authorization(self):
        return dict(HTTP_AUTHORIZATION=f"Bearer {auth.get_login_token(self.user)['auth']}")

    def post_forward(self, message_ids, mode, **extra):
        return self.client.post(
            '/messages/forward',
            data=json.dumps({
                'message_ids': message_ids,
                'target_chat_ids': [self.target_chat.id],
                'mode': mode,
                **extra,
            }),
            content_type='application/json',
            **self.authorization(),
        )

    def test_excerpt_forward_is_plain_text_only_and_must_match_visible_source(self):
        source = Message.objects.create(chat=self.source_chat, user=self.peer, type=MessageTypeChoice.TEXT,
                                        content='前👋文 https://example.org 目标文字 结尾')
        part = dict(offset=4, text=' 目标文字 ')
        for mode, data in [('bundle', part), ('individual', part), ('excerpt', None),
                           ('excerpt', dict(offset=0, text='冒充原话')), ('excerpt', dict(offset=-1, text='尾'))]:
            self.post_forward([source.id], mode, excerpt=data)
            self.assertFalse(Message.objects.filter(chat=self.target_chat, type=MessageTypeChoice.TEXT).exists())
        result = self.post_forward([source.id], 'excerpt', excerpt=part)
        self.assertEqual(result.status_code, 200, result.content)
        forwarded = Message.objects.get(chat=self.target_chat, type=MessageTypeChoice.TEXT)
        self.assertEqual(forwarded.content, part['text'])
        self.assertIsNone(forwarded.reply_to)
        self.assertNotIn('example.org', result.content.decode())

    def test_excerpt_cannot_bypass_visibility_or_forward_multiple_messages(self):
        Friendship.ensure_locked_friendship(self.peer, self.target_peer)
        hidden_chat = Chat.get_or_create_direct(self.peer, self.target_peer)
        hidden = Message.objects.create(chat=hidden_chat, user=self.peer, type=MessageTypeChoice.TEXT, content='hidden')
        source = Message.objects.create(chat=self.source_chat, user=self.peer, type=MessageTypeChoice.TEXT, content='hidden')
        other = Message.objects.create(chat=self.source_chat, user=self.peer, type=MessageTypeChoice.TEXT, content='hidden')
        for ids in ([hidden.pk], [source.pk, other.pk]):
            self.post_forward(ids, 'excerpt', excerpt=dict(offset=0, text='hi'))
            self.assertFalse(Message.objects.filter(chat=self.target_chat, type=MessageTypeChoice.TEXT).exists())

    def test_excerpt_reply_keeps_correct_occurrence_and_hides_recalled_text(self):
        source = Message.objects.create(chat=self.source_chat, user=self.peer, type=MessageTypeChoice.TEXT,
                                        content='👋你好，第二次你好！')
        def reply(offset):
            return self.client.post('/messages/?chat_id=' + str(self.source_chat.id), data=json.dumps({
                'type': MessageTypeChoice.TEXT, 'content': '收到', 'reply_to_message_id': source.pk,
                'excerpt': dict(offset=offset, text='你好'),
            }), content_type='application/json', **self.authorization())
        reply(3)
        self.assertFalse(Message.objects.filter(reply_to=source).exists())
        result = reply(7)
        self.assertEqual(result.status_code, 200, result.content)
        message = Message.objects.get(reply_to=source)
        payload = message.jsonl()['reply_to']
        self.assertEqual(payload['content'], '你好')
        self.assertEqual(payload['excerpt'], dict(offset=7, before='👋你好，第二次', after='！'))
        message.reply_to.is_deleted = True
        payload = message._reply_to_payload()
        self.assertNotIn('excerpt', payload)
        self.assertNotIn('你好', payload['content'])

    def test_individual_forward_reuses_media_asset(self):
        asset = MediaAsset.objects.create(
            source_key='sermo/messages/image/source.jpg',
            source_uri='https://example.com/sermo/messages/image/source.jpg',
            kind=MediaAsset.KIND_IMAGE,
            status=MediaAsset.STATUS_READY,
        )
        resource = MediaResource.acquire(self.peer, asset, MediaAsset.KIND_IMAGE, 'source.jpg')
        source = Message.objects.create(
            chat=self.source_chat,
            user=self.peer,
            type=MessageTypeChoice.IMAGE,
            content=json.dumps({'kind': 'image', 'uri': asset.source_uri}),
            media_resource=resource,
        )

        response = self.post_forward([source.id], 'individual')

        self.assertEqual(response.status_code, 200, response.content)
        forwarded = Message.objects.get(chat=self.target_chat, type=MessageTypeChoice.IMAGE)
        self.assertEqual(forwarded.media_resource.asset_id, asset.id)
        source.remove()
        self.assertFalse(forwarded.is_deleted)
        self.assertEqual(forwarded.media_resource.asset_id, asset.id)

    def test_individual_forward_joins_the_senders_felt_series(self):
        album = dict(id='jj-example', name='示例专辑', title='示例曲', tier='gold',
                     cover='https://example.com/jj.webp', probability=1)
        campaign = ActivityCampaign.objects.create(
            key='record-shop', title='回声唱片铺', event_key='record-shop.share', duration_seconds=30 * 86400,
            config={'mode': 'record_shop', 'portraits': {'jj': 'https://example.com/jj-doll.webp'}, 'albums': {'jj': [album]}},
        )
        run = ActivityService.claim_for_space(campaign, self.space, timezone.now() - timedelta(days=1))
        award(run, self.user, 'share', 'jj:testing', 30)
        claim_singer(campaign.key, self.user, 'jj')
        set_equipped_singer(self.user, 'jj')
        source = Message.objects.create(
            chat=self.source_chat, user=self.peer, type=MessageTypeChoice.TEXT, content='猪是这样想的',
            appearance={'record_shop': {'artist': 'jj', 'portrait': 'https://example.com/source.webp'}},
        )
        first = Message.create(self.target_chat, self.user, MessageTypeChoice.TEXT, '测试1', client_message_id='device-1')

        response = self.post_forward([source.id], 'individual')
        self.assertEqual(response.status_code, 200, response.content)
        delivery = response.json()['body']['messages'][0]['message']
        third = Message.create(self.target_chat, self.user, MessageTypeChoice.TEXT, '哈哈3', client_message_id='device-2')

        self.assertEqual(delivery['record_shop'], first.appearance['record_shop'])
        latest = list(reversed(Message.latest(self.target_chat, 3, user=self.target_peer)))
        self.assertEqual([message['message_id'] for message in latest], [first.id, delivery['message_id'], third.id])
        self.assertEqual([message['record_shop']['series_start_id'] for message in latest], [first.id] * 3)
        self.assertEqual([message['record_shop']['album']['id'] for message in latest], ['jj-example'] * 3)
        self.assertFalse(RecordShopDiscovery.objects.exists())

    def test_individual_forward_preserves_source_singer_without_an_equipped_singer(self):
        album = dict(id='jay-example', name='唱片', title='试听', tier='gold', cover='https://example.com/jay.webp')
        source = Message.objects.create(
            chat=self.source_chat, user=self.peer, type=MessageTypeChoice.TEXT, content='原来的主题气泡',
            appearance={'record_shop': {
                'artist': 'jay', 'portrait': 'https://example.com/jay-doll.webp',
                'album': album, 'series_start_id': 999, 'first': True,
            }},
        )

        response = self.post_forward([source.id], 'individual')
        self.assertEqual(response.status_code, 200, response.content)
        delivery = response.json()['body']['messages'][0]['message']
        self.assertEqual(delivery['record_shop'], {
            'artist': 'jay', 'portrait': 'https://example.com/jay-doll.webp',
            'album': album, 'series_start_id': delivery['message_id'],
        })

    def test_bundle_keeps_snapshot_after_original_is_recalled(self):
        self.peer.chat_bubble_style = 'comic'
        self.peer.avatar_frame_style = 'polaroid'
        self.peer.save(update_fields=['chat_bubble_style', 'avatar_frame_style'])
        first = Message.create(self.source_chat, self.peer, MessageTypeChoice.TEXT, 'First line')
        second = Message.create(self.source_chat, self.user, MessageTypeChoice.TEXT, 'Second line')

        self.peer.chat_bubble_style = 'default'
        self.peer.avatar_frame_style = 'none'
        self.peer.save(update_fields=['chat_bubble_style', 'avatar_frame_style'])

        response = self.post_forward([first.id, second.id], 'bundle')

        self.assertEqual(response.status_code, 200, response.content)
        forwarded = Message.objects.get(chat=self.target_chat, type=MessageTypeChoice.FORWARD_BUNDLE)
        self.assertEqual(ForwardBundleItem.objects.filter(bundle=forwarded.forward_bundle).count(), 2)
        first.remove()
        payload = forwarded._payload_for_type()
        self.assertEqual([item['content'] for item in payload['items']], ['First line', 'Second line'])
        self.assertEqual(payload['first_person_user_id'], self.user.id)
        self.assertEqual(payload['items'][0]['author']['chat_bubble_style'], 'comic')
        self.assertEqual(payload['items'][0]['author']['avatar_frame_style'], 'polaroid')

    def test_voice_cannot_be_forwarded_individually(self):
        asset = MediaAsset.objects.create(
            source_key='sermo/messages/audio/source.m4a',
            source_uri='https://example.com/sermo/messages/audio/source.m4a',
            kind=MediaAsset.KIND_AUDIO,
            status=MediaAsset.STATUS_READY,
            duration_seconds=5,
        )
        resource = MediaResource.acquire(self.peer, asset, MediaAsset.KIND_AUDIO, 'source.m4a')
        voice = Message.objects.create(
            chat=self.source_chat, user=self.peer, type=MessageTypeChoice.AUDIO,
            content=json.dumps({'kind': 'audio', 'uri': asset.source_uri, 'duration_seconds': 5}),
            media_resource=resource,
        )
        text = Message.create(self.source_chat, self.peer, MessageTypeChoice.TEXT, 'Hello')

        for source_ids in ([voice.id], [text.id, voice.id]):
            with self.subTest(source_ids=source_ids):
                response = self.post_forward(source_ids, 'individual')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertFalse(Message.objects.filter(chat=self.target_chat).exists())

        response = self.post_forward([voice.id], 'bundle')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(Message.objects.filter(chat=self.target_chat, type=MessageTypeChoice.FORWARD_BUNDLE).exists())

        own_voice = Message.objects.create(
            chat=self.source_chat, user=self.user, type=MessageTypeChoice.AUDIO,
            content=voice.content, media_resource=MediaResource.acquire(self.user, asset, MediaAsset.KIND_AUDIO, 'source.m4a'),
        )
        response = self.post_forward([own_voice.id], 'individual')
        self.assertEqual(response.status_code, 200, response.content)
        forwarded = Message.objects.get(chat=self.target_chat, type=MessageTypeChoice.AUDIO)
        self.assertEqual(forwarded.media_resource.asset_id, asset.id)
        self.assertEqual(forwarded._payload_for_type()['duration_seconds'], 5)
