from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Friendship.models import Friendship
from Space.models import Space
from User.models import User
from utils.auth import get_login_token


class InterfacePreferencesTests(TestCase):
    url = '/users/me/interface-preferences'

    def setUp(self):
        space = Space.objects.create(name='Settings', slug='settings-test', email='settings@example.test')
        self.member = User.create(space, 'First', verified=True)
        self.other_member = User.create(space, 'Second', verified=True)
        self.headers = self.headers_for(self.member)

    def headers_for(self, user):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + get_login_token(user)['auth']}

    def save(self, changes, operation='patch'):
        return self.client.post(self.url, {operation: changes}, content_type='application/json', **self.headers)

    def test_unset_entry_stays_unset_until_selected(self):
        result = self.client.get(self.url, **self.headers)
        body = result.json()['body']
        self.assertEqual(body['values'], {})
        self.assertEqual(body['revision'], 0)
        self.assertEqual(body['invisible']['remaining'], 2)
        self.assertIn('no-store', result['Cache-Control'])
        self.member.refresh_from_db()
        self.assertIsNone(self.member.interface_preferences)
        self.assertNotEqual(self.client.get(self.url).json().get('code'), 0)

    def test_letter_envelope_is_dismissed_once_per_account_across_devices(self):
        key = 'annual_letter_2026_seen'
        self.assertEqual(self.save({key: True}).status_code, 200)
        self.assertTrue(self.client.get(self.url, **self.headers_for(self.member)).json()['body']['values'][key])
        self.assertNotIn(key, self.client.get(self.url, **self.headers_for(self.other_member)).json()['body']['values'])
        self.assertEqual(self.save({key: False}).status_code, 400)

    def test_account_settings_persist_and_are_private(self):
        values = {'appearance': 'dark', 'mobile_voice_input': 'tap', 'square_entry': 'explore',
                  'square_layout_mode': 'per-channel', 'square_layout_explore': 'masonry',
                  'square_layout_friends': 'list', 'square_layout_user': 'masonry',
                  'personal_theme': {'theme': 'default', 'period': 'default|christmas:2026'},
                  'christmas_background_override': False}
        saved = self.save(values).json()['body']
        self.assertEqual(saved['values'], values)
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(self.client.get(self.url, **self.headers_for(self.member)).json()['body'], saved)
        self.assertEqual(self.client.get(self.url, **self.headers_for(self.other_member)).json()['body']['values'], {})
        self.member.refresh_from_db()
        self.assertEqual(self.member.interface_preferences['appearance'], 'dark')

    def test_updates_merge_independent_fields_and_migration_is_idempotent(self):
        self.save({'square_entry': 'friends', 'square_layout_friends': 'masonry'})
        old_device = {'square_entry': 'explore', 'square_layout_mode': 'per-channel',
                      'square_layout_friends': 'list', 'appearance': 'dark'}
        saved = self.save(old_device, 'migrate').json()['body']
        self.assertEqual(saved['revision'], 2)
        self.assertEqual(saved['values'], {'square_entry': 'friends', 'appearance': 'dark',
                         'square_layout_friends': 'masonry', 'square_layout_mode': 'per-channel'})
        self.assertEqual(self.save(old_device, 'migrate').json()['body'], saved)
        patched = self.save({'mobile_voice_input': 'tap'}).json()['body']
        self.assertEqual(patched['values'], {**saved['values'], 'mobile_voice_input': 'tap'})

    def test_liquid_glass_theme_saves_independently_of_bubble_unlock(self):
        theme = {'theme': 'liquid-glass', 'period': 'default'}
        result = self.save({'personal_theme': theme, 'seen_theme_tokens': ['liquid-glass']})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client.get(self.url, **self.headers).json()['body']['values'], {
            'personal_theme': theme, 'seen_theme_tokens': ['liquid-glass'],
        })
        self.member.refresh_from_db()
        self.assertEqual(self.member.chat_bubble_style, 'default')

    def test_liquid_glass_material_is_an_independent_account_setting(self):
        self.save({'personal_theme': {'theme': 'default', 'period': 'default'}})
        response = self.save({'liquid_glass_material': 'paper'})
        self.assertEqual(response.status_code, 200)
        self.save({'personal_theme': {'theme': 'liquid-glass', 'period': 'default'}})
        self.assertEqual(self.client.get(self.url, **self.headers_for(self.member)).json()['body']['values'], {
            'personal_theme': {'theme': 'liquid-glass', 'period': 'default'},
            'liquid_glass_material': 'paper',
        })
        self.assertEqual(self.client.get(self.url, **self.headers_for(self.other_member)).json()['body']['values'], {})
        self.assertEqual(self.save({'liquid_glass_material': 'ink'}).json()['body']['values']['liquid_glass_material'], 'ink')

    def test_christmas_material_saves_without_changing_the_theme(self):
        theme = {'theme': 'liquid-glass', 'period': 'default'}
        self.save({'personal_theme': theme, 'appearance': 'dark', 'christmas_background_override': False})
        self.assertEqual(self.save({'liquid_glass_material': 'christmas'}).status_code, 200)
        self.assertEqual(self.client.get(self.url, **self.headers).json()['body']['values'], {
            'personal_theme': theme, 'appearance': 'dark', 'liquid_glass_material': 'christmas',
            'christmas_background_override': False,
        })

    def test_birthday_material_keeps_the_ordinary_material_and_can_be_cleared(self):
        token = f'birthday:{self.member.pk}:2026'
        self.save({'liquid_glass_material': 'paper'})
        self.assertEqual(self.save({'liquid_glass_birthday_token': token}).status_code, 200)
        self.assertEqual(self.client.get(self.url, **self.headers).json()['body']['values'], {
            'liquid_glass_material': 'paper', 'liquid_glass_birthday_token': token,
        })
        self.assertEqual(self.client.get(self.url, **self.headers_for(self.other_member)).json()['body']['values'], {})
        self.assertEqual(self.save({'liquid_glass_birthday_token': 'birthday:'}).status_code, 400)
        self.assertEqual(self.save({'liquid_glass_birthday_token': 'christmas:2026'}).status_code, 400)
        self.assertEqual(self.save({
            'liquid_glass_material': 'ink', 'liquid_glass_birthday_token': None,
        }).json()['body']['values'], {'liquid_glass_material': 'ink'})

    def test_retired_weave_preferences_switch_to_terrazzo(self):
        self.member.interface_preferences = {'liquid_glass_material': 'weave', 'appearance': 'dark', 'revision': 3}
        self.member.save(update_fields=['interface_preferences'])
        saved = self.client.get(self.url, **self.headers).json()['body']
        self.assertEqual(saved['values'], {'liquid_glass_material': 'terrazzo', 'appearance': 'dark'})
        self.assertEqual(saved['revision'], 3)

        patched = self.save({'appearance': 'light'}).json()['body']
        self.assertEqual(patched['values'], {'liquid_glass_material': 'terrazzo', 'appearance': 'light'})
        self.assertEqual(patched['revision'], 4)
        self.member.refresh_from_db()
        self.assertEqual(self.member.interface_preferences['liquid_glass_material'], 'terrazzo')
        self.assertEqual(self.save({'liquid_glass_material': 'weave'}).json()['body'], patched)

    def test_seen_themes_are_merged_and_bounded(self):
        self.save({'seen_theme_tokens': [f'christmas:{2000 + i}' for i in range(20)]})
        saved = self.save({'seen_theme_tokens': ['christmas:2019', 'birthday:123:2026']}).json()['body']['values']
        self.assertEqual(len(saved['seen_theme_tokens']), 20)
        self.assertNotIn('christmas:2000', saved['seen_theme_tokens'])
        self.assertEqual(saved['seen_theme_tokens'][-1], 'birthday:123:2026')

    def test_invalid_writes_cannot_change_existing_preferences(self):
        saved = self.save({'appearance': 'dark'}).json()['body']
        for invalid in ({'appearance': False}, {'square_layout_user': 'unknown'}, {'square_entry': ''},
                        {'user_id': self.other_member.id}, {'christmas_background_override': 1},
                        {'liquid_glass_material': 'glaze'}, {'liquid_glass_material': None},
                        {'personal_theme': {'theme': 'christmas-2026', 'period': 'default||bad'}},
                        {'seen_theme_tokens': ['bad token']}, {'seen_theme_tokens': ['default'] * 21}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.save(invalid).status_code, 400)
        self.assertEqual(self.client.get(self.url, **self.headers).json()['body'], saved)

    def test_last_seen_projection_is_viewer_aware_and_defaults_to_exact(self):
        official = self.member.space.official_user
        Friendship.create(self.member, self.other_member, bypass_capability=True).accept(self.other_member)
        last_seen = timezone.now() - timedelta(hours=2)
        User.objects.filter(pk=self.member.pk).update(last_heartbeat=last_seen)

        def friend_payload(viewer):
            rows = self.client.get('/friends/', **self.headers_for(viewer)).json()['body']
            return next(row for row in rows if row['user_id'] == self.member.pk)

        self.assertEqual(friend_payload(self.other_member)['last_heartbeat'], last_seen.timestamp())
        self.assertEqual(self.save({'offline_display': 'approximate', 'offline_display_seen': True}).status_code, 200)
        masked = friend_payload(self.other_member)
        self.assertEqual(masked['last_active_bucket'], 'day')
        self.assertEqual(masked['last_heartbeat'], 0)
        self.assertEqual(friend_payload(official)['last_heartbeat'], last_seen.timestamp())

        last_seen -= timedelta(days=1)
        User.objects.filter(pk=self.member.pk).update(last_heartbeat=last_seen)
        older = friend_payload(self.other_member)
        self.assertNotIn('last_active_bucket', older)
        self.assertEqual(older['last_heartbeat'], last_seen.timestamp())

    @patch('Chat.models.ChatUserPreference.emit_peer_online_events')
    def test_invisible_presence_freezes_when_heartbeat_continues(self, emit_online):
        last_seen = timezone.now() - timedelta(hours=2)
        User.objects.filter(pk=self.member.pk).update(last_heartbeat=last_seen)
        saved = self.save({'presence_mode': 'invisible'}).json()['body']
        self.assertEqual(saved['values'], {'presence_mode': 'invisible'})
        self.member.refresh_from_db()
        self.member.heartbeat()
        self.assertTrue(self.member.is_alive)
        self.assertFalse(self.member.jsonl()['is_alive'])
        self.assertEqual(self.member.json_friend(self.other_member)['last_heartbeat'], last_seen.timestamp())
        emit_online.assert_not_called()
        self.save({'presence_mode': 'busy'})
        self.member.refresh_from_db()
        self.assertEqual(self.member.json_friend(self.other_member)['presence_status'], 'busy')

    @patch('User.presence.current_calendar_busy_until')
    @patch('User.interface_preferences.chronelle_bound', return_value=True)
    def test_auto_presence_refreshes_and_shares_only_the_status(self, bound, calendar):
        self.assertEqual(self.save({'presence_mode': 'auto'}).status_code, 200)
        calendar.return_value = (timezone.now() + timedelta(minutes=2)).timestamp()
        endpoint = '/users/me/presence/refresh'
        for _ in range(2):
            response = self.client.post(endpoint, HTTP_ORIGIN='https://frienden.jyonn.space', **self.headers)
            refreshed = response.json()['body']
            self.assertEqual(refreshed['presence_status'], 'busy')
            self.assertTrue(refreshed['is_alive'])
            self.assertEqual(refreshed['preferences']['automatic_busy_until'], calendar.return_value)
        calendar.assert_called_once()
        self.member.refresh_from_db()
        shared = self.member.json_friend(self.other_member)
        self.assertEqual(shared['presence_status'], 'busy')
        self.assertNotIn('automatic_busy_until', shared)
        self.assertEqual(self.client.get(self.url, **self.headers).json()['body'], refreshed['preferences'])

        calendar.return_value = timezone.now().timestamp()
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(seconds=65)):
            free = self.client.post(endpoint, HTTP_ORIGIN='https://frienden.jyonn.space', **self.headers).json()['body']
            self.assertEqual(free['presence_status'], 'online')
            self.assertIsNone(free['preferences']['automatic_busy_until'])
            self.assertEqual(free['preferences']['values'], {'presence_mode': 'auto'})

        self.save({'presence_mode': 'online'})
        self.member.refresh_from_db()
        self.assertEqual(self.member.json_friend(self.other_member)['presence_status'], 'online')

    def test_auto_presence_requires_chronelle_binding(self):
        self.assertEqual(self.save({'presence_mode': 'auto'}).status_code, 409)

    def test_invisible_openings_are_limited_and_repeat_selection_keeps_original_deadline(self):
        start = datetime(2026, 11, 29, 21, tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('django.utils.timezone.now', return_value=start) as clock:
            first = self.save({'presence_mode': 'invisible'}).json()['body']
            self.assertEqual(first['invisible']['remaining'], 1)
            self.assertEqual(first['invisible']['expires_at'], (start + timedelta(hours=12)).timestamp())
            clock.return_value = start + timedelta(hours=1)
            self.assertEqual(self.save({'presence_mode': 'invisible'}).json()['body'], first)
            self.save({'presence_mode': 'online'})
            second = self.save({'presence_mode': 'invisible'}).json()['body']
            self.assertEqual(second['invisible']['remaining'], 0)
            self.save({'presence_mode': 'busy'})
            blocked = self.save({'presence_mode': 'invisible', 'appearance': 'dark'})
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(blocked.json()['identifier'], 'PRESENCE@WEEKLY_LIMIT')
            self.assertEqual(self.client.get(self.url, **self.headers).json()['body']['values'], {'presence_mode': 'busy'})
            clock.return_value = datetime(2026, 11, 30, tzinfo=start.tzinfo)
            self.assertEqual(second['invisible']['resets_at'], clock.return_value.timestamp())
            self.assertEqual(self.save({'presence_mode': 'invisible'}).json()['body']['invisible']['remaining'], 1)

    @patch('Chat.models.ChatUserPreference.emit_peer_online_events')
    def test_invisible_mode_survives_week_reset_and_expires_after_twelve_hours(self, emit_online):
        start = datetime(2026, 11, 29, 23, 30, tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch('django.utils.timezone.now', return_value=start) as clock:
            self.save({'presence_mode': 'invisible'})
            clock.return_value = start + timedelta(hours=12) - timedelta(seconds=1)
            self.member.heartbeat()
            self.member.refresh_from_db()
            visible_before = self.client.get(self.url, **self.headers).json()['body']
            self.assertEqual(visible_before['values']['presence_mode'], 'invisible')
            self.assertEqual(visible_before['invisible']['remaining'], 2)
            self.assertFalse(self.member.json_friend(self.other_member)['is_alive'])
            emit_online.assert_not_called()

            clock.return_value = start + timedelta(hours=12)
            visible_after = self.client.get(self.url, **self.headers).json()['body']
            self.assertEqual(visible_after['values']['presence_mode'], 'online')
            self.assertIsNone(visible_after['invisible']['expires_at'])
            self.assertTrue(self.member.json_friend(self.other_member)['is_alive'])
            self.assertEqual(self.save({'presence_mode': 'invisible'}).json()['body']['invisible']['remaining'], 1)

    def test_existing_invisible_mode_uses_saved_heartbeat_and_keeps_the_opening(self):
        now = datetime(2026, 11, 29, 23, 45, tzinfo=ZoneInfo('Asia/Shanghai'))
        last_seen = now - timedelta(minutes=20)
        User.objects.filter(pk=self.member.pk).update(interface_preferences={
            'presence_mode': 'invisible', '_invisible_heartbeat': last_seen.timestamp(),
        })
        with patch('django.utils.timezone.now', return_value=now):
            snapshot = self.client.get(self.url, **self.headers).json()['body']
            self.assertEqual(snapshot['invisible']['expires_at'], (last_seen + timedelta(hours=12)).timestamp())
            self.assertEqual(snapshot['invisible']['remaining'], 1)
            self.save({'presence_mode': 'online'})
            self.assertEqual(self.save({'presence_mode': 'invisible'}).json()['body']['invisible']['remaining'], 0)
