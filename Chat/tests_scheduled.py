import json
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatReadState, ChatTypeChoice, ScheduledMessage
from Chat.scheduled import BEIJING, dispatch_batch, quota
from Message.models import MediaAsset, MediaResource, Message, MessageEvent, MessageTypeChoice
from Sticker.models import StickerAsset, UserSticker
from Sticker.services import delete_unreferenced_sticker_asset
from Space.models import Space
from User.models import NotificationEvent, User, UserStateEvent
from utils.auth import get_login_token


class ScheduleTests(TestCase):
    def setUp(self):
        space = Space.objects.create(name='Test', slug='scheduled', email='test@example.com',
                                     admin_phone_verified_at=timezone.now())
        self.me, self.peer, self.other = [User.create(space=space, name=name) for name in ('VIP', 'Friend', 'Member')]
        self.me.is_permanent_vip = True
        self.me.growth_score = 20000
        self.me.password = '!test'
        self.me.save(update_fields=['is_permanent_vip', 'growth_score', 'password'])
        Chat.ensure_direct_friendship(self.me, self.peer)
        self.chat = Chat.get_or_create_direct(self.me, self.peer)
        self.group = Chat.objects.create(space=space, chat_type=ChatTypeChoice.GROUP, created_by=self.me)
        self.tokens = {}
        for user in (self.me, self.peer, self.other):
            ChatMember.objects.create(chat=self.group, user=user, status=ChatMemberStatusChoice.ACTIVE)
            self.tokens[user.pk] = 'Bearer ' + get_login_token(user)['auth']
        self.at = int(timezone.now().timestamp()) + 3600

    def api(self, data=None, *, user=None, chat=None, status=200):
        path = f'/chats/{(chat or self.chat).pk}/scheduled'
        headers = {'HTTP_AUTHORIZATION': self.tokens[(user or self.me).pk]}
        result = self.client.get(path, **headers) if data is None else self.client.post(
            path, data, content_type='application/json', **headers)
        self.assertEqual(result.status_code, status, result.content[:250])
        return result.json()['body']

    def create(self, **values):
        return dict(dict(action='create', request_id=str(uuid4()), scheduled_at=self.at, content='secret'), **values)

    @staticmethod
    def change(item, action, **values):
        return dict(id=item['id'], version=item['version'], action=action, **values)

    def due(self):
        ScheduledMessage.objects.update(scheduled_at=timezone.now(), next_attempt_at=timezone.now())

    def media(self, name):
        key = f'sermo/messages/{name}/{uuid4().hex}'
        asset = MediaAsset.objects.create(source_key=key, source_uri='https://example.org/' + key,
            file_size=5120, status=MediaAsset.STATUS_READY, kind=MediaAsset.kind_for_name(name))
        return MediaResource.objects.create(owner=self.me, asset=asset, kind=asset.kind, file_name='sample')

    def test_media_batch_delivery_and_retention(self):
        resources = [self.media(kind) for kind in ('image', 'video', 'audio', 'file')]
        data = dict(action='batch', visibility='visible', scheduled_at=self.at, items=[
            dict(request_id=str(uuid4()), type=kind, resource_id=resource.id)
            for kind, resource in zip((1, 4, 5, 2), resources)])
        self.assertEqual(self.api(data)['quota']['remaining'], 6)
        self.assertEqual(self.api(data)['quota']['remaining'], 6)
        rows = self.api(user=self.peer)['items']
        self.assertEqual([row['payload']['kind'] for row in rows], ['image', 'video', 'audio', 'file'])
        self.assertTrue(all(row['payload']['uri'] and 'resource_id' not in row for row in rows))
        self.assertIn('thumbnail_uri', rows[0]['payload'])
        self.assertFalse(Message.objects.filter(chat=self.chat).exists())
        for resource in resources:
            self.assertEqual(resource.recalculate_reference_count(), 1)
        self.due()
        self.assertEqual(dispatch_batch(), 4)
        self.assertEqual(dispatch_batch(), 0)
        self.assertEqual(list(Message.objects.filter(chat=self.chat).order_by('id')
                              .values_list('media_resource_id', flat=True)), [r.pk for r in resources])
        for resource in resources:
            resource.refresh_from_db()
            self.assertEqual(resource.reference_count, 1)
            self.assertFalse(resource.reservations.exists())

    def test_sealed_media_edits_and_cancellation(self):
        resource = self.media('image')
        item = self.api(self.create(type=1, content='', resource_id=resource.id, visibility='reveal'))['items'][0]
        sealed = self.api(user=self.peer)['items'][0]
        self.assertTrue({'type', 'payload', 'resource_id'}.isdisjoint(sealed))
        item = self.api(self.change(item, 'edit', scheduled_at=self.at+2, visibility='visible'))['items'][0]
        self.assertEqual(self.api(user=self.peer)['items'][0]['payload']['uri'], item['payload']['uri'])
        self.api(self.change(item, 'cancel'))
        self.assertEqual(resource.recalculate_reference_count(), 0)
        self.assertFalse(resource.asset.resources.filter(MediaResource.available_reference_q()).exists())

    def test_resource_ownership_type_and_batch_rollback(self):
        image = self.media('image')
        valid = self.create(type=1, content='', resource_id=image.id)
        for invalid in [dict(valid, type=4), dict(valid, type=19), self.create(type=1, content='{}')]:
            self.api(invalid, status=400)
        self.api(dict(action='batch', items=[valid, self.create(type=3)], scheduled_at=self.at), status=400)
        image.owner = self.peer
        image.save()
        self.api(valid, status=400)
        self.assertFalse(ScheduledMessage.objects.exists())

    def test_media_rechecks_permissions_at_delivery(self):
        request = self.create(type=1, content='', resource_id=self.media('image').id)
        self.api(request)
        User.objects.filter(pk=self.me.pk).update(growth_score=0)
        self.api(dict(request, request_id=str(uuid4())), status=403)
        self.due()
        dispatch_batch()
        self.assertEqual(ScheduledMessage.objects.get().status, 'failed')
        self.assertFalse(Message.objects.filter(type=1).exists())

    def test_insufficient_credit_rolls_back_all_attachments(self):
        for _ in range(9):
            self.api(self.create())
        resource = self.media('video')
        data = dict(action='batch', scheduled_at=self.at, items=[
            dict(request_id=str(uuid4()), type=4, resource_id=resource.id) for _ in range(2)])
        self.api(data, status=409)
        self.assertEqual(self.api()['quota']['remaining'], 1)
        self.assertFalse(resource.reservations.exists())
        self.assertEqual(resource.recalculate_reference_count(), 0)

    def test_sticker_collection_can_change_before_delivery(self):
        asset = StickerAsset.objects.create(content_hash='a'*64, storage_key='sticker.png')
        sticker = UserSticker.objects.create(user=self.me, asset=asset)
        self.api(self.create(type=9, content=json.dumps({'sticker_id': sticker.id}), visibility='visible'))
        sticker.delete()
        self.assertFalse(delete_unreferenced_sticker_asset(asset))
        self.assertEqual(self.api(user=self.peer)['items'][0]['payload']['sticker_asset_id'], asset.id)
        self.due()
        dispatch_batch()
        self.assertEqual(json.loads(Message.objects.get(type=9).content)['asset_id'], asset.id)

    def test_quote_mention_and_location(self):
        original = Message.create(self.group, self.peer, 0, 'hello there')
        data = self.create(content=f'hi <@{self.peer.pk}>', reply_to_message_id=original.id,
                           excerpt=dict(offset=0, text='hello'))
        preview = self.api(data, chat=self.group)['items'][0]
        self.assertEqual(preview['reply_to']['content'], 'hello')
        self.assertEqual(preview['mentions'][0]['user_id'], self.peer.id)
        point = json.dumps(dict(latitude=30, longitude=120, address='park'))
        self.assertEqual(self.api(self.create(type=6, content=point))['items'][0]['payload']['address'], 'park')
        self.due()
        dispatch_batch()
        self.assertTrue(Message.objects.filter(type=6, chat=self.chat).exists())
        self.assertTrue(Message.objects.filter(reply_to=original, chat_mentions__user=self.peer).exists())

    def test_visibility_permissions_and_preference(self):
        self.api(self.create(), user=self.peer, status=403)
        before = UserStateEvent.objects.filter(user=self.peer).count()
        item = self.api(self.create())['items'][0]
        self.assertEqual(item['visibility'], 'private')
        self.assertEqual(UserStateEvent.objects.filter(user=self.peer).count(), before)
        self.assertEqual(self.api(user=self.peer)['items'], [])
        self.api(self.change(item, 'cancel'), user=self.peer, status=409)
        for chat in (self.chat, self.group):
            self.api(self.create(visibility='visible', content='shown'), chat=chat)
            self.api(self.create(visibility='reveal', scheduled_at=self.at + 1), chat=chat)
            response = self.api(user=self.peer, chat=chat)
            self.assertEqual([i['content'] for i in response['items']], ['shown', None])
            self.assertNotIn('secret', str(response))
        self.assertTrue(self.api(dict(action='hide', hidden=True), user=self.peer)['hidden'])
        self.assertFalse(self.api()['hidden'])
        self.assertFalse(self.api(user=self.peer, chat=self.group)['hidden'])
        self.assertTrue(self.api(user=self.peer)['hidden'])
        self.assertEqual(len(self.api(user=self.other, chat=self.group)['items']), 2)
        self.assertNotEqual(self.client.get(f'/chats/{self.chat.pk}/scheduled',
                                           HTTP_AUTHORIZATION=self.tokens[self.other.pk]).status_code, 200)

    def test_only_delivery_enters_timeline(self):
        first = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'unread by sender')
        counts = (Message.objects.count(), MessageEvent.objects.count(), NotificationEvent.objects.count())
        self.chat.refresh_from_db()
        last = self.chat.last_chat_at
        self.api(self.create(visibility='reveal'))
        self.assertEqual(dispatch_batch(), 0)
        self.chat.refresh_from_db()
        self.assertEqual(last, self.chat.last_chat_at)
        self.assertEqual(counts, (Message.objects.count(), MessageEvent.objects.count(), NotificationEvent.objects.count()))
        self.assertEqual(ChatReadState.unread_count(self.chat, self.peer), 0)
        live = Message.create(self.chat, self.me, MessageTypeChoice.TEXT, 'live')
        ChatReadState.mark_read(self.chat, self.peer, through=live.pk)
        self.due()
        with patch.object(NotificationEvent, 'emit_message_notifications', wraps=NotificationEvent.emit_message_notifications) as emit:
            call_command('deliver_scheduled_messages', once=True)
            self.assertEqual(dispatch_batch(), 0)
            emit.assert_called_once()
        sent = Message.objects.get(content='secret')
        self.assertGreater(sent.pk, live.pk)
        self.assertLess(first.pk, live.pk)
        self.assertTrue(live.created_at <= sent.created_at <= timezone.now())
        self.assertEqual(ChatReadState.unread_count(self.chat, self.peer), 1)
        self.assertEqual(ChatReadState.unread_count(self.chat, self.me), 1)
        self.assertEqual(self.api()['items'], [])

    def test_edit_now_and_stale_device(self):
        old = self.api(self.create(visibility='visible'))['items'][0]
        new = self.api(self.change(old, 'edit', content='edited', visibility='private', scheduled_at=self.at + 10))['items'][0]
        self.assertFalse(self.api(user=self.peer)['items'])
        self.api(self.change(old, 'cancel'), status=409)
        self.api(self.change(new, 'send'))
        self.api(self.change(new, 'send'), status=409)
        self.assertEqual(Message.objects.filter(content='edited').count(), 1)
        self.assertEqual(self.api()['quota']['remaining'], 9)

    def test_idempotency_and_shared_quota(self):
        body = self.create()
        item = self.api(body)['items'][0]
        self.assertEqual(self.api(body)['quota']['remaining'], 9)
        for _ in range(9):
            self.api(self.create(), chat=self.group)
        self.api(self.create(), status=409)
        self.assertEqual(self.api(self.change(item, 'cancel'))['quota']['remaining'], 1)
        self.api(body, status=409)
        self.assertFalse(self.api()['items'])
        self.assertEqual(self.api(self.create())['quota']['remaining'], 0)

    def test_beijing_year_and_leap_day(self):
        item = self.api(self.create())['items'][0]
        start = datetime(2027, 1, 1, tzinfo=BEIJING)
        before = start - timedelta(seconds=1)
        ScheduledMessage.objects.update(created_at=before, scheduled_at=start)
        self.assertEqual(quota(self.me, before)['remaining'], 9)
        self.assertEqual(quota(self.me, start)['remaining'], 10)
        self.api(self.change(item, 'cancel'))
        self.assertEqual(quota(self.me, before)['remaining'], 10)
        leap = datetime(2028, 2, 29, 12, tzinfo=BEIJING)
        self.assertEqual(quota(self.me, leap)['latest'], datetime(2029, 2, 28, 12, tzinfo=BEIJING).timestamp())

    def test_validation_and_revoked_membership(self):
        for updates in (dict(visibility='other'), dict(scheduled_at=1), dict(scheduled_at=self.at+367*86400),
                        dict(content=' '), dict(content='x'*513)):
            self.api(self.create(**updates), status=400)
        self.api(self.create(visibility='visible'), chat=self.group)
        ChatMember.objects.filter(chat=self.group, user=self.me).delete()
        self.assertFalse(self.api(user=self.peer, chat=self.group)['items'])
        self.due()
        dispatch_batch()
        self.assertEqual(ScheduledMessage.objects.get().status, 'failed')
        self.assertFalse(Message.objects.filter(chat=self.group, content='secret').exists())
        self.assertFalse(self.api(user=self.peer, chat=self.group)['items'])

    def test_retry_rolls_back_partial_delivery(self):
        self.api(self.create(), chat=self.group)
        self.due()
        with patch.object(NotificationEvent, 'emit_message_notifications', side_effect=RuntimeError), self.assertLogs('Chat.scheduled'):
            dispatch_batch()
        self.assertFalse(Message.objects.filter(content='secret').exists())
        self.assertEqual(ScheduledMessage.objects.get().attempts, 1)
        self.due()
        dispatch_batch()
        self.assertEqual(Message.objects.filter(content='secret').count(), 1)

    def test_sealed_link_only_resolves_at_delivery_and_never_leaks(self):
        with patch('Message.models.LinkPreview.queue_for_text', return_value=None) as preview:
            self.api(self.create(content='https://example.org/secret', visibility='reveal'))
            self.assertNotIn('example.org', str(self.api(user=self.peer)))
            preview.assert_not_called()
            self.due()
            dispatch_batch()
            preview.assert_called_once()

    def test_revoked_vip_fails_privately_and_can_be_cancelled(self):
        self.api(self.create(visibility='visible'))
        User.objects.filter(pk=self.me.pk).update(is_permanent_vip=False)
        self.due()
        dispatch_batch()
        self.assertFalse(self.api(user=self.peer)['items'])
        item = self.api()['items'][0]
        self.assertEqual(item['status'], 'failed')
        self.api(self.change(item, 'send'), status=403)
        self.assertEqual(self.api(self.change(item, 'cancel'))['quota']['remaining'], 10)
        self.assertFalse(Message.objects.filter(content='secret').exists())
