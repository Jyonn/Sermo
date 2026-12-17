import datetime
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from Friendship.models import Friendship
from Chat.models import Chat, SubmissionStatusChoice
from Space.models import Space, SpaceOperator
from Message.models import ForwardBundleItem, LinkPreview, LinkPreviewStatusChoice, MediaAsset, Message, MessageTypeChoice
from Square.models import SquareMute, Statement, StatementComment, StatementCommentLike, StatementLike, StatementMedia, StatementVisibilityChoice
from Sticker.models import StickerAsset
from Square.views import SquareStatusView
from User.models import NotificationEvent, NotificationEventTypeChoice, User
from utils import auth


class StatementApiTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(
            name='Square Test',
            slug='square-test',
            email='owner@example.com',
            group_square_enabled=True,
            admin_phone_verified_at=timezone.now(),
        )
        self.author = User.create(
            space=self.space,
            name='Author',
            email='author@example.com',
            verified=True,
        )
        self.friend = User.create(
            space=self.space,
            name='Friend',
            email='friend@example.com',
            verified=True,
        )
        self.stranger = User.create(space=self.space, name='Reader')
        Friendship.ensure_locked_friendship(self.author, self.friend)

    @staticmethod
    def authorization(user):
        token = auth.get_login_token(user)['auth']
        return dict(HTTP_AUTHORIZATION=f'Bearer {token}')

    def post_statement(self, user, payload):
        return self.client.post(
            '/square/statements',
            data=json.dumps(payload),
            content_type='application/json',
            **self.authorization(user),
        )

    def create_music_preview(self):
        url = 'https://y.music.163.com/m/song?id=287726'
        return LinkPreview.objects.create(
            url=url,
            url_hash=LinkPreview.hash_url(url),
            status=LinkPreviewStatusChoice.READY,
            provider_data={
                'provider': 'netease_music',
                'song_id': 287726,
                'title': '累赘',
                'artists': ['孙燕姿'],
                'audio_url': 'https://music.163.com/song/media/outer/url?id=287726.mp3',
                'canonical_url': 'https://music.163.com/#/song?id=287726',
            },
            fetched_at=timezone.now(),
        )

    @patch.object(LinkPreview, '_require_public_host')
    def test_statement_reuses_ready_external_media_preview(self, _dns):
        preview = self.create_music_preview()
        self.assertTrue(LinkPreview.objects.filter(provider_data__canonical_url=preview.provider_data['canonical_url']).exists())
        response = self.post_statement(self.author, {
            'text': '分享一首歌',
            'visibility': 'public',
            'media': [],
            'external_media_url': preview.url,
        })

        self.assertEqual(response.status_code, 200, response.content)
        statement = Statement.objects.get(id=response.json()['body']['statement_id'])
        self.assertEqual(statement.link_preview_id, preview.id)
        self.assertEqual(response.json()['body']['external_media']['provider_data']['song_id'], 287726)

    @patch('Message.models.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))])
    @patch('Square.models._enforce_frequency')
    def test_chat_link_cards_share_one_resolver_publish_and_detail_contract(self, _frequency, _dns):
        cases = [
            ('https://drop.jyonn.space/?share='+'a'*43, {}, 'drop_share'),
            ('https://monifa.jyonn.space/#/share/'+'b'*43, {}, 'monifa_otp'),
            ('https://pocklo.jyonn.space/share/00000000-0000-4000-8000-000000000001', {'provider':'pocklo_share','kind':'file','title':'Fixture','url':'https://pocklo.jyonn.space/share/00000000-0000-4000-8000-000000000001'}, 'pocklo_share'),
            ('https://pocklo.jyonn.space/share/00000000-0000-4000-8000-000000000002', {'provider':'pocklo_music','schema':'pocklo.song.v1','song_id':'00000000-0000-4000-8000-000000000001','title':'Fixture song','artists':['Fixture artist'],'album':'Fixture','version':1,'canonical_url':'https://pocklo.jyonn.space/share/00000000-0000-4000-8000-000000000002'}, 'pocklo_music'),
            ('https://example.com/article', {}, None),
        ]
        for url, data, provider in cases:
            with self.subTest(provider=provider or 'web'):
                preview = LinkPreview.objects.create(url=url, url_hash=LinkPreview.hash_url(url), status=LinkPreviewStatusChoice.READY, title='Shared fixture', provider_data=data, fetched_at=timezone.now())
                resolved = self.client.post('/messages/external-media-preview', data=json.dumps({'text':'分享 '+url}), content_type='application/json', **self.authorization(self.author))
                self.assertEqual(resolved.status_code, 200, resolved.content)
                self.assertTrue(resolved.json()['body']['supported'])
                self.assertEqual(resolved.json()['body']['preview_id'], preview.id)
                published = self.post_statement(self.author, {'text':'链接分享', 'visibility':'public', 'media':[], 'external_media_url':url})
                self.assertEqual(published.status_code, 200, published.content)
                identity = published.json()['body']['statement_id']
                reopened = self.client.get(f'/square/statements/{identity}', **self.authorization(self.friend))
                self.assertEqual(reopened.status_code, 200, reopened.content)
                card = reopened.json()['body']['external_media']
                self.assertEqual(card['preview_id'], preview.id)
                self.assertEqual(card['provider_data'].get('provider'), provider)
                self.assertEqual(card['url'], url)

    @patch('Message.models.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))])
    @patch('Square.models._enforce_frequency')
    def test_pending_and_failed_web_cards_remain_publishable(self, _frequency, _dns):
        for status, label in [(LinkPreviewStatusChoice.PENDING,'pending'),(LinkPreviewStatusChoice.FAILED,'failed')]:
            url = f'https://example.com/{label}'
            preview = LinkPreview.objects.create(url=url,url_hash=LinkPreview.hash_url(url),status=status,fetched_at=timezone.now())
            response = self.post_statement(self.author, {'text':'', 'visibility':'friends', 'media':[], 'external_media_url':url})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['body']['external_media']['status'],label)
            self.assertEqual(response.json()['body']['external_media']['preview_id'],preview.id)

    @patch('Message.models.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('127.0.0.1', 443))])
    def test_unifying_share_cards_does_not_accept_private_hosts(self, _dns):
        for value in ['https://private.example.com/secret','没有链接']:
            response = self.post_statement(self.author, {'text':'', 'visibility':'public', 'media':[], 'external_media_url':value})
            self.assertEqual(response.status_code,400,response.content)
            self.assertEqual(response.json()['identifier'],'SQUARE@EXTERNAL_MEDIA_INVALID')

    @patch.object(LinkPreview, '_require_public_host')
    def test_statement_reuses_short_link_preview_by_canonical_url(self, _dns):
        preview = self.create_music_preview()
        preview.url = 'https://163cn.tv/example'
        preview.url_hash = LinkPreview.hash_url(preview.url)
        preview.save(update_fields=['url', 'url_hash'])

        with patch.object(LinkPreview, '_require_public_host'):
            resolved = self.client.post(
                '/messages/external-media-preview',
                data=json.dumps({'text': preview.url}),
                content_type='application/json',
                **self.authorization(self.author),
            )
        self.assertEqual(resolved.status_code, 200, resolved.content)
        self.assertTrue(resolved.json()['body']['supported'], resolved.content)
        self.assertEqual(resolved.json()['body']['url'], preview.url)
        preview.url = preview.provider_data['canonical_url']
        preview.save(update_fields=['url'])

        response = self.post_statement(self.author, {
            'text': '分享一首歌',
            'visibility': 'public',
            'media': [],
            'external_media_url': preview.url,
        })

        self.assertEqual(response.status_code, 200, response.content)
        statement = Statement.objects.get(id=response.json()['body']['statement_id'])
        self.assertEqual(statement.link_preview_id, preview.id)
        self.assertEqual(LinkPreview.objects.count(), 1)

    @patch('Message.models.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))])
    def test_external_media_resolver_reuses_chat_link_preview_cache(self, _dns):
        preview = self.create_music_preview()
        response = self.client.post(
            '/messages/external-media-preview',
            data=json.dumps({'text': f'分享孙燕姿的单曲《累赘》 {preview.url} 其他文字'}),
            content_type='application/json',
            **self.authorization(self.author),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['body']['supported'])
        self.assertEqual(LinkPreview.objects.count(), 1)

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_async')
    def test_confirmed_social_refresh_returns_shared_job(self, schedule):
        self.author.is_permanent_vip = True
        self.author.save(update_fields=['is_permanent_vip'])
        url = 'https://xhslink.com/o/example'
        preview = LinkPreview.objects.create(url=url, url_hash=LinkPreview.hash_url(url),
                                             status=LinkPreviewStatusChoice.FAILED)
        def refresh(confirmed):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post('/messages/external-media-preview/refresh', data=json.dumps({
                    'preview_id': preview.pk, 'force': True, 'confirmed': confirmed,
                    'background': True, 'parse_revision': preview.parse_revision,
                }), content_type='application/json', **self.authorization(self.author))
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()['body']

        self.assertEqual(refresh(False)['parse_state'], 'unparsed')
        schedule.assert_not_called()
        first = refresh(True)
        self.assertEqual(first['parse_state'], 'parsing')
        self.assertEqual(refresh(True)['parse_revision'], first['parse_revision'])
        schedule.assert_called_once()

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch('Message.social_cover.cache_cover', return_value='')
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_expired_douyin_preview_refreshes_in_place_only_after_confirmation(self, fetch_preview_data, _cover):
        video_id = '7688192164567824886'
        preview = LinkPreview.objects.create(
            url=f'https://www.douyin.com/video/{video_id}',
            url_hash=LinkPreview.hash_url(f'https://v.douyin.com/example/'),
            status=LinkPreviewStatusChoice.READY,
            provider_data={
                'provider': 'douyin_video',
                'video_id': video_id,
                'title': '旧标题',
                'canonical_url': f'https://www.douyin.com/video/{video_id}',
                'video_url': 'https://v3-dy-o.zjcdn.com/expired.mp4',
                'width': 720,
                'height': 1280,
            },
            fetched_at=timezone.now() - timedelta(minutes=16),
        )
        fetch_preview_data.return_value = {
            'url': preview.url,
            'title': '新标题',
            'description': '作者',
            'image_url': 'https://p3.douyinpic.com/new-cover.jpg',
            'site_name': '抖音',
            'favicon_url': '',
            'provider_data': {
                **preview.provider_data,
                'title': '新标题',
                'video_url': 'https://v3-dy-o.zjcdn.com/fresh.mp4',
            },
        }

        response = self.client.post(
            '/messages/external-media-preview/refresh',
            data=json.dumps({'preview_id': preview.id, 'force': False}),
            content_type='application/json',
            **self.authorization(self.author),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()['body']['refreshed'])
        self.assertEqual(response.json()['body']['provider_data']['video_url'], 'https://v3-dy-o.zjcdn.com/expired.mp4')
        fetch_preview_data.assert_not_called()

        self.author.is_permanent_vip = True
        self.author.save(update_fields=['is_permanent_vip'])
        response = self.client.post(
            '/messages/external-media-preview/refresh',
            data=json.dumps({'preview_id': preview.id, 'force': True, 'confirmed': True}),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['body']['refreshed'], response.content)
        self.assertEqual(response.json()['body']['preview_id'], preview.id)
        self.assertEqual(
            response.json()['body']['provider_data']['video_url'],
            'https://v3-dy-o.zjcdn.com/fresh.mp4',
        )
        self.assertEqual(LinkPreview.objects.count(), 1)

    @patch.object(LinkPreview, 'fetch_preview_data', side_effect=ValueError('provider unavailable'))
    def test_failed_forced_refresh_keeps_last_ready_douyin_preview(self, _fetch_preview_data):
        video_id = '7688192164567824886'
        preview = LinkPreview.objects.create(
            url=f'https://www.douyin.com/video/{video_id}',
            url_hash=LinkPreview.hash_url(f'https://www.douyin.com/video/{video_id}'),
            status=LinkPreviewStatusChoice.READY,
            provider_data={
                'provider': 'douyin_video',
                'video_id': video_id,
                'title': '保留的视频',
                'canonical_url': f'https://www.douyin.com/video/{video_id}',
                'video_url': 'https://v3-dy-o.zjcdn.com/last-known.mp4',
                'width': 720,
                'height': 1280,
            },
            fetched_at=timezone.now(),
        )

        response = self.client.post(
            '/messages/external-media-preview/refresh',
            data=json.dumps({'preview_id': preview.id, 'force': True}),
            content_type='application/json',
            **self.authorization(self.author),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()['body']['refreshed'])
        self.assertEqual(response.json()['body']['status'], 'ready')
        self.assertEqual(
            response.json()['body']['provider_data']['video_url'],
            'https://v3-dy-o.zjcdn.com/last-known.mp4',
        )

    @patch.object(LinkPreview, '_require_public_host')
    def test_external_media_cannot_be_combined_with_uploaded_media(self, _dns):
        preview = self.create_music_preview()
        with patch.object(StatementMedia, 'normalize_payload', return_value=[{'kind': 0}]):
            response = self.post_statement(self.author, {
                'text': '',
                'visibility': 'public',
                'media': [{'kind': 'image', 'key': 'unused'}],
                'external_media_url': preview.url,
            })

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()['identifier'], 'SQUARE@EXTERNAL_MEDIA_EXCLUSIVE')

    def test_free_posting_switch_blocks_direct_statement_creation(self):
        self.space.square_free_post_enabled = False
        self.space.submission_enabled = True
        self.space.save(update_fields=['square_free_post_enabled', 'submission_enabled'])

        response = self.post_statement(
            self.author,
            {'text': '不应绕过空间设置', 'visibility': 'public', 'media': []},
        )

        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()['identifier'], 'SPACE@SQUARE_FREE_POST_DISABLED')

    def test_ready_submission_can_publish_when_free_posting_is_disabled(self):
        SpaceOperator.objects.create(space=self.space, user=self.friend)
        self.space.square_free_post_enabled = False
        self.space.submission_enabled = True
        self.space.save(update_fields=['square_free_post_enabled', 'submission_enabled'])
        chat, _ = Chat.create_submission(self.author, self.friend, '待发布投稿', 'square-mode-test')
        message = Message.create(chat, self.author, MessageTypeChoice.TEXT, '投稿正文')
        chat.submission_record.submit(self.author)
        chat.submission_record.review(self.friend, 'ready')

        response = self.client.post(
            '/square/statements/chat-record',
            data=json.dumps({'message_ids': [message.id], 'visibility': 'public'}),
            content_type='application/json',
            **self.authorization(self.friend),
        )

        self.assertEqual(response.status_code, 200, response.content)
        chat.submission_record.refresh_from_db()
        self.assertEqual(chat.submission_record.status, SubmissionStatusChoice.PUBLISHED)

    def test_official_account_can_mute_statement_author_and_mute_blocks_square_writes(self):
        official = self.space.ensure_official_user()
        statement = Statement.create_statement(self.author, '需要处理', 'public', [])

        muted = self.client.post(
            f'/square/statements/{statement.id}/mute-author',
            data=json.dumps({'duration': '3d', 'reason': '多次发布违规内容'}),
            content_type='application/json',
            **self.authorization(official),
        )

        self.assertEqual(muted.status_code, 200, muted.content)
        mute = SquareMute.active_queryset().get(space=self.space, user=self.author)
        self.assertEqual(mute.reason, '多次发布违规内容')
        self.assertIsNotNone(mute.muted_until)
        notice_chat = Chat.get_or_create_direct(official, self.author)
        notice = Message.objects.get(chat=notice_chat, type=MessageTypeChoice.OFFICIAL_NOTICE)
        self.assertEqual(notice.user_id, official.id)
        self.assertEqual(notice._parse_payload(notice.content)['event'], 'square_muted')
        self.assertIn('多次发布违规内容', notice.system_message_text(self.author))

        publish = self.post_statement(self.author, {'text': '无法发布', 'visibility': 'public', 'media': []})
        self.assertEqual(publish.status_code, 403, publish.content)
        self.assertEqual(publish.json()['identifier'], 'SQUARE@MUTED')

        comment = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({'text': '无法评论'}),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(comment.status_code, 403, comment.content)
        self.assertEqual(comment.json()['identifier'], 'SQUARE@MUTED')

    def test_regular_member_cannot_mute_and_admin_can_update_and_revoke_mute(self):
        official = self.space.ensure_official_user()
        statement = Statement.create_statement(self.author, '普通发言', 'public', [])
        denied = self.client.post(
            f'/square/statements/{statement.id}/mute-author',
            data=json.dumps({'duration': '1d', 'reason': '无权操作'}),
            content_type='application/json',
            **self.authorization(self.friend),
        )
        self.assertEqual(denied.status_code, 403, denied.content)
        self.assertEqual(denied.json()['identifier'], 'SQUARE@MUTE_FORBIDDEN')

        space_auth = dict(
            HTTP_AUTHORIZATION=f"Bearer {auth.get_space_login_token(self.space)['auth']}",
        )
        created = self.client.post(
            '/square/admin/mutes',
            data=json.dumps({
                'user_id': self.author.id,
                'duration': 'permanent',
                'reason': '管理员复核',
            }),
            content_type='application/json',
            **space_auth,
        )
        self.assertEqual(created.status_code, 200, created.content)
        self.assertTrue(created.json()['body']['permanent'])

        listing = self.client.get('/square/admin/mutes', **space_auth)
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.json()['body'][0]['user']['user_id'], self.author.id)

        revoked = self.client.delete(
            f'/square/admin/mutes?user_id={self.author.id}',
            **space_auth,
        )
        self.assertEqual(revoked.status_code, 200, revoked.content)
        self.assertIsNone(SquareMute.active_for(self.author))
        notices = Message.objects.filter(
            chat=Chat.get_or_create_direct(official, self.author),
            type=MessageTypeChoice.OFFICIAL_NOTICE,
        ).order_by('id')
        self.assertEqual([notice._parse_payload(notice.content)['event'] for notice in notices], [
            'square_muted',
            'square_unmuted',
        ])
        self.assertEqual(notices.last().user_id, official.id)

    def test_operator_can_mute_statement_author(self):
        self.friend.phone = '+8613800000002'
        self.friend.phone_verified_at = timezone.now()
        self.friend.save(update_fields=['phone', 'phone_verified_at'])
        SpaceOperator.objects.create(space=self.space, user=self.friend)
        statement = Statement.create_statement(self.author, '需要运营处理', 'public', [])
        response = self.client.post(
            f'/square/statements/{statement.id}/mute-author',
            data=json.dumps({'duration': '1d', 'reason': '运营处理'}),
            content_type='application/json',
            **self.authorization(self.friend),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['body']['created_by']['user_id'], self.friend.id)
        notice = Message.objects.get(
            chat=Chat.get_or_create_direct(self.space.ensure_official_user(), self.author),
            type=MessageTypeChoice.OFFICIAL_NOTICE,
        )
        self.assertEqual(notice.user_id, self.space.official_user_id)
        self.assertEqual(notice._parse_payload(notice.content)['actor_user_id'], self.friend.id)

    def test_operator_cannot_mute_operator_but_official_can(self):
        self.friend.phone = '+8613800000002'
        self.friend.phone_verified_at = timezone.now()
        self.friend.save(update_fields=['phone', 'phone_verified_at'])
        SpaceOperator.objects.create(space=self.space, user=self.friend)
        target = User.create(self.space, 'Target Operator', verified=True)
        SpaceOperator.objects.create(space=self.space, user=target)
        statement = Statement.create_statement(target, '运营发言', 'public', [])

        denied = self.client.post(
            f'/square/statements/{statement.id}/mute-author',
            data=json.dumps({'duration': '1d', 'reason': '越权处理'}),
            content_type='application/json',
            **self.authorization(self.friend),
        )
        self.assertEqual(denied.json()['identifier'], 'SQUARE@MUTE_TARGET_INVALID')

        official = self.space.ensure_official_user()
        allowed = self.client.post(
            f'/square/statements/{statement.id}/mute-author',
            data=json.dumps({'duration': '1d', 'reason': '官方处理'}),
            content_type='application/json',
            **self.authorization(official),
        )
        self.assertEqual(allowed.status_code, 200, allowed.content)

        comment = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({'text': '禁言后评论'}),
            content_type='application/json',
            **self.authorization(target),
        )
        self.assertEqual(comment.status_code, 403, comment.content)
        self.assertEqual(comment.json()['identifier'], 'SQUARE@MUTED')
        self.assertIn('1d', comment.json()['message'])

    def test_operator_can_publish_selected_chat_as_statement_but_cannot_pin(self):
        self.friend.phone = '+8613800000003'
        self.friend.phone_verified_at = timezone.now()
        self.friend.save(update_fields=['phone', 'phone_verified_at'])
        SpaceOperator.objects.create(space=self.space, user=self.friend)
        Friendship.ensure_locked_friendship(self.friend, self.author)
        chat = Chat.get_or_create_direct(self.friend, self.author)
        message = Message.create(chat, self.friend, 0, '运营转发')
        response = self.client.post('/square/statements/chat-record', data=json.dumps({'message_ids': [message.id], 'visibility': 'public'}), content_type='application/json', **self.authorization(self.friend))
        self.assertEqual(response.status_code, 200, response.content)
        denied = self.client.post('/square/statements/chat-record', data=json.dumps({'message_ids': [message.id], 'visibility': 'public', 'pin': 1}), content_type='application/json', **self.authorization(self.friend))
        self.assertEqual(denied.status_code, 403, denied.content)

    def test_official_account_can_publish_selected_chat_as_statement(self):
        official = self.space.ensure_official_user()
        Friendship.ensure_locked_friendship(official, self.author)
        chat = Chat.get_or_create_direct(official, self.author)
        first = Message.create(chat, official, 0, '第一条')
        second = Message.create(chat, self.author, 0, '第二条')

        response = self.client.post(
            '/square/statements/chat-record',
            data=json.dumps({'message_ids': [first.id, second.id], 'visibility': 'public'}),
            content_type='application/json',
            **self.authorization(official),
        )

        self.assertEqual(response.status_code, 200, response.content)
        statement = Statement.objects.get(id=response.json()['body']['statement_id'])
        self.assertIsNotNone(statement.forward_bundle_id)
        self.assertEqual(ForwardBundleItem.objects.filter(bundle=statement.forward_bundle).count(), 2)
        self.assertEqual(response.json()['body']['chat_record']['first_person_user_id'], official.id)

    def test_official_account_can_add_text_location_and_pin_to_chat_record_statement(self):
        official = self.space.ensure_official_user()
        Friendship.ensure_locked_friendship(official, self.author)
        chat = Chat.get_or_create_direct(official, self.author)
        message = Message.create(chat, official, 0, '可转发消息')

        response = self.client.post(
            '/square/statements/chat-record',
            data=json.dumps({
                'message_ids': [message.id],
                'text': '补充说明',
                'visibility': 'friends',
                'location': {
                    'latitude': 31.2304,
                    'longitude': 121.4737,
                    'address': '上海市',
                    'geocoding_provider': 'test',
                },
                'pin': 1,
            }),
            content_type='application/json',
            **self.authorization(official),
        )

        self.assertEqual(response.status_code, 200, response.content)
        statement = Statement.objects.get(id=response.json()['body']['statement_id'])
        official.refresh_from_db()
        self.assertEqual(statement.text, '补充说明')
        self.assertEqual(statement.address, '上海市')
        self.assertEqual(statement.visibility, 1)
        self.assertEqual(official.pinned_square_statement_id, statement.id)

    def test_regular_member_cannot_publish_chat_record_statement(self):
        Friendship.ensure_locked_friendship(self.author, self.friend)
        chat = Chat.get_or_create_direct(self.author, self.friend)
        message = Message.create(chat, self.author, 0, '不可发布')

        response = self.client.post(
            '/square/statements/chat-record',
            data=json.dumps({'message_ids': [message.id], 'visibility': 'public'}),
            content_type='application/json',
            **self.authorization(self.author),
        )

        self.assertEqual(response.status_code, 403, response.content)

    def test_official_account_can_redact_chat_record_statement(self):
        official = self.space.ensure_official_user()
        Friendship.ensure_locked_friendship(official, self.author)
        chat = Chat.get_or_create_direct(official, self.author)
        first = Message.create(chat, official, 0, '官方消息')
        second = Message.create(chat, self.author, 0, '成员消息')

        response = self.client.post(
            '/square/statements/chat-record',
            data=json.dumps({
                'message_ids': [first.id, second.id],
                'visibility': 'public',
                'redact_chat_record': 1,
            }),
            content_type='application/json',
            **self.authorization(official),
        )

        self.assertEqual(response.status_code, 200, response.content)
        statement = Statement.objects.get(id=response.json()['body']['statement_id'])
        self.assertTrue(statement.chat_record_redacted)
        record = response.json()['body']['chat_record']
        self.assertTrue(record['redacted_identity'])
        self.assertEqual(record['first_person_user_id'], official.id)
        self.assertEqual(record['items'][0]['author']['user_id'], official.id)
        self.assertEqual(record['items'][0]['author']['name'], official.name)
        self.assertTrue(record['items'][0]['author']['official'])
        self.assertEqual(record['items'][1]['author']['name'], '01')
        self.assertLess(record['items'][1]['author']['user_id'], 0)
        self.assertTrue(record['items'][1]['author']['anonymous'])
        self.assertEqual(record['items'][1]['author']['avatar_uri'], '')
        self.assertEqual(record['items'][1]['author']['chat_bubble_style'], 'default')
        self.assertNotIn('Author', record['items'][1]['author'].values())

    def test_redacted_chat_record_without_official_message_has_no_first_person(self):
        official = self.space.ensure_official_user()
        Friendship.ensure_locked_friendship(official, self.author)
        chat = Chat.get_or_create_direct(official, self.author)
        message = Message.create(chat, self.author, 0, '成员消息')

        response = self.client.post(
            '/square/statements/chat-record',
            data=json.dumps({
                'message_ids': [message.id],
                'visibility': 'public',
                'redact_chat_record': 1,
            }),
            content_type='application/json',
            **self.authorization(official),
        )

        self.assertEqual(response.status_code, 200, response.content)
        record = response.json()['body']['chat_record']
        self.assertIsNone(record['first_person_user_id'])
        self.assertEqual(record['items'][0]['author']['name'], '01')
        self.assertTrue(record['items'][0]['author']['anonymous'])

    def test_pinned_statement_returns_empty_success_when_none_exists(self):
        response = self.client.get('/square/statements/pinned', **self.authorization(self.stranger))

        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()['body'])

    def test_pinned_statement_returns_empty_success_when_reference_is_stale(self):
        self.author.pinned_square_statement_id = 999999
        self.author.save(update_fields=['pinned_square_statement_id'])
        self.space.official_user = self.author
        self.space.save(update_fields=['official_user'])

        response = self.client.get('/square/statements/pinned', **self.authorization(self.stranger))

        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()['body'])

    def test_unverified_user_can_read_but_cannot_publish(self):
        Statement.create_statement(self.author, '公开发言', 'public', [])

        feed = self.client.get('/square/statements?limit=20', **self.authorization(self.stranger))
        self.assertEqual(feed.status_code, 200, feed.content)
        self.assertEqual(feed.json()['body'][0]['text'], '公开发言')

        denied = self.post_statement(self.stranger, {'text': '不能发布', 'visibility': 'public', 'media': []})
        self.assertEqual(denied.status_code, 403, denied.content)
        self.assertEqual(denied.json()['identifier'], 'ACCESSPOLICY@CAPABILITY_DENIED')

    def test_friends_only_statement_is_filtered_by_relationship(self):
        Statement.create_statement(self.author, '朋友可见', 'friends', [])

        friend_feed = self.client.get('/square/statements?limit=20', **self.authorization(self.friend))
        stranger_feed = self.client.get('/square/statements?limit=20', **self.authorization(self.stranger))

        self.assertEqual(len(friend_feed.json()['body']), 1)
        self.assertEqual(stranger_feed.json()['body'], [])

    def test_calendar_and_date_feed_share_visibility_scope_in_shanghai_time(self):
        late_day_one = Statement.objects.create(
            space=self.space, user=self.author, text='一月一日晚', visibility=StatementVisibilityChoice.PUBLIC,
        )
        early_day_two = Statement.objects.create(
            space=self.space, user=self.author, text='一月二日早', visibility=StatementVisibilityChoice.PUBLIC,
        )
        friends_day_two = Statement.objects.create(
            space=self.space, user=self.author, text='一月二日好友', visibility=StatementVisibilityChoice.FRIENDS,
        )
        anonymous_day_two = Statement.objects.create(
            space=self.space, user=self.author, text='一月二日匿名',
            visibility=StatementVisibilityChoice.PUBLIC, is_anonymous=True,
        )
        next_month = Statement.objects.create(
            space=self.space, user=self.author, text='二月一日早', visibility=StatementVisibilityChoice.PUBLIC,
        )
        Statement.objects.filter(id=late_day_one.id).update(
            created_at=datetime.datetime(2026, 1, 1, 15, 30, tzinfo=datetime.timezone.utc),
        )
        Statement.objects.filter(id__in=[early_day_two.id, friends_day_two.id, anonymous_day_two.id]).update(
            created_at=datetime.datetime(2026, 1, 1, 16, 30, tzinfo=datetime.timezone.utc),
        )
        Statement.objects.filter(id=next_month.id).update(
            created_at=datetime.datetime(2026, 1, 31, 16, 30, tzinfo=datetime.timezone.utc),
        )

        calendar = self.client.get(
            '/square/statements/calendar?scope=friends&year=2026&month=1',
            **self.authorization(self.friend),
        )
        feed = self.client.get(
            '/square/statements?scope=friends&date=2026-01-02&limit=20',
            **self.authorization(self.friend),
        )

        self.assertEqual(calendar.status_code, 200, calendar.content)
        self.assertEqual(calendar.json()['body']['days'], [
            {'date': '2026-01-01', 'statement_count': 1},
            {'date': '2026-01-02', 'statement_count': 2},
            {'date': '2026-02-01', 'statement_count': 1},
        ])
        self.assertEqual(calendar.json()['body']['range'], {
            'earliest_date': '2026-01-01',
            'latest_date': '2026-02-01',
        })
        self.assertEqual(feed.status_code, 200, feed.content)
        self.assertCountEqual(
            [item['statement_id'] for item in feed.json()['body']],
            [early_day_two.id, friends_day_two.id],
        )

        combined = self.client.get(
            '/square/statements?scope=friends&date=2026-01&keyword=好友&limit=20',
            **self.authorization(self.friend),
        )
        self.assertEqual(combined.status_code, 200, combined.content)
        self.assertEqual(
            [item['statement_id'] for item in combined.json()['body']],
            [friends_day_two.id],
        )

    def test_date_range_feed_uses_inclusive_shanghai_days_and_shared_visibility(self):
        rows = []
        for day, hour in [(1, 15), (1, 16), (3, 15), (3, 16)]:
            row = Statement.objects.create(space=self.space, user=self.author, text='range photo', visibility=StatementVisibilityChoice.PUBLIC)
            Statement.objects.filter(pk=row.pk).update(created_at=datetime.datetime(2026, 1, day, hour, 59, tzinfo=datetime.timezone.utc))
            rows.append(row)
        hidden = Statement.objects.create(space=self.space, user=self.stranger, text='range hidden', visibility=StatementVisibilityChoice.FRIENDS)
        Statement.objects.filter(pk=hidden.pk).update(created_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc))
        for suffix, expected in [
            ('date_from=2026-01-02&date_to=2026-01-03', [rows[2].id, rows[1].id]),
            ('date_from=2026-01-04', [rows[3].id]),
            ('date_to=2026-01-01', [rows[0].id]),
            (f'date_from=2026-01-02&date_to=2026-01-03&before={rows[2].id}', [rows[1].id]),
        ]:
            response = self.client.get(f'/square/statements?scope=friends&keyword=range&limit=20&{suffix}', **self.authorization(self.friend))
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual([item['statement_id'] for item in response.json()['body']], expected)

    def test_date_range_feed_rejects_invalid_and_reversed_ranges(self):
        for suffix in ['date_from=2026-02-31', 'date_to=invalid', 'date_from=2026-01-03&date_to=2026-01-02']:
            response = self.client.get(f'/square/statements?scope=all&limit=20&{suffix}', **self.authorization(self.friend))
            self.assertEqual(response.status_code, 400, response.content)
            self.assertEqual(response.json()['identifier'], 'SQUARE@DATE_INVALID')

    def test_date_feed_rejects_invalid_date(self):
        response = self.client.get(
            '/square/statements?scope=all&date=2026-02-31&limit=20',
            **self.authorization(self.friend),
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()['identifier'], 'SQUARE@DATE_INVALID')

    def test_anonymous_statement_is_sanitized_and_only_appears_in_explore_and_mine(self):
        response = self.post_statement(self.author, {
            'text': '不透露身份',
            'visibility': 'public',
            'media': [],
            'anonymous': 1,
        })

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()['body']
        self.assertTrue(body['is_anonymous'])
        self.assertTrue(body['is_mine'])
        self.assertEqual(body['user']['user_id'], 0)
        self.assertEqual(body['user']['name'], '')

        explore = self.client.get('/square/statements?scope=all&limit=20', **self.authorization(self.friend))
        friends = self.client.get('/square/statements?scope=friends&limit=20', **self.authorization(self.friend))
        mine = self.client.get('/square/statements?scope=mine&limit=20', **self.authorization(self.author))
        profile = self.client.get(
            f'/square/statements?scope=all&user_id={self.author.id}&limit=20',
            **self.authorization(self.friend),
        )

        self.assertEqual(explore.json()['body'][0]['user']['user_id'], 0)
        self.assertEqual(friends.json()['body'], [])
        self.assertEqual(mine.json()['body'][0]['statement_id'], body['statement_id'])
        self.assertEqual(profile.json()['body'], [])

    def test_anonymous_statement_author_receives_square_comment_notification(self):
        statement = Statement.create_statement(self.author, '匿名主题', 'public', [], is_anonymous=True)

        response = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({'text': '访客评论'}),
            content_type='application/json',
            **self.authorization(self.friend),
        )

        self.assertEqual(response.status_code, 200, response.content)
        event = NotificationEvent.objects.get(
            user=self.author,
            event_type=NotificationEventTypeChoice.SQUARE_STATEMENT_COMMENT,
        )
        self.assertEqual(event.payload['statement_id'], statement.id)
        status = self.client.get('/square/status', **self.authorization(self.author))
        self.assertEqual(status.status_code, 200, status.content)
        self.assertEqual(status.json()['body']['notification_unread'], 1)

    def test_anonymous_statement_requires_explore_and_public_visibility(self):
        self.space.square_explore_enabled = False
        self.space.save(update_fields=['square_explore_enabled'])
        disabled = self.post_statement(self.author, {
            'text': '不能匿名', 'visibility': 'public', 'media': [], 'anonymous': 1,
        })
        self.assertEqual(disabled.status_code, 403, disabled.content)
        self.assertEqual(disabled.json()['identifier'], 'SQUARE@ANONYMOUS_REQUIRES_EXPLORE')

        self.space.square_explore_enabled = True
        self.space.save(update_fields=['square_explore_enabled'])
        friends_only = self.post_statement(self.author, {
            'text': '不能匿名', 'visibility': 'friends', 'media': [], 'anonymous': 1,
        })
        self.assertEqual(friends_only.status_code, 400, friends_only.content)
        self.assertEqual(friends_only.json()['identifier'], 'SQUARE@ANONYMOUS_VISIBILITY_INVALID')

    def test_anonymous_statement_has_independent_forty_percent_weekly_limit(self):
        first = Statement.create_statement(self.author, '第一条匿名', 'public', [], is_anonymous=True)
        Statement.objects.filter(id=first.id).update(created_at=timezone.now() - timedelta(days=2))
        second = Statement.create_statement(self.author, '第二条匿名', 'public', [], is_anonymous=True)
        Statement.objects.filter(id=second.id).update(created_at=timezone.now() - timedelta(days=4))

        denied = self.post_statement(self.author, {
            'text': '第三条匿名', 'visibility': 'public', 'media': [], 'anonymous': 1,
        })
        self.assertEqual(denied.status_code, 403, denied.content)
        self.assertEqual(denied.json()['identifier'], 'SQUARE@ANONYMOUS_WEEKLY_LIMIT_REACHED')

        quota = self.client.get('/square/quota', **self.authorization(self.author)).json()['body']
        self.assertEqual(quota['statements']['weekly_limit'], 5)
        self.assertEqual(quota['statements']['anonymous_weekly_limit'], 2)
        self.assertEqual(quota['statements']['anonymous_weekly_used'], 2)

    def test_anonymous_comments_and_personas_are_disabled(self):
        statement = Statement.create_statement(self.author, '匿名主题', 'public', [], is_anonymous=True)
        root = StatementComment.create_comment(self.friend, statement.id, '访客评论')
        for user, payload in (
            (self.author, {'anonymous': 1}),
            (self.friend, {'anonymous': 1, 'parent_id': root.id}),
            (self.author, {'anonymous_token': 'legacy-persona'}),
        ):
            with self.subTest(payload=payload):
                response = self.client.post(
                    f'/square/statements/{statement.id}/comments',
                    data=json.dumps({'text': '匿名回复', **payload}),
                    content_type='application/json',
                    **self.authorization(user),
                )
                self.assertEqual(response.status_code, 403, response.content)
                self.assertEqual(response.json()['identifier'], 'SQUARE@ANONYMOUS_COMMENT_DISABLED')

        persona = self.client.post(
            '/users/me/anonymous-identity',
            data=json.dumps({'statement_id': statement.id}),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(persona.status_code, 403, persona.content)
        self.assertEqual(StatementComment.objects.filter(statement=statement).count(), 1)

        public_reply = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({'text': '署名回复', 'parent_id': root.id}),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(public_reply.status_code, 200, public_reply.content)
        body = public_reply.json()['body']
        self.assertEqual(body['user']['user_id'], self.author.id)
        self.assertFalse(body['is_author'])

    def test_historical_anonymous_comments_keep_their_personas(self):
        from User.anonymous_persona import public_persona

        statement = Statement.create_statement(self.author, '公开主题', 'public', [])
        root = StatementComment.objects.create(
            statement=statement, user=self.friend, text='历史匿名评论',
            is_anonymous=True, anonymous_persona=public_persona(0),
        )
        reply = StatementComment.objects.create(
            statement=statement, user=self.author, parent=root, reply_to_user=self.friend,
            text='历史匿名回复', is_anonymous=True, anonymous_persona=public_persona(1),
        )
        payload = reply.jsonl(viewer=self.friend)
        self.assertTrue(payload['is_anonymous'])
        self.assertFalse(payload['is_author'])
        self.assertEqual(payload['user']['user_id'], 0)
        self.assertEqual(payload['user']['anonymous_persona'], reply.anonymous_persona)
        self.assertEqual(payload['reply_to_user']['anonymous_persona'], root.anonymous_persona)

    def test_comment_mentions_only_record_friends_and_notify_them(self):
        statement = Statement.create_statement(self.author, '艾特好友', 'public', [])
        response = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({
                'text': f'<@{self.friend.id}> 来看看 <@{self.stranger.id}>',
                'mention_user_ids': [self.friend.id, self.stranger.id],
            }),
            content_type='application/json',
            **self.authorization(self.author),
        )

        self.assertEqual(response.status_code, 200, response.content)
        comment = StatementComment.objects.get(id=response.json()['body']['comment_id'])
        self.assertEqual(list(comment.comment_mentions.values_list('user_id', flat=True)), [self.friend.id])
        self.assertEqual(response.json()['body']['mentions'][0]['user_id'], self.friend.id)
        mention_event = NotificationEvent.objects.get(
            user=self.friend,
            event_type=NotificationEventTypeChoice.SQUARE_COMMENT_MENTION,
        )
        self.assertEqual(mention_event.payload['comment_id'], comment.id)
        self.assertFalse(NotificationEvent.objects.filter(
            user=self.stranger,
            event_type=NotificationEventTypeChoice.SQUARE_COMMENT_MENTION,
        ).exists())

    def test_comment_can_contain_a_sticker_instead_of_text(self):
        statement = Statement.create_statement(self.author, '表情包回复', 'public', [])
        sticker = StickerAsset.objects.create(
            content_hash='square-comment-sticker',
            storage_key='sermo/messages/sticker/square-comment.webp',
            mime_type='image/webp',
            file_size=128,
            pixel_width=160,
            pixel_height=120,
        )
        response = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({'text': '', 'sticker_asset_id': sticker.id}),
            content_type='application/json',
            **self.authorization(self.friend),
        )

        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()['body']
        self.assertEqual(payload['kind'], 'sticker')
        self.assertEqual(payload['text'], '')
        self.assertEqual(payload['sticker']['sticker_asset_id'], sticker.id)
        self.assertEqual(StatementComment.objects.get(id=payload['comment_id']).sticker_asset_id, sticker.id)

    def test_admin_feed_includes_friends_only_statement(self):
        Statement.create_statement(self.author, '朋友可见', 'friends', [])
        response = self.client.get(
            '/square/admin/statements?limit=20',
            HTTP_AUTHORIZATION=f"Bearer {auth.get_space_login_token(self.space)['auth']}",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['body'][0]['text'], '朋友可见')

    def test_feed_cursor_uses_timestamp_when_historical_post_has_newer_id(self):
        current = Statement.objects.create(space=self.space, user=self.author, text='当前发言')
        historical = Statement.objects.create(space=self.space, user=self.author, text='迁移历史发言')
        Statement.objects.filter(id=historical.id).update(created_at=timezone.now() - timedelta(days=3650))

        first_page = Statement.feed(self.friend, limit=1)
        second_page = Statement.feed(self.friend, before=current.id, limit=1)

        self.assertEqual(first_page[0]['text'], '当前发言')
        self.assertEqual(second_page[0]['text'], '迁移历史发言')

    def test_square_status_tracks_new_feed_items_without_counting_own_posts(self):
        baseline = self.client.get('/square/status', **self.authorization(self.friend))
        self.assertFalse(baseline.json()['body']['explore_unread'])
        self.assertFalse(baseline.json()['body']['friends_unread'])

        Statement.create_statement(self.author, '新朋友发言', 'public', [])
        updated = self.client.get('/square/status', **self.authorization(self.friend)).json()['body']
        self.assertTrue(updated['explore_unread'])
        self.assertTrue(updated['friends_unread'])

        marked = self.client.post(
            '/square/status',
            data=json.dumps({'scope': 'friends'}),
            content_type='application/json',
            **self.authorization(self.friend),
        ).json()['body']
        self.assertTrue(marked['explore_unread'])
        self.assertFalse(marked['friends_unread'])

        Statement.create_statement(self.friend, '自己的发言', 'public', [])
        own = self.client.get('/square/status', **self.authorization(self.friend)).json()['body']
        self.assertFalse(own['friends_unread'])

    def test_activity_attention_stops_after_all_rewards_are_claimed(self):
        completed = {
            'claimable_points': 1,
            'personal_reward_claimable': False,
            'space_reward_claimable': None,
            'milestones': [{'unlocked': True}, {'unlocked': True}],
        }
        pending_space_progress = {
            **completed,
            'milestones': [{'unlocked': True}, {'unlocked': False}],
        }
        pending_personal_reward = {
            **completed,
            'claimable_points': 0,
            'personal_reward_claimable': True,
        }

        self.assertFalse(SquareStatusView._activity_needs_attention(completed))
        self.assertTrue(SquareStatusView._activity_needs_attention(pending_space_progress))
        self.assertTrue(SquareStatusView._activity_needs_attention(pending_personal_reward))
        self.assertTrue(SquareStatusView._activity_needs_attention({**completed, 'record_shop': {'choices': 1}}))
        self.assertFalse(SquareStatusView._activity_needs_attention({**completed, 'record_shop': {'choices': 0}}))

    def test_square_notification_feed_can_start_with_unread_and_page_history(self):
        old = NotificationEvent.objects.create(
            space=self.space,
            user=self.friend,
            actor=self.author,
            event_type=NotificationEventTypeChoice.SQUARE_STATEMENT_LIKE,
            payload={'statement_id': 1},
            is_read=True,
        )
        unread = NotificationEvent.objects.create(
            space=self.space,
            user=self.friend,
            actor=self.author,
            event_type=NotificationEventTypeChoice.SQUARE_STATEMENT_COMMENT,
            payload={'statement_id': 2},
        )

        first = self.client.get(
            '/users/me/notification-events?category=square&unread_only=1&limit=30',
            **self.authorization(self.friend),
        ).json()['body']
        self.assertEqual([row['notification_event_id'] for row in first['events']], [unread.id])

        history = self.client.get(
            f'/users/me/notification-events?category=square&before={unread.id}&limit=30',
            **self.authorization(self.friend),
        ).json()['body']
        self.assertEqual([row['notification_event_id'] for row in history['events']], [old.id])

    def test_statement_supports_nine_ordered_photos_without_user_location(self):
        media = [
            {
                'kind': 'image',
                'key': f'frienden/messages/image/{index:032x}.jpg',
                'mime_type': 'image/jpeg',
                'location': {'latitude': 24.48, 'longitude': 118.08, 'address': '厦门'},
            }
            for index in range(9)
        ]
        response = self.post_statement(self.author, {'text': '九张图', 'visibility': 'public', 'media': media})

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()['body']
        self.assertEqual(len(body['media']), 9)
        self.assertIsNone(body['media'][0]['location'])

    @patch('Message.image_metadata.reverse_geocode', return_value=('福建省厦门市思明区', 'opencage'))
    def test_statement_stores_location_independently_from_media(self, reverse_geocode):
        response = self.post_statement(self.author, {
            'text': '带位置的发言',
            'visibility': 'public',
            'media': [],
            'location': {'latitude': 24.4798, 'longitude': 118.0894},
        })

        self.assertEqual(response.status_code, 200, response.content)
        location = response.json()['body']['location']
        self.assertEqual(location['address'], '福建省厦门市思明区')
        self.assertEqual(location['geocoding_provider'], 'opencage')
        self.assertAlmostEqual(location['latitude'], 24.4798)
        reverse_geocode.assert_called_once_with(24.4798, 118.0894)

    def test_statement_rejects_invalid_location(self):
        response = self.post_statement(self.author, {
            'text': '错误位置',
            'visibility': 'public',
            'media': [],
            'location': {'latitude': 91, 'longitude': 118},
        })

        self.assertEqual(response.status_code, 400, response.content)

    @patch('Message.image_metadata.search_places_by_keyword')
    def test_place_search_without_gps_needs_a_keyword(self, search):
        search.return_value = [{'name': '杭州东站', 'distance': None}]
        def query(keyword):
            return self.client.post('/square/location/nearby', data=json.dumps({'keyword': keyword}),
                                    content_type='application/json', **self.authorization(self.author))
        self.assertEqual(query('  ').status_code, 400)
        search.assert_not_called()
        result = query(' 杭州东站 ')
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()['body'], {'sort': 'relevance', 'radius': None, 'places': search.return_value})
        search.assert_called_once_with('杭州东站')

    @patch('Message.image_metadata.search_nearby_places')
    def test_nearby_location_search_returns_distance_sorted_places(self, search):
        search.return_value = [{
            'id': 'B001', 'name': '西湖文化广场', 'address': '杭州市拱墅区',
            'latitude': 30.28, 'longitude': 120.165, 'distance': 286,
            'type': '公园广场', 'business_area': '武林商圈',
        }]
        response = self.client.post(
            '/square/location/nearby',
            data=json.dumps({
                'location': {'latitude': 30.27, 'longitude': 120.16},
                'keyword': '西湖', 'radius': 3000,
            }),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()['body']
        self.assertEqual(body['sort'], 'distance')
        self.assertEqual(body['places'][0]['distance'], 286)
        search.assert_called_once_with(30.27, 120.16, keyword='西湖', radius=3000)

    def test_statements_can_share_media_asset(self):
        asset = MediaAsset.objects.create(
            source_key='sermo/messages/image/reused.jpg',
            source_uri='https://resource.example.com/sermo/messages/image/reused.jpg',
            kind=MediaAsset.KIND_IMAGE,
            status=MediaAsset.STATUS_READY,
        )
        first = Statement.objects.create(space=self.space, user=self.author, text='第一条')
        second = Statement.objects.create(space=self.space, user=self.author, text='第二条')
        StatementMedia.objects.create(
            statement=first, media_asset=asset, position=0,
        )
        StatementMedia.objects.create(
            statement=second, media_asset=asset, position=0,
        )

        self.assertEqual(asset.statement_media_items.count(), 2)

    def test_statement_rejects_more_than_nine_photos_and_long_audio(self):
        photos = [
            {'kind': 'image', 'key': f'sermo/messages/image/photo-{index}.jpg'}
            for index in range(10)
        ]
        too_many = self.post_statement(self.author, {'text': '', 'visibility': 'public', 'media': photos})
        self.assertEqual(too_many.status_code, 400, too_many.content)

        long_audio = self.post_statement(self.author, {
            'text': '',
            'visibility': 'public',
            'media': [{
                'kind': 'audio',
                'key': 'sermo/messages/audio/voice.m4a',
                'duration_seconds': 61,
            }],
        })
        self.assertEqual(long_audio.status_code, 400, long_audio.content)

    def test_verified_user_can_comment_on_visible_statement(self):
        statement = Statement.create_statement(self.author, '公开发言', 'public', [])
        created = self.client.post(
            f'/square/statements/{statement.id}/comments',
            data=json.dumps({'text': '第一条评论'}),
            content_type='application/json',
            **self.authorization(self.friend),
        )
        self.assertEqual(created.status_code, 200, created.content)
        self.assertEqual(created.json()['body']['text'], '第一条评论')

        comments = self.client.get(
            f'/square/statements/{statement.id}/comments?limit=30',
            **self.authorization(self.stranger),
        )
        self.assertEqual(comments.status_code, 200, comments.content)
        self.assertEqual(comments.json()['body'][0]['user']['user_id'], self.friend.id)

        feed = self.client.get('/square/statements?limit=20', **self.authorization(self.author))
        self.assertEqual(feed.json()['body'][0]['comment_count'], 1)

    def test_unverified_user_cannot_comment_or_read_hidden_statement_comments(self):
        public_statement = Statement.create_statement(self.author, '公开发言', 'public', [])
        denied = self.client.post(
            f'/square/statements/{public_statement.id}/comments',
            data=json.dumps({'text': '不能评论'}),
            content_type='application/json',
            **self.authorization(self.stranger),
        )
        self.assertEqual(denied.status_code, 403, denied.content)

        hidden_statement = Statement.objects.create(space=self.space, user=self.author, text='朋友可见', visibility=1)
        hidden = self.client.get(
            f'/square/statements/{hidden_statement.id}/comments?limit=30',
            **self.authorization(self.stranger),
        )
        self.assertEqual(hidden.status_code, 404, hidden.content)

    def test_statement_like_and_official_delete(self):
        statement = Statement.create_statement(self.author, '可互动', 'public', [])
        liked = self.client.post(f'/square/statements/{statement.id}/like', **self.authorization(self.friend))
        self.assertEqual(liked.status_code, 200, liked.content)
        self.assertEqual(liked.json()['body']['like_count'], 1)

        official = self.space.official_user or self.space.ensure_official_user()
        deleted = self.client.delete(f'/square/statements/{statement.id}', **self.authorization(official))
        self.assertEqual(deleted.status_code, 200, deleted.content)
        statement.refresh_from_db()
        self.assertTrue(statement.is_deleted)

    def test_comment_like_and_frequency_limit(self):
        statement = Statement.create_statement(self.author, '评论区', 'public', [])
        comment = StatementComment.create_comment(self.friend, statement.id, '值得点赞')
        liked = self.client.post(f'/square/comments/{comment.id}/like', **self.authorization(self.author))
        self.assertEqual(liked.status_code, 200, liked.content)
        self.assertEqual(liked.json()['body']['like_count'], 1)

        limited = self.post_statement(self.author, {'text': '当天第二条', 'visibility': 'public', 'media': []})
        self.assertEqual(limited.status_code, 403, limited.content)
        self.assertEqual(limited.json()['identifier'], 'SQUARE@DAILY_LIMIT_REACHED')

    def test_comment_delete_permissions_and_thread_cleanup(self):
        statement = Statement.create_statement(self.author, '评论治理', 'public', [])
        root = StatementComment.create_comment(self.friend, statement.id, '一级评论')
        StatementComment.create_comment(self.author, statement.id, '二级回复', parent_id=root.id)

        forbidden = self.client.delete(f'/square/comments/{root.id}', **self.authorization(self.stranger))
        self.assertEqual(forbidden.status_code, 403, forbidden.content)

        deleted = self.client.delete(f'/square/comments/{root.id}', **self.authorization(self.author))
        self.assertEqual(deleted.status_code, 200, deleted.content)
        self.assertEqual(deleted.json()['body']['deleted_count'], 2)
        self.assertTrue(deleted.json()['body']['root_deleted'])
        self.assertEqual(StatementComment.objects.filter(statement=statement, is_deleted=False).count(), 0)

    def test_comment_edit_is_author_only_versioned_and_preserves_the_thread(self):
        statement = Statement.create_statement(self.author, 'Discussion', 'public', [])
        comment = StatementComment.create_comment(self.friend, statement.id, f'<@{self.author.id}> original')
        reply = StatementComment.create_comment(self.author, statement.id, 'Reply', parent_id=comment.id)
        StatementCommentLike.objects.create(comment=comment, user=self.author)
        route = f'/square/comments/{comment.id}'

        def edit(user, revision, text):
            return self.client.patch(route, json.dumps(dict(revision=revision, text=text)),
                                     content_type='application/json', **self.authorization(user))

        self.assertEqual(edit(self.author, 0, 'Author moderates only').status_code, 403)
        response = edit(self.friend, 0, 'Revised comment')
        self.assertEqual(response.status_code, 200, response.content)
        item = response.json()['body']
        self.assertEqual(item['text'], 'Revised comment')
        self.assertEqual(item['created_at'], comment.created_at.timestamp())
        self.assertEqual(item['like_count'], 1)
        self.assertEqual(item['reply_count'], 1)
        self.assertEqual(item['edit_revision'], 1)
        self.assertIsNotNone(item['edited_at'])
        self.assertTrue(item['can_edit'])
        self.assertEqual(item['mentions'], [])
        self.assertEqual(edit(self.friend, 0, 'Stale version').status_code, 409)
        self.assertEqual(edit(self.friend, 1, ' ').status_code, 400)
        feed = self.client.get(f'/square/statements/{statement.id}/comments', **self.authorization(self.author)).json()['body']
        self.assertFalse(feed[0]['can_edit'])
        self.assertEqual(feed[0]['replies'][0]['comment_id'], reply.id)

    def test_deleting_reply_also_removes_nested_descendants(self):
        statement = Statement.create_statement(self.author, '回复治理', 'public', [])
        root = StatementComment.create_comment(self.friend, statement.id, '一级评论')
        reply = StatementComment.create_comment(self.author, statement.id, '二级回复', parent_id=root.id)
        nested = StatementComment.create_comment(self.friend, statement.id, '三级回复', parent_id=reply.id)

        deleted = self.client.delete(f'/square/comments/{reply.id}', **self.authorization(self.author))

        self.assertEqual(deleted.status_code, 200, deleted.content)
        self.assertEqual(deleted.json()['body']['deleted_count'], 2)
        self.assertFalse(deleted.json()['body']['root_deleted'])
        self.assertEqual(deleted.json()['body']['deleted_ids'], [reply.id, nested.id])
        self.assertEqual(
            list(StatementComment.objects.filter(statement=statement, is_deleted=False).values_list('id', flat=True)),
            [root.id],
        )
        nested.refresh_from_db()
        self.assertTrue(nested.is_deleted)

    def test_quota_reports_current_rolling_usage(self):
        Statement.create_statement(self.author, '今日发言', 'public', [])
        statement = Statement.objects.get(user=self.author)
        StatementComment.create_comment(self.author, statement.id, '今日评论')
        StatementLike.objects.create(statement=statement, user=self.author)

        response = self.client.get('/square/quota', **self.authorization(self.author))
        self.assertEqual(response.status_code, 200, response.content)
        quota = response.json()['body']
        self.assertEqual(quota['statements']['daily_used'], 1)
        self.assertEqual(quota['statements']['daily_limit'], 1)
        self.assertEqual(quota['comments']['daily_used'], 1)
        self.assertEqual(quota['comments']['daily_limit'], 5)
        self.assertEqual(quota['likes']['daily_used'], 1)
        self.assertFalse(quota['media']['audio'])

    def test_operator_has_unlimited_statement_and_comment_frequency(self):
        self.friend.phone = '+8613800000010'
        self.friend.phone_verified_at = timezone.now()
        self.friend.save(update_fields=['phone', 'phone_verified_at'])
        SpaceOperator.objects.create(space=self.space, user=self.friend)

        first = Statement.create_statement(self.friend, '运营发言一', 'public', [])
        Statement.create_statement(self.friend, '运营发言二', 'public', [])
        for index in range(6):
            StatementComment.create_comment(self.friend, first.id, f'运营评论 {index}')

        response = self.client.get('/square/quota', **self.authorization(self.friend))
        self.assertEqual(response.status_code, 200, response.content)
        quota = response.json()['body']
        self.assertTrue(quota['unlimited'])
        self.assertIsNone(quota['statements']['daily_limit'])
        self.assertIsNone(quota['statements']['weekly_limit'])
        self.assertIsNone(quota['statements']['anonymous_weekly_limit'])
        self.assertIsNone(quota['comments']['daily_limit'])
        self.assertIsNone(quota['comments']['weekly_limit'])

    def test_video_statement_unlocks_at_level_10(self):
        with patch.object(User, 'effective_growth_level', return_value=9):
            level_nine = self.client.get('/square/quota', **self.authorization(self.author))

        self.assertEqual(level_nine.status_code, 200, level_nine.content)
        self.assertFalse(level_nine.json()['body']['media']['video'])
        self.assertEqual(level_nine.json()['body']['media']['video_level'], 10)

        with patch.object(User, 'effective_growth_level', return_value=10):
            level_ten = self.client.get('/square/quota', **self.authorization(self.author))

        self.assertEqual(level_ten.status_code, 200, level_ten.content)
        self.assertTrue(level_ten.json()['body']['media']['video'])

    def test_permanent_vip_uses_level_18_frequency_limits(self):
        self.author.is_permanent_vip = True
        self.author.save(update_fields=['is_permanent_vip'])

        response = self.client.get('/square/quota', **self.authorization(self.author))

        self.assertEqual(response.status_code, 200, response.content)
        quota = response.json()['body']
        self.assertTrue(quota['vip'])
        self.assertEqual(quota['statements']['daily_limit'], 5)
        self.assertEqual(quota['statements']['weekly_limit'], 35)
        self.assertEqual(quota['comments']['daily_limit'], 25)
        self.assertEqual(quota['comments']['weekly_limit'], 175)

    def test_friends_feed_and_threaded_comments(self):
        public = Statement.create_statement(self.author, '好友动态', 'public', [])
        Statement.create_statement(self.friend, '朋友动态', 'public', [])
        reply = StatementComment.create_comment(self.friend, public.id, '一级评论')
        StatementComment.create_comment(self.author, public.id, '二级回复', parent_id=reply.id)

        feed = self.client.get('/square/statements?scope=friends&limit=20', **self.authorization(self.author))
        self.assertEqual([item['text'] for item in feed.json()['body']], ['朋友动态', '好友动态'])
        self.assertEqual(feed.json()['body'][0]['user']['growth_level'], self.friend.growth_level)

        mine = self.client.get('/square/statements?scope=mine&limit=20', **self.authorization(self.author))
        self.assertEqual([item['text'] for item in mine.json()['body']], ['好友动态'])

        comments = self.client.get(f'/square/statements/{public.id}/comments?offset=0&limit=30', **self.authorization(self.author))
        body = comments.json()['body'][0]
        self.assertEqual(body['reply_count'], 1)
        self.assertEqual(body['replies'][0]['text'], '二级回复')

    def test_reply_to_nested_comment_is_flattened_into_second_level(self):
        statement = Statement.create_statement(self.author, '两级评论', 'public', [])
        root = StatementComment.create_comment(self.friend, statement.id, '一级评论')
        reply = StatementComment.create_comment(self.author, statement.id, '回复一级', parent_id=root.id)
        nested_reply = StatementComment.create_comment(self.friend, statement.id, '回复二级', parent_id=reply.id)

        comments = StatementComment.feed(self.author, statement.id)

        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]['reply_count'], 2)
        self.assertEqual([item['comment_id'] for item in comments[0]['replies']], [reply.id, nested_reply.id])
        self.assertEqual(comments[0]['replies'][1]['parent_id'], reply.id)
        self.assertEqual(comments[0]['replies'][1]['root_id'], root.id)
        self.assertEqual(comments[0]['replies'][1]['reply_to_user']['user_id'], self.author.id)
        self.assertNotIn('replies', comments[0]['replies'][1])

    def test_square_exploration_growth_is_awarded_once(self):
        response = self.post_statement(self.author, {
            'text': '好友圈图片发言',
            'visibility': 'friends',
            'media': [{'kind': 'image', 'key': 'frienden/messages/image/0123456789abcdef0123456789abcdef.jpg'}],
        })
        self.assertEqual(response.status_code, 200, response.content)
        statement_id = response.json()['body']['statement_id']
        root = StatementComment.create_comment(self.friend, statement_id, '评论')
        StatementComment.create_comment(self.author, statement_id, '回复', parent_id=root.id)

        self.client.post(f'/square/statements/{statement_id}/like', **self.authorization(self.friend))
        self.client.post(f'/square/statements/{statement_id}/like', **self.authorization(self.friend))
        self.client.post(f'/square/comments/{root.id}/like', **self.authorization(self.author))

        self.assertTrue(self.author.growth_events.filter(event_key='explore:square_statement').exists())
        self.assertTrue(self.author.growth_events.filter(event_key='explore:square_friends').exists())
        self.assertTrue(self.author.growth_events.filter(event_key='explore:square_image').exists())
        self.assertTrue(self.author.growth_events.filter(event_key='explore:square_reply').exists())
        self.assertTrue(self.friend.growth_events.filter(event_key='explore:square_comment').exists())
        self.assertEqual(self.friend.growth_events.filter(event_key='explore:square_like').count(), 1)
        self.assertTrue(self.author.growth_events.filter(event_key='explore:square_comment_like').exists())

    def test_comments_can_switch_between_hot_and_latest_order(self):
        statement = Statement.create_statement(self.author, '评论排序', 'public', [])
        older = StatementComment.create_comment(self.friend, statement.id, '较早热门')
        newer = StatementComment.create_comment(self.author, statement.id, '较新评论')
        StatementCommentLike.objects.create(comment=older, user=self.author)

        hot = StatementComment.feed(self.author, statement.id, sort='hot')
        latest = StatementComment.feed(self.author, statement.id, sort='latest')

        self.assertEqual([item['comment_id'] for item in hot], [older.id, newer.id])
        self.assertEqual([item['comment_id'] for item in latest], [newer.id, older.id])

    def test_statement_rejects_mixed_media_types(self):
        response = self.post_statement(self.author, {
            'text': '混合媒体',
            'visibility': 'public',
            'media': [
                {'kind': 'image', 'key': 'sermo/messages/image/photo.jpg'},
                {'kind': 'audio', 'key': 'sermo/messages/audio/voice.m4a', 'duration_seconds': 3},
            ],
        })
        self.assertEqual(response.status_code, 400, response.content)
