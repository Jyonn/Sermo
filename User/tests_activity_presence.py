from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from Friendship.models import Friendship
from Chat.models import Chat
from User.activity_presence import friend_activities, track_summary
from Space.models import Space
from User.models import User, ListeningPresence
from utils.auth import get_login_token


class ActivityPresenceTests(TestCase):
    def setUp(self):
        space = Space.objects.create(name='Space', slug='presence-test', email='space@example.test')
        self.user = User.create(space, 'Host', verified=True)
        self.friend = User.create(space, 'Friend', verified=True)
        self.other = User.create(space, 'Other', verified=True)
        Friendship.ensure_locked_friendship(self.user, self.friend)
        self.headers = self.auth(self.user)
        self.path = f'/users/{self.user.pk}/presence/activities'
        self.player = str(uuid4())
        self.track = dict(provider='netease_music', title='Test', artists=['Artist'], song_id='123',
                          canonical_url='https://example.test/bad', audio_url='private')

    def auth(self, user):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + get_login_token(user)['auth']}

    def share(self, track, player=None):
        return self.client.post('/users/me/presence/music', dict(playback_id=player or self.player, track=track),
                                content_type='application/json', **self.headers)

    def read(self, user=None):
        response = self.client.get(self.path, **self.auth(user or self.friend))
        self.assertIn('no-store', response['Cache-Control'])
        return response.json()['body']

    def save(self, **changes):
        return self.client.post('/users/me/interface-preferences', dict(patch=changes),
                                content_type='application/json', **self.headers)

    @patch('User.activity_presence.playing_games')
    def test_visibility_is_independent_and_only_for_friends(self, game):
        game.return_value = {self.user.pk: dict(key='uno', title='UNO', title_en='UNO')}
        self.assertEqual(self.share(self.track).status_code, 200)
        self.save(presence_mode='busy')
        self.assertEqual(self.read(), dict(game=game.return_value[self.user.pk], music=dict(
            provider='netease_music', title='Test', artists=['Artist'], url='https://music.163.com/#/song?id=123')))
        self.assertEqual(self.read(self.other), {})
        self.assertNotIn('music', self.user.json_friend(self.other))
        self.assertEqual(self.save(show_game_status=False).status_code, 200)
        self.assertEqual(set(self.read()), {'music'})
        self.save(show_game_status=True, show_music_status=False)
        self.share(self.track)
        self.assertEqual(set(self.read()), {'game'})
        self.assertFalse(ListeningPresence.objects.exists())
        self.save(presence_mode='invisible', show_music_status=True)
        self.share(self.track)
        self.assertEqual(self.read(), {})
        self.assertFalse(ListeningPresence.objects.exists())
        self.save(presence_mode='online')
        User.objects.filter(pk=self.user.pk).update(last_heartbeat=timezone.now()-timedelta(hours=1))
        self.assertEqual(self.read(), {})

    def test_chat_poll_shares_visibility_and_clears_stale_state(self):
        Chat.get_or_create_direct(self.friend, self.user)
        cover = 'https://p2.music.126.net/abc_def-0123==/cover.jpg'
        self.share(dict(self.track, cover_url=cover))
        def poll():
            response = self.client.get('/chats/', **self.auth(self.friend))
            self.assertIn('no-store', response['Cache-Control'])
            return response.json()['body'][0].get('activities', {})
        game = dict(key='mahjong', title='麻将', title_en='Mahjong')
        with patch('User.activity_presence.playing_games', return_value={self.user.pk: game}):
            self.assertEqual(poll(), self.read())
            self.assertEqual(poll()['music']['cover_url'], cover)
            self.assertEqual(poll()['game'], game)
            compact = self.client.get('/chats/?format=compact-v1', **self.auth(self.friend))
            self.assertContains(compact, 'cover.jpg')
        self.save(show_music_status=False)
        self.assertEqual(poll(), {})
        self.save(show_music_status=True)
        self.share(self.track)
        self.save(presence_mode='invisible')
        self.assertEqual(poll(), {})

    def test_activity_queries_batched_and_artwork_limited(self):
        for cover in ('https://p1.music.126.net/abc==/img.jpg?token=secret', 'https://other.test/p1.music.126.net/',
                      'https://p1.music.126.net@other.test/a', 'blob:private'):
            self.assertNotIn('cover_url', track_summary(dict(self.track, cover_url=cover)))
        Friendship.ensure_locked_friendship(self.other, self.friend)
        self.share(self.track)
        with patch('User.activity_presence.playing_games', return_value={}) as games, self.assertNumQueries(3):
            batch = friend_activities(self.friend, {self.user.pk, self.other.pk}, timezone.now())
        games.assert_called_once()
        self.assertEqual(set(batch), {self.user.pk})

    def test_stop_is_device_scoped_and_stale_tracks_expire(self):
        self.share(self.track)
        self.share(None, str(uuid4()))
        self.assertIn('music', self.read())
        self.share(None)
        self.assertNotIn('music', self.read())
        self.share(self.track)
        with patch('django.utils.timezone.now', return_value=timezone.now()+timedelta(seconds=51)):
            self.assertNotIn('music', self.read())

    def test_rejects_invalid_changes_and_untrusted_links(self):
        self.assertEqual(self.save(show_game_status='false').status_code, 400)
        self.assertEqual(self.share(dict(self.track, provider='pocklo_music')).status_code, 400)
        self.assertEqual(self.share(dict(self.track, song_id='javascript:alert')).status_code, 400)
        self.assertFalse(ListeningPresence.objects.exists())

    def test_own_header_uses_chat_poll_even_before_first_conversation(self):
        self.share(self.track)
        def poll():
            result = self.client.get('/chats/?format=compact-v1&self_activities=1', **self.headers).json()['body']
            return result.get('self_activities') if isinstance(result, dict) else None
        self.assertEqual(poll()['music']['title'], 'Test')
        self.save(show_music_status=False)
        self.assertIsNone(poll())

    def test_original_music_page_visible_to_friends_without_listener_parameters(self):
        page = 'https://y.music.163.com/m/song?id=123'
        self.share(dict(self.track, share_url=page + '&userid=45&token=secret#private'))
        public = self.read()['music']
        self.assertEqual(public['share_url'], page)
        self.assertEqual(public['url'], 'https://music.163.com/#/song?id=123')
        self.assertNotIn('audio_url', public)
        self.assertEqual(self.read(self.other), {})
        for bad in (page+'4', page+'&id=456', page.replace('163.com', '163.com@bad.test'),
                    page.replace('/song', '/audio.mp3'), 'https://[broken', 'blob:abc', {}):
            self.assertNotIn('share_url', track_summary(dict(self.track, share_url=bad)))

    def test_presence_uses_existing_link_preview_metadata_only(self):
        from Message.models import LinkPreview, LinkPreviewStatusChoice
        url = 'https://y.music.163.com/m/song?id=123'
        cover = 'https://p2.music.126.net/abc==/art.jpg'
        LinkPreview.objects.create(url=url, url_hash=LinkPreview.hash_url(url),
            status=LinkPreviewStatusChoice.READY, fetched_at=timezone.now(),
            provider_data=dict(provider='netease_music', song_id=123, title='Card', artists=['Singer'],
                               cover_url=cover, album='Album', duration_ms=90000,
                               lyrics={'original': 'private'}, audio_url='private'))
        with patch.object(LinkPreview, 'fetch_async') as fetch:
            self.share(self.track)
            self.assertEqual(self.read()['music'], dict(
                provider='netease_music', title='Card', artists=['Singer'], cover_url=cover,
                album='Album', duration_ms=90000, url='https://music.163.com/#/song?id=123'))
            self.assertEqual(self.read(self.other), {})
            self.assertEqual(track_summary(dict(self.track, song_id=456))['title'], 'Test')
            fetch.assert_not_called()

    def test_opaque_music_link_must_match_an_existing_card(self):
        from Message.models import LinkPreview, LinkPreviewStatusChoice
        link = 'https://163cn.tv/AbC123'
        track = dict(self.track, share_url=link)
        self.assertNotIn('share_url', track_summary(track))
        LinkPreview.objects.create(url='https://music.163.com/#/song?id=123',
            url_hash=LinkPreview.hash_url(link), status=LinkPreviewStatusChoice.READY,
            provider_data={'provider': 'netease_music', 'song_id': 123})
        self.assertEqual(track_summary(track)['share_url'], link)
        self.assertNotIn('share_url', track_summary(dict(track, song_id=456)))

    def test_other_music_pages_keep_only_song_identifiers(self):
        for provider, page in (
            ('apple_music', 'https://music.apple.com/cn/album/title/456?i=123'),
            ('qq_music', 'https://i.y.qq.com/n2/m/share/details/song.html?songmid=123'),
            ('kuwo_music', 'https://m.kuwo.cn/yinyue/123'),
            ('qishui_music', 'https://qishui.douyin.com/qishui/share/track?track_id=123'),
        ):
            track = dict(self.track, provider=provider, share_url=page)
            self.assertEqual(track_summary(track)['share_url'], page)
            self.assertNotIn('share_url', track_summary(dict(track, song_id=456)))

    def test_public_frienden_audio_comes_from_catalog_only(self):
        song = dict(self.track, provider='frienden_music', song_id='letter-2026-v5',
                    audio_url='https://example.test/private?token=secret')
        self.share(song)
        public = self.read()['music']
        self.assertIn('/resources/assets/813/display/', public['audio_url'])
        self.assertNotIn('secret', str(public))
        self.assertEqual(public['artists'], ['Frienden'])
        self.assertEqual(self.share(dict(song, song_id='other')).status_code, 400)
        self.assertNotIn('audio_url', track_summary(self.track))

    def test_binding_is_in_private_snapshot(self):
        with patch('User.interface_preferences.chronelle_bound', return_value=True):
            self.assertTrue(self.client.get('/users/me/interface-preferences', **self.headers).json()['body']['chronelle_bound'])
        self.assertNotIn('chronelle_bound', self.user.json_friend(self.friend))

    def test_same_public_song_only_no_direct_download_or_account_leak(self):
        token = str(uuid4())
        public = f'https://pocklo.jyonn.space/share/{token}'
        self.assertEqual(self.share(dict(self.track, provider='pocklo_music', canonical_url=public)).status_code, 200)
        self.assertEqual(self.read()['music']['url'], public)
        self.assertNotIn('private', str(self.read()))
        elsewhere = Space.objects.create(name='Away', slug='presence-away', email='away@example.test')
        self.assertEqual(self.read(User.create(elsewhere, 'Away', verified=True)), {})
        Friendship.objects.filter(space=self.user.space).delete()
        self.assertEqual(self.read(), {})
