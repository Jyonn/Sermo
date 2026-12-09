from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import TestCase

from Chat.models import Chat, ChatTypeChoice
from Friendship.models import Friendship
from Space.models import Space
from User.models import User
from utils.auth import get_login_token


class HomeCityTests(TestCase):
    def setUp(self):
        space = Space.objects.create(name='City tests', slug='city-tests', email='city@example.com')
        self.user = User.create(space=space, name='Member', language='zh-CN')
        self.headers = {'HTTP_AUTHORIZATION': f"Bearer {get_login_token(self.user)['auth']}"}
        self.route = '/users/me/home-city'
        cache.delete('home-city-weather:v3:CN-CITY-3301')
        cache.delete('home-city-weather:v3:CN-CITY-3301:request')

    def post(self, route, body):
        return self.client.post(route, body, content_type='application/json', **self.headers)

    def test_manual_search_and_location_reduce_to_requested_precision(self):
        domestic = self.client.get(self.route, {'q': '浙江杭州'}, **self.headers).json()['body'][0]
        self.assertEqual(domestic['region'], '浙江省')
        self.assertTrue(domestic['city'].startswith('杭州'))
        self.assertNotIn('latitude', domestic)
        overseas = self.post(self.route + '/location', {'latitude': 37.775, 'longitude': -122.419}).json()['body']
        self.assertEqual(overseas['region'], '加利福尼亚州')
        self.assertNotIn('city', overseas)
        self.assertEqual(overseas['id'], 'US-CA')
        located = self.post(self.route + '/location', {'latitude': 30.274, 'longitude': 120.155}).json()['body']
        self.assertEqual(located, domestic)
        self.user.refresh_from_db()
        self.assertEqual(self.user.home_city_id, '')

    def test_invalid_coordinates_and_untrusted_city_ids_are_rejected(self):
        for coordinates in ({'latitude': 91, 'longitude': 121}, {'latitude': True, 'longitude': 50}):
            self.assertEqual(self.post(self.route + '/location', coordinates).status_code, 400)
        for invalid in ('somewhere', {'latitude': 31, 'longitude': 121}):
            self.assertEqual(self.post(self.route, {'id': invalid}).status_code, 400)

    @patch('User.home_city_views.city_weather', return_value=None)
    def test_missing_locations_and_weather_have_successful_private_empty_results(self, weather):
        missing_place = self.post(self.route + '/location', {'latitude': 0, 'longitude': 0})
        self.post(self.route, {'id': 'CN-CITY-3301'})
        missing_weather = self.client.get(self.route + '/weather', **self.headers)
        weather.assert_called_once_with('CN-CITY-3301')
        for response in (missing_place, missing_weather):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Cache-Control'], 'private, no-store')
            self.assertIsNone(response.json()['body'])

    def test_city_is_required_for_wallpapers_and_removal_preserves_avatar_frame(self):
        frame = {'chat_bubble_style': 'default', 'avatar_frame_style': 'weather-ink'}
        wallpapers = ['weather-dunhuang', 'weather-persian', 'weather-mosaic']
        frame_route = '/users/me/personalization'
        wallpaper_route = '/users/me/chat-background'
        self.assertEqual(self.post(frame_route, frame).json()['body']['avatar_frame_style'], 'none')
        self.assertEqual(self.post(wallpaper_route, {'theme': wallpapers[0]}).status_code, 400)
        me = self.post(self.route, {'id': 'CN-CITY-3301', 'latitude': 123}).json()['body']
        self.assertEqual(me['home_city']['id'], 'CN-CITY-3301')
        User.objects.filter(pk=self.user.pk).update(avatar_frame_style='orbit')
        for theme in wallpapers:
            with self.subTest(theme=theme):
                response = self.post(wallpaper_route, {'theme': theme})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['body']['chat_background_theme'], theme)
        self.user.refresh_from_db()
        self.assertNotIn('home_city', self.user.tiny_json())
        cleared = self.client.delete(self.route, **self.headers).json()['body']
        self.assertIsNone(cleared['home_city'])
        self.assertEqual(cleared['avatar_frame_style'], 'orbit')
        self.assertEqual(cleared['chat_background_theme'], 'default')

    @patch('User.home_city.requests.get')
    def test_forecast_uses_approximate_center_and_is_cached(self, get):
        self.post(self.route, {'id': 'CN-CITY-3301'})
        get.return_value = Mock()
        get.return_value.json.return_value = {'current': {'weather_code': 85, 'is_day': 0, 'temperature_2m': -2.4}}
        weather = self.client.get(self.route + '/weather', **self.headers).json()['body']
        self.assertEqual(weather['code'], 85)
        self.assertEqual(weather['temperature_celsius'], -2.4)
        self.assertNotIn('kind', weather)
        self.assertFalse(weather['daylight'])
        self.assertEqual(self.client.get(self.route + '/weather', **self.headers).json()['body'], weather)
        get.assert_called_once()
        params = get.call_args.kwargs['params']
        self.assertIn('temperature_2m', params['current'].split(','))
        self.assertEqual(params['temperature_unit'], 'celsius')
        self.assertEqual(params['latitude'], round(params['latitude'], 2))
        self.assertEqual(params['longitude'], round(params['longitude'], 2))
        self.post('/users/me/personalization', {'chat_bubble_style': 'default', 'avatar_frame_style': 'weather-ink'})
        self.user.refresh_from_db()
        for public in (self.user.tiny_json(), self.user.jsonl(), self.user.json_friend()):
            self.assertNotIn('avatar_weather', public)
            self.assertNotIn('home_city', public)

    @patch('User.home_city.requests.get')
    def test_forecast_only_uses_the_authenticated_accounts_city(self, get):
        self.post(self.route, {'id': 'CN-CITY-3301'})
        get.return_value.json.return_value = {'current': {'weather_code': 97, 'is_day': 1}}
        self.assertNotEqual(self.client.get(self.route + '/weather').status_code, 200)
        weather = self.client.get(self.route + '/weather', {'id': 'US-CA'}, **self.headers).json()['body']
        self.assertEqual(weather['code'], 97)
        self.assertNotIn('temperature_celsius', weather)
        self.assertTrue(weather['daylight'])
        self.assertAlmostEqual(get.call_args.kwargs['params']['latitude'], 30.27, places=1)

    @patch('User.home_city_views.city_weather', return_value={'code': 85, 'daylight': False, 'expires_at': 2000000000})
    def test_peer_weather_requires_current_friendship_and_explicit_sharing(self, forecast):
        peer = User.create(space=self.user.space, name='Peer')
        peer.home_city_id = 'US-CA'
        peer.save(update_fields=['home_city_id'])
        stranger = User.create(space=self.user.space, name='Stranger')
        friendship = Chat.ensure_direct_friendship(self.user, peer)
        chat = Chat.get_or_create_direct(self.user, peer)
        route = f'/chats/{chat.pk}/peer-weather'
        peer_headers = {'HTTP_AUTHORIZATION': f"Bearer {get_login_token(peer)['auth']}"}
        stranger_headers = {'HTTP_AUTHORIZATION': f"Bearer {get_login_token(stranger)['auth']}"}

        def patch_preferences(headers, **settings):
            return self.client.post('/users/me/interface-preferences', {'patch': settings},
                                    content_type='application/json', **headers)

        self.assertIsNone(self.client.get(route, **self.headers).json()['body'])
        forecast.assert_not_called()
        self.assertEqual(patch_preferences(peer_headers, share_home_weather='true').status_code, 400)
        self.assertEqual(patch_preferences(self.headers, weather_background_source='peer').json()['body']['values'],
                         {'weather_background_source': 'peer'})
        self.assertEqual(patch_preferences(peer_headers, share_home_weather=True).status_code, 200)
        self.assertIsNone(self.client.get(route, **stranger_headers).json()['body'])
        self.assertIsNone(self.client.get(route, **peer_headers).json()['body'])
        self.assertNotEqual(self.client.get(route).status_code, 200)
        forecast.assert_not_called()

        response = self.client.get(route, {'id': 'CN-CITY-3301'}, **self.headers)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        report = response.json()['body']
        self.assertEqual(report['weather']['code'], 85)
        self.assertEqual(report['city']['id'], 'US-CA')
        self.assertNotIn('latitude', report['city'])
        forecast.assert_called_once_with('US-CA')

        self.assertEqual(patch_preferences(peer_headers, share_home_weather=False).status_code, 200)
        self.assertIsNone(self.client.get(route, **self.headers).json()['body'])
        self.assertEqual(patch_preferences(peer_headers, share_home_weather=True).status_code, 200)
        chat.chat_type = ChatTypeChoice.GROUP
        chat.save(update_fields=['chat_type'])
        self.assertIsNone(self.client.get(route, **self.headers).json()['body'])
        chat.chat_type = ChatTypeChoice.DIRECT
        chat.save(update_fields=['chat_type'])
        Friendship.objects.filter(pk=friendship.pk).delete()
        self.assertIsNone(self.client.get(route, **self.headers).json()['body'])
        forecast.assert_called_once()
