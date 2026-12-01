from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase

from Space.models import Space
from User.growth import RETIRED_AVATAR_FRAMES
from User.home_city import LEGACY_WEATHER_BACKGROUND_STYLES
from User.models import User, UserFeatureDiscovery, UserResourceInventory
from utils.auth import get_login_token


class RetiredAppearanceTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='Retired appearances', slug='retired-appearances', email='frames@example.com')
        self.user = User.create(space=self.space, name='Listener')

    def test_migration_resets_only_retired_selections(self):
        active = User.create(space=self.space, name='Another listener')
        User.objects.filter(pk=active.pk).update(avatar_frame_style='orbit', profile_card_theme='mayday')
        migration = import_module('User.migrations.0104_retire_music_appearances')
        for frame in RETIRED_AVATAR_FRAMES - LEGACY_WEATHER_BACKGROUND_STYLES:
            with self.subTest(frame=frame):
                User.objects.filter(pk=self.user.pk).update(avatar_frame_style=frame, profile_card_theme='she')
                migration.reset_retired_appearances(apps, SimpleNamespace(connection=connection))
                self.user.refresh_from_db()
                self.assertEqual(self.user.avatar_frame_style, 'none')
                self.assertEqual(self.user.profile_card_theme, 'default')
        active.refresh_from_db()
        self.assertEqual(active.avatar_frame_style, 'orbit')
        self.assertEqual(active.profile_card_theme, 'mayday')

    def test_weather_frame_retirement_preserves_background_and_city(self):
        migration = import_module('User.migrations.0106_retire_weather_avatar_frames')
        for frame in LEGACY_WEATHER_BACKGROUND_STYLES:
            with self.subTest(frame=frame):
                User.objects.filter(pk=self.user.pk).update(
                    avatar_frame_style=frame, chat_background_theme=frame, home_city_id='CN-CITY-3301',
                )
                migration.remove_weather_frames(apps, SimpleNamespace(connection=connection))
                self.user.refresh_from_db()
                self.assertEqual(self.user.avatar_frame_style, 'none')
                self.assertEqual(self.user.chat_background_theme, frame)
                self.assertEqual(self.user.home_city_id, 'CN-CITY-3301')
        User.objects.filter(pk=self.user.pk).update(avatar_frame_style='orbit')
        migration.remove_weather_frames(apps, SimpleNamespace(connection=connection))
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar_frame_style, 'orbit')

    def test_cached_selections_fall_back_and_old_inventory_is_hidden(self):
        UserResourceInventory.grant(self.user, 'frame', 'frame.gem', 'gem')
        UserResourceInventory.grant(self.user, 'profile', 'profile.she', 'she')
        UserResourceInventory.grant_growth_rewards(self.user, 18)
        self.user.set_personalization(chat_bubble_style='default', avatar_frame_style='gem', profile_card_theme='she')
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar_frame_style, 'none')
        self.assertEqual(self.user.profile_card_theme, 'default')
        inventory = {item['resource_key'] for item in UserResourceInventory.payload_for(self.user)}
        self.assertFalse(inventory & (RETIRED_AVATAR_FRAMES | {'she'}))
        self.assertTrue({'niko-run', 'fufu-wave', 'mayday'}.issubset(inventory))

    def test_discovery_keeps_active_appearances_and_rejects_retired_ones(self):
        url = '/users/me/feature-discoveries'
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + get_login_token(self.user)['auth']}
        with patch.object(User, 'effective_growth_level', return_value=18):
            available = {reward['id'] for reward in UserFeatureDiscovery.appearance_rewards(self.user)}
            self.assertEqual(available, {'profile.accusefive', 'profile.landlords-cat', 'profile.mayday', 'bubble.liquid-glass'})
            for reward_id in ('frame.gem', 'profile.she'):
                response = self.client.post(url, {'reward_id': reward_id}, content_type='application/json', **headers)
                self.assertEqual(response.status_code, 400)
            response = self.client.post(url, {'reward_id': 'profile.mayday'}, content_type='application/json', **headers)
            self.assertEqual(response.status_code, 200)
