import datetime
import uuid
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberRoleChoice, ChatMemberStatusChoice, ChatTypeChoice
from Friendship.models import Friendship
from Message.models import MediaAsset, MediaResource, Message, MessageTypeChoice, MessageUserState, OriginalVideoView
from Message.video_quality import quota_for
from Space.models import Space
from Square.models import Statement, StatementMedia, StatementVisibilityChoice
from User.models import User
from utils import auth


class VideoQualityTests(TestCase):
    def setUp(self):
        space = Space.objects.create(name='Video', slug='video', email='admin@example.test',
                                     admin_phone_verified_at=timezone.now())
        self.sender = User.create(space, 'Sender', verified=True)
        self.peer = User.create(space, 'Peer', verified=True)
        self.outsider = User.create(space, 'Other', verified=True)
        Friendship.ensure_locked_friendship(self.sender, self.peer)
        self.chat = Chat.get_or_create_direct(self.sender, self.peer)
        self.asset = MediaAsset.objects.create(
            source_key='processed.mp4', source_uri='https://media.example/processed.mp4',
            original_key='raw.mov', original_uri='https://media.example/raw.mov',
            kind=MediaAsset.KIND_VIDEO, transcode_status=MediaAsset.TRANSCODE_READY,
            transcoded_at=timezone.now(), pixel_width=720, pixel_height=1280,
            file_size=2_000_000, original_file_size=9_000_000)
        resource = MediaResource.objects.create(owner=self.sender, kind=self.asset.kind, asset=self.asset)
        self.message = Message.objects.create(chat=self.chat, user=self.sender, type=MessageTypeChoice.VIDEO,
                                               media_resource=resource)
        self.url = f'/messages/video-quality?message_id={self.message.pk}'
        self.sign = self.enterContext(patch('Message.video_quality.sign_private_download_url',
                                           return_value='https://media.example/signed'))

    def request(self, user=None, session=None):
        headers = {'HTTP_AUTHORIZATION': f"Bearer {auth.get_login_token(user or self.peer)['auth']}"}
        if session is None:
            return self.client.get(self.url, **headers)
        return self.client.post(self.url, {'session_id': str(session)}, content_type='application/json', **headers)

    def grant(self, session=None, user=None):
        response = self.request(user, session or uuid.uuid4())
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        return response.json()['body']

    def square_video(self):
        Space.objects.filter(pk=self.sender.space_id).update(group_square_enabled=True)
        post = Statement.objects.create(space=self.sender.space, user=self.sender,
                                        visibility=StatementVisibilityChoice.FRIENDS)
        media = StatementMedia.objects.create(statement=post, media_asset=self.asset)
        self.url = f'/square/videos/{media.pk}/quality'
        return post

    def test_square_and_chat_share_view_quota(self):
        self.grant()
        self.square_video()
        response = self.request()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        info = response.json()['body']
        self.assertEqual(info['quota']['remaining'], 6)
        self.assertEqual(info['standard_p'], 720)
        self.assertNotIn('original_url', info)
        session = uuid.uuid4()
        self.assertIn('original_url', self.grant(session))
        self.assertEqual(self.grant(session)['quota']['remaining'], 5)
        for _ in range(5):
            self.grant()
        self.assertNotIn('original_url', self.grant())

    def test_square_requires_visible_post_even_after_listing(self):
        post = self.square_video()
        self.assertEqual(self.request().status_code, 200)
        self.assertNotEqual(self.request(self.outsider).status_code, 200)
        self.assertNotEqual(self.request(self.outsider, uuid.uuid4()).status_code, 200)
        Statement.objects.filter(pk=post.pk).update(is_deleted=True)
        self.assertNotEqual(self.request(session=uuid.uuid4()).status_code, 200)
        self.sign.assert_not_called()
        self.assertFalse(OriginalVideoView.objects.exists())

    def test_sizes_and_quota_do_not_issue_access(self):
        response = self.request()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        data = response.json()['body']
        self.assertEqual((data['standard_p'], data['standard_size'], data['original_size']), (720, 2_000_000, 9_000_000))
        self.assertEqual(data['quota']['remaining'], 7)
        self.assertNotIn('original_url', data)
        self.sign.assert_not_called()
        self.assertFalse(OriginalVideoView.objects.exists())

    def test_seven_sessions_shared_by_devices_with_idempotent_last_view(self):
        for remaining in range(6, -1, -1):
            session = uuid.uuid4()
            data = self.grant(session)
            self.assertEqual(data['original_url'], self.sign.return_value)
            self.assertEqual(data['quota']['remaining'], remaining)
        self.assertNotIn('original_url', self.grant())
        self.assertEqual(self.grant(session)['original_url'], self.sign.return_value)
        self.assertEqual(OriginalVideoView.objects.count(), 7)
        self.assertEqual(self.grant(user=self.sender)['quota']['remaining'], 6)
        self.assertEqual(self.request().json()['body']['quota'], quota_for(self.peer))

    def test_vip_has_no_limit_or_counter(self):
        User.objects.filter(pk=self.peer.pk).update(is_permanent_vip=True)
        for _ in range(9):
            data = self.grant()
            self.assertIsNone(data['quota']['remaining'])
            self.assertIn('original_url', data)
        self.assertFalse(OriginalVideoView.objects.exists())

    def test_shanghai_monday_reset(self):
        sunday = datetime.datetime(2026, 12, 13, 15, 59, tzinfo=datetime.timezone.utc)
        monday = sunday + datetime.timedelta(minutes=1)
        OriginalVideoView.objects.create(user=self.peer, session_id=uuid.uuid4(), week=datetime.date(2026, 12, 7))
        self.assertEqual(quota_for(self.peer, sunday)['remaining'], 6)
        self.assertEqual(quota_for(self.peer, sunday)['reset_at'], monday.timestamp())
        self.assertEqual(quota_for(self.peer, monday)['remaining'], 7)

    def test_expired_or_removed_original_cannot_consume_views(self):
        for change in [dict(original_deleted_at=timezone.now()), dict(original_deleted_at=None, original_uri=''),
                       dict(original_uri=self.asset.original_uri, transcoded_at=timezone.now()-datetime.timedelta(days=7))]:
            MediaAsset.objects.filter(pk=self.asset.pk).update(**change)
            data = self.grant()
            self.assertFalse(data['original_available'])
            self.assertNotIn('original_url', data)
            self.assertEqual(data['standard'], 'ready')
        self.sign.assert_not_called()
        self.assertFalse(OriginalVideoView.objects.exists())

    def test_private_hidden_recalled_and_invalid_session(self):
        self.assertNotEqual(self.request(self.outsider).status_code, 200)
        self.assertNotEqual(self.request(self.outsider, uuid.uuid4()).status_code, 200)
        self.assertNotEqual(self.request(session='invalid').status_code, 200)
        MessageUserState.objects.create(user=self.peer, message=self.message)
        self.assertNotEqual(self.request(session=uuid.uuid4()).status_code, 200)
        Message.objects.filter(pk=self.message.pk).update(is_deleted=True)
        self.assertNotEqual(self.request(self.sender, uuid.uuid4()).status_code, 200)
        self.assertFalse(OriginalVideoView.objects.exists())
        self.sign.assert_not_called()

    def test_unprocessed_chat_blob_never_redirects_to_raw_file(self):
        MediaAsset.objects.filter(pk=self.asset.pk).update(transcode_status=MediaAsset.TRANSCODE_PENDING,
            source_uri=self.asset.original_uri, file_size=9_000_000, transcoded_at=None, original_file_size=None)
        resource = self.message.media_resource
        resource.reference_count = 1
        resource.save(update_fields=['reference_count'])
        response = self.client.get('/messages/blob/' + self.asset.blob_slug)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('Location', response)
        data = self.grant()
        self.assertEqual(data['standard'], 'processing')
        self.assertIsNone(data['standard_size'])
        self.assertEqual(data['original_size'], 9_000_000)
        self.assertEqual(self.sign.call_args.args[0], self.asset.original_uri)

    def test_retry_cannot_extend_or_transfer_a_grant(self):
        session = uuid.uuid4()
        self.grant(session)
        OriginalVideoView.objects.update(created_at=timezone.now()-datetime.timedelta(hours=3))
        self.assertNotIn('original_url', self.grant(session))
        OriginalVideoView.objects.update(asset=None)
        self.assertNotEqual(self.request(session=session).status_code, 200)
        self.assertEqual(OriginalVideoView.objects.count(), 1)

    def test_signing_failure_rolls_back_view(self):
        self.sign.side_effect = RuntimeError('unavailable')
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            self.request(session=uuid.uuid4())
        self.assertFalse(OriginalVideoView.objects.exists())

    def test_quota_is_per_viewer_across_chats(self):
        self.grant()
        group = Chat.objects.create(space=self.peer.space, chat_type=ChatTypeChoice.GROUP,
                                    title='Video group', created_by=self.peer)
        ChatMember.objects.create(chat=group, user=self.peer, role=ChatMemberRoleChoice.OWNER,
                                  joined_at=timezone.now(), status=ChatMemberStatusChoice.ACTIVE)
        group_video = Message.objects.create(chat=group, user=self.peer, type=MessageTypeChoice.VIDEO,
                                             media_resource=self.message.media_resource)
        self.url = f'/messages/video-quality?message_id={group_video.pk}'
        self.assertEqual(self.grant()['quota']['remaining'], 5)
