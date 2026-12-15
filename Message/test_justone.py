import datetime
from unittest.mock import patch
from django.test import TestCase, SimpleTestCase
from django.utils import timezone
from Message.models import LinkPreview, LinkPreviewStatusChoice, SocialParseUsage
from Message.providers.justone import JustOneProvider
from Message.social_quota import consume, eligibility, week_start
from User.models import User


class AdapterTests(SimpleTestCase):
    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch('Message.providers.justone.time.sleep')
    @patch('Message.providers.justone.requests.get')
    def test_video_retry_is_bounded_and_only_on_explicit_collection_failure(self, get, sleep):
        get.return_value.json.side_effect = [{'code': 301}, {'code': 0, 'data': ['ok']}, {'code': 302}]
        self.assertEqual(JustOneProvider.request('xiaohongshu/get-note-detail/v6'), ['ok'])
        with self.assertRaises(ValueError):
            JustOneProvider.request('xiaohongshu/get-note-detail/v6')
        self.assertEqual(get.call_count, 3)
        sleep.assert_called_once()

    @patch.object(JustOneProvider, 'request')
    def test_video_variant_without_stream_map(self, request):
        ident = '6b201316000000000e00037f'
        request.return_value = [{'note_list': [{'id': ident, 'type': 'video', 'video': {
            'url_info_list': [{'width': 720, 'height': 1280, 'url': 'https://v.xhscdn.com/v.mp4'}]}}]}]
        media = JustOneProvider.parse(f'https://www.xiaohongshu.com/explore/{ident}')['provider_data']
        request.assert_called_once()
        self.assertEqual(media['video_url'], 'https://v.xhscdn.com/v.mp4')

    @patch.object(JustOneProvider, 'request')
    @patch('Message.providers.justone.requests.get')
    def test_rednote_short_link_uses_video_stream_and_only_the_matching_note(self, get, request):
        ident = '6b201316000000000e00037f'
        redirect = get.return_value.__enter__.return_value
        redirect.headers = {'Location': f'https://www.xiaohongshu.com/discovery/item/{ident}?type=video'}
        redirect.is_redirect = True
        stream = {'master_url': 'https://invalid.example/video', 'backup_urls': ['https://v.xhscdn.com/clip'],
                  'width': 720, 'height': 1280, 'duration': 6100}
        request.return_value = [{'id': 'unrelated'}, {'id': ident, 'type': 'video',
            'video_info_v2': {'media': {'stream': {'h264': [stream]}},
                              'image': {'thumbnail': 'https://i.rednotecdn.com/frame'}}}]
        media = JustOneProvider.parse('https://xhslink.com/o/AFZF3J6bGCz')['provider_data']
        request.assert_called_once_with('xiaohongshu/get-note-detail/v6', noteId=ident)
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        self.assertEqual(media['video_url'], 'https://v.xhscdn.com/clip')
        self.assertEqual(media['cover_url'], 'https://i.rednotecdn.com/frame')
        self.assertEqual((media['width'], media['height'], media['duration_ms']), (720, 1280, 6100))

    @patch.object(JustOneProvider, 'request')
    def test_rednote_video_metadata_survives_stream_failure(self, request):
        ident = '6b201316000000000e00037f'
        request.side_effect = [ValueError('social_provider_failed'), [{'note_list': [
            {'id': ident, 'title': 'Note', 'type': 'video', 'images_list': [{'url': 'https://i.xhscdn.com/image'}]}]}]]
        media = JustOneProvider.parse(f'https://www.xiaohongshu.com/explore/{ident}?type=video')['provider_data']
        self.assertEqual(media['title'], 'Note')
        self.assertEqual(media['provider'], 'xiaohongshu_video')
        self.assertFalse(media['video_url'])
        self.assertNotIn('images', media)

    @patch.object(JustOneProvider, 'request')
    def test_douyin_gallery_prioritizes_valid_images_over_audio(self, request):
        ident = '7708301695272389930'
        request.return_value = {'aweme_detail': {'aweme_id': ident, 'images': [
            {'url_list': ['https://invalid.example/image', 'https://p.douyinpic.com/one']},
            {'url_list': ['https://p.byteimg.com/two']}], 'video': {'play_addr': {'url_list': ['https://v.zjcdn.com/audio']}}}}
        data = JustOneProvider.parse(f'https://www.douyin.com/note/{ident}')['provider_data']
        self.assertEqual(data['provider'], 'douyin_gallery')
        self.assertEqual(data['images'], ['https://p.douyinpic.com/one', 'https://p.byteimg.com/two'])
        self.assertNotIn('video_url', data)

    @patch.object(JustOneProvider, 'request')
    def test_douyin_exact_video(self, request):
        request.return_value = {'aweme_detail': {'aweme_id': '7708301695272389930', 'desc': 'Video', 'video': {'play_addr': {'url_list': ['https://v5.zjcdn.com/a.mp4']}}}}
        data = JustOneProvider.parse('https://www.douyin.com/video/7708301695272389930')
        self.assertEqual(data['provider_data']['video_url'], 'https://v5.zjcdn.com/a.mp4')
        self.assertEqual(data['provider_data']['adapter'], 'justone')

    @patch.object(JustOneProvider, 'request')
    def test_xhs_rednote_images(self, request):
        ident = '691d3d47000000001b027c80'
        request.return_value = [{'note_list': [{'id': ident, 'type': 'normal', 'title': '九寨沟', 'images_list': [{'url': 'https://sns.rednotecdn.com/image.heif'}]}]}]
        data = JustOneProvider.parse('https://www.xiaohongshu.com/explore/' + ident)
        self.assertEqual(data['provider_data']['images'], ['https://sns.rednotecdn.com/image.heif'])

    @patch.object(JustOneProvider, 'request')
    def test_video_without_stream_is_not_gallery(self, request):
        ident = '69874282000000001a0340e8'
        request.return_value = [{'note_list': [{'id': ident, 'type': 'video', 'images_list': [{'url': 'https://sns.rednotecdn.com/cover.jpg'}]}]}]
        result = JustOneProvider.parse('https://www.xiaohongshu.com/explore/' + ident)
        self.assertEqual(result['provider_data']['provider'], 'xiaohongshu_video')
        self.assertEqual(result['provider_data']['video_url'], '')

    def test_media_allowlist(self):
        self.assertEqual(JustOneProvider.media('https://rednotecdn.com.attacker.test/a'), '')


class QuotaTests(TestCase):
    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_async')
    def test_background_job_states_deduplicate_and_ignore_stale_confirmation(self, schedule):
        p = self.preview
        self.assertEqual(p.jsonl()['parse_state'], 'unparsed')
        old = p.parse_revision
        with self.captureOnCommitCallbacks(execute=True):
            p.schedule_social_refresh(self.vip, old)
            p.schedule_social_refresh(self.sender, p.parse_revision)
        self.assertEqual(p.jsonl()['parse_state'], 'parsing')
        schedule.assert_called_once()
        self.assertFalse(SocialParseUsage.objects.exists())
        result = dict(url=p.url, title='A', description='', site_name='抖音', image_url='', favicon_url='',
                      provider_data={'provider': 'douyin_video', 'video_url': 'https://v.zjcdn.com/a.mp4'})
        with patch.object(LinkPreview, 'fetch_preview_data', return_value=result):
            p, done = LinkPreview.refresh_now(p.pk, confirmed=True, **schedule.call_args.kwargs)
        self.assertTrue(done)
        self.assertEqual(p.jsonl()['parse_state'], 'ready')
        with self.captureOnCommitCallbacks(execute=True):
            p.schedule_social_refresh(self.vip, old)
        schedule.assert_called_once()
        self.assertEqual(SocialParseUsage.objects.get(user=self.vip).count, 1)
        p.provider_data = {'provider': 'douyin_gallery', 'images': [
            'https://p.douyinpic.com/image?t=1', 'https://p.douyinpic.com/2?x-expires=1700000000']}
        p.save()
        self.assertEqual(p.jsonl()['media_expires_at'], 1700000000)
        self.assertEqual(p.jsonl()['parse_state'], 'expired')
        with self.captureOnCommitCallbacks(execute=True):
            p.schedule_social_refresh(self.vip, p.parse_revision)
        self.assertEqual(p.jsonl()['parse_state'], 'refreshing')
        self.assertEqual(p.jsonl()['title'], 'A')
        with patch.object(LinkPreview, 'fetch_preview_data', side_effect=ValueError('failed')):
            p, done = LinkPreview.refresh_now(p.pk, confirmed=True, **schedule.call_args.kwargs)
        self.assertFalse(done)
        self.assertEqual(p.jsonl()['parse_state'], 'expired')
        self.assertEqual(p.jsonl()['title'], 'A')
        self.assertEqual(len(p.jsonl()['provider_data']['images']), 2)

    def test_unrelated_query_values_are_not_media_deadlines(self):
        from Message.social_preview import signed_expiry
        self.assertIsNone(signed_expiry('https://v.zjcdn.com/a?t=1&x-expires=opaque'))
        self.assertEqual(signed_expiry('https://v.zjcdn.com/a?expires=1900000000000'), 1900000000)

    def test_expired_claim_does_not_permanently_show_progress(self):
        self.preview.claim_social_parse()
        self.preview.updated_at = timezone.now() - datetime.timedelta(minutes=10)
        self.assertEqual(self.preview.jsonl()['parse_state'], 'unparsed')
        self.assertFalse(self.preview.jsonl()['parsing'])

    def setUp(self):
        from Space.models import Space
        space = Space.objects.create(name='Social', slug='social', email='social@example.test')
        self.vip = User.objects.create(space=space, name='requester', lower_name='requester', is_permanent_vip=True)
        self.sender = User.objects.create(space=space, name='sender', lower_name='sender', is_permanent_vip=True)
        self.other = User.objects.create(space=space, name='nonvip', lower_name='nonvip')
        self.preview = LinkPreview.objects.create(url='https://www.douyin.com/video/7708301695272389930', url_hash='a' * 64, status=LinkPreviewStatusChoice.PENDING)

    def test_seven_total_across_platforms_and_nonvip(self):
        self.assertEqual(consume(self.other.id), 'vip_required')
        for _ in range(7):
            self.assertEqual(consume(self.vip.id), '')
        self.assertEqual(consume(self.vip.id), 'weekly_limit')
        self.assertFalse(SocialParseUsage.objects.filter(user=self.sender).exists())

    def test_new_week(self):
        SocialParseUsage.objects.create(user=self.vip, week=week_start() - datetime.timedelta(days=7), count=7)
        self.assertEqual(consume(self.vip.id), '')

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_refresh_charged_to_requester_and_cache_free(self, fetch):
        fetch.return_value = dict(url=self.preview.url, title='title', description='', image_url='', site_name='抖音', favicon_url='', provider_data={'provider': 'douyin_video', 'adapter': 'justone'})
        preview, refreshed = LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, force=True, confirmed=True)
        self.assertTrue(refreshed)
        LinkPreview.refresh_now(preview.id, requester_id=self.other.id)
        self.assertEqual(SocialParseUsage.objects.get(user=self.vip).count, 1)
        self.assertFalse(SocialParseUsage.objects.filter(user=self.sender).exists())
        self.assertEqual(fetch.call_count, 1)

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data', side_effect=ValueError('social_provider_failed'))
    def test_failed_attempt_not_retried_by_reads(self, fetch):
        preview, _ = LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, force=True, confirmed=True)
        LinkPreview.refresh_now(preview.id, requester_id=self.vip.id)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(SocialParseUsage.objects.get(user=self.vip).count, 1)

    def test_metadata_not_invalidated_by_provider_age(self):
        self.preview.status = LinkPreviewStatusChoice.READY
        self.preview.fetched_at = timezone.now()
        self.assertFalse(LinkPreview._is_expired(self.preview))

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_media_expiry_does_not_drop_metadata(self, fetch):
        fetch.return_value = dict(url=self.preview.url, title='expired', description='', image_url='', site_name='抖音', favicon_url='', provider_data={'adapter': 'justone', 'video_url': 'https://v.zjcdn.com/a?expires=1'})
        preview, refreshed = LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, force=True, confirmed=True)
        self.assertTrue(refreshed)
        self.assertEqual(preview.status, LinkPreviewStatusChoice.READY)
        LinkPreview.refresh_now(preview.id, requester_id=self.vip.id)
        self.assertEqual(fetch.call_count, 1)
        self.preview.provider_data = {'adapter': 'justone', 'video_url': 'https://v.zjcdn.com/a?expires=1'}
        self.assertFalse(LinkPreview._is_expired(self.preview))

    def test_serialization_cannot_charge_sender(self):
        with patch.object(LinkPreview, 'fetch_async') as fetch:
            LinkPreview.queue_for_text(self.preview.url)
            fetch.assert_not_called()
        self.assertFalse(SocialParseUsage.objects.exists())

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_force_requires_confirmation_and_reads_never_parse(self, fetch):
        for kwargs in ({}, {'force': True}, {'force': False, 'confirmed': True}):
            LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, **kwargs)
        fetch.assert_not_called()
        self.assertFalse(SocialParseUsage.objects.exists())

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_async')
    def test_only_initial_send_schedules_sender(self, fetch):
        with patch.object(LinkPreview, '_require_public_host'):
            LinkPreview.queue_for_text(self.preview.url, requester=self.vip)
            LinkPreview.queue_for_text(self.preview.url, requester=self.other, initial=True)
            fetch.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                LinkPreview.queue_for_text(self.preview.url, requester=self.sender, initial=True)
            self.assertEqual(fetch.call_args.kwargs['requester_id'], self.sender.id)

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    @patch.object(LinkPreview, 'fetch_async')
    def test_queued_send_is_visible_and_cannot_be_claimed_by_a_reader(self, schedule, fetch):
        fetch.return_value = dict(url=self.preview.url, title='Saved', description='', image_url='', site_name='抖音', favicon_url='', provider_data={'adapter': 'justone'})
        with patch.object(LinkPreview, 'extract_first_url', return_value=self.preview.url), patch.object(LinkPreview, 'hash_url', return_value=self.preview.url_hash):
            with self.captureOnCommitCallbacks(execute=True):
                LinkPreview.queue_for_text(self.preview.url, requester=self.sender, initial=True)
                snapshot = LinkPreview.queue_for_text(self.preview.url).jsonl()
                LinkPreview.queue_for_text(self.preview.url, requester=self.vip, initial=True)
            self.assertTrue(snapshot['parsing'])
            self.assertEqual(snapshot['status'], 'pending')
            schedule.assert_called_once()
            waiting, changed = LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, force=True, confirmed=True)
            self.assertFalse(changed)
            self.assertTrue(waiting.jsonl()['parsing'])
            self.assertFalse(SocialParseUsage.objects.exists())
            result, changed = LinkPreview.refresh_now(self.preview.id, **schedule.call_args.kwargs)
            self.assertTrue(changed)
            self.assertEqual(result.jsonl()['status'], 'ready')
            self.assertFalse(result.jsonl()['parsing'])
            LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, initial=True)
        self.assertEqual(SocialParseUsage.objects.get(user=self.sender).count, 1)
        self.assertFalse(SocialParseUsage.objects.filter(user=self.vip).exists())
        fetch.assert_called_once()

    def test_metadata_survives_old_signature_and_age(self):
        self.preview.status = LinkPreviewStatusChoice.READY
        self.preview.title = '长期保留的标题'
        self.preview.provider_data = {'adapter': 'justone', 'video_url': 'https://v.zjcdn.com/a?t=1'}
        self.preview.fetched_at = timezone.now() - datetime.timedelta(days=300)
        self.assertFalse(LinkPreview._is_expired(self.preview))
        self.assertEqual(self.preview.jsonl()['title'], '长期保留的标题')

    def test_missing_video_keeps_metadata_but_reports_media_unavailable(self):
        self.preview.status = LinkPreviewStatusChoice.READY
        self.preview.title = '保留标题'
        self.preview.provider_data = {'provider': 'xiaohongshu_video', 'video_url': ''}
        payload = self.preview.jsonl()
        self.assertEqual(payload['status'], 'ready')
        self.assertEqual(payload['title'], '保留标题')
        self.assertEqual(payload['parse_error'], 'unavailable')

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_first_send_costs_sender_once_then_only_explicit_viewer(self, fetch):
        fetch.return_value = dict(url=self.preview.url, title='Saved', description='', image_url='', site_name='抖音', favicon_url='', provider_data={'adapter': 'justone'})
        LinkPreview.refresh_now(self.preview.id, requester_id=self.sender.id, initial=True)
        LinkPreview.refresh_now(self.preview.id, requester_id=self.sender.id, initial=True)
        LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(SocialParseUsage.objects.get(user=self.sender).count, 1)
        self.assertFalse(SocialParseUsage.objects.filter(user=self.vip).exists())

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_denial_is_request_local_and_does_not_poison_cache(self, fetch):
        before = self.preview.status
        denied, refreshed = LinkPreview.refresh_now(self.preview.id, requester_id=self.other.id, force=True, confirmed=True)
        self.assertFalse(refreshed)
        self.assertEqual(denied.jsonl()['parse_error'], 'vip_required')
        self.preview.refresh_from_db()
        self.assertEqual(self.preview.status, before)
        fetch.assert_not_called()

    @patch.dict('os.environ', {'JUSTONEAPI_TOKEN': 'test-only'})
    @patch.object(LinkPreview, 'fetch_preview_data')
    def test_confirmed_refresh_charges_new_viewer(self, fetch):
        self.preview.status = LinkPreviewStatusChoice.READY
        self.preview.provider_data = {'adapter': 'justone'}
        self.preview.fetched_at = timezone.now() - datetime.timedelta(hours=1)
        self.preview.save()
        fetch.return_value = dict(url=self.preview.url, title='new', description='', image_url='', site_name='抖音', favicon_url='', provider_data={'adapter': 'justone'})
        LinkPreview.refresh_now(self.preview.id, requester_id=self.vip.id, force=True, confirmed=True)
        self.assertEqual(SocialParseUsage.objects.get(user=self.vip).count, 1)
        self.assertFalse(SocialParseUsage.objects.filter(user=self.sender).exists())
