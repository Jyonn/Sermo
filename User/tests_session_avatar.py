from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from Space.models import Space
from User.models import RefreshToken, User
from utils import auth


class SessionAvatarTests(TestCase):
    def setUp(self):
        space = Space.objects.create(name='Avatar Session', slug='avatar-session', email='session@example.com')
        self.user = User.create(space, 'Avatar', verified=True)

    def test_login_and_refresh_include_current_avatar_without_expanding_jwt(self):
        token = auth.get_login_token(self.user)
        self.assertEqual(token['data']['avatar_uri'], self.user.avatar_uri)
        self.assertEqual(token['data']['avatar_cache_key'], self.user._dictify_avatar_cache_key())
        self.assertNotIn('avatar_uri', auth.decrypt(token['auth'], expected_type=auth.Symbols.ACCESS))
        self.user.avatar_uri = User.build_preset_avatar_uri(3)
        self.user.save(update_fields=['avatar_uri'])
        refreshed = auth.refresh_login_token(token['refresh'])
        self.assertEqual(refreshed['data']['avatar_uri'], self.user.avatar_uri)
        self.assertNotEqual(refreshed['data']['avatar_cache_key'], token['data']['avatar_cache_key'])

    def test_custom_avatar_reuses_signed_display_and_missing_avatar_is_empty(self):
        self.user.avatar_type = 'custom'
        self.user.avatar_uri = 'https://cdn.example/sermo/avatar/test.png'
        with patch('User.models.build_avatar_display_uri', return_value='https://cdn.example/avatar.png?token=example'):
            self.assertEqual(auth.get_login_token(self.user)['data']['avatar_uri'], 'https://cdn.example/avatar.png?token=example')
        self.user.avatar_uri = ''
        self.assertEqual(auth.get_login_token(self.user)['data']['avatar_uri'], '')

    def test_repeating_one_renewal_recovers_the_original_successor(self):
        old = auth.get_login_token(self.user)['refresh']
        attempt = '1' * 32
        first = self.client.post('/users/refresh', {'refresh': old, 'renewal_id': attempt}, content_type='application/json')
        self.assertEqual(first.status_code, 200)
        self.assertIn('no-store', first['Cache-Control'])
        recovered = self.client.post('/users/refresh', {'refresh': old, 'renewal_id': attempt}, content_type='application/json')
        self.assertEqual(recovered.json()['body']['refresh'], first.json()['body']['refresh'])
        self.assertEqual(RefreshToken.objects.filter(user=self.user, revoked_at__isnull=True).count(), 1)
        other = self.client.post('/users/refresh', {'refresh': old, 'renewal_id': '2' * 32}, content_type='application/json')
        self.assertEqual(other.status_code, 401)
        self.assertEqual(other.json()['identifier'], 'AUTH@REVOKED')
        self.assertEqual(self.client.post('/users/logout', {
            'refresh': old, 'renewal_id': attempt,
        }, content_type='application/json').status_code, 200)
        self.assertEqual(self.client.post('/users/refresh', {
            'refresh': old, 'renewal_id': attempt,
        }, content_type='application/json').status_code, 401)
        self.assertEqual(RefreshToken.objects.filter(user=self.user, revoked_at__isnull=True).count(), 0)

    def test_recovery_window_is_bounded_and_failed_rotation_rolls_back(self):
        old = auth.get_login_token(self.user)['refresh']
        jti = auth.decrypt(old)[auth.Symbols.JTI]
        attempt = '3' * 32
        with patch('utils.auth._session_payload', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            auth.refresh_login_token(old, attempt)
        self.assertIsNone(RefreshToken.objects.get(jti=jti).revoked_at)
        auth.refresh_login_token(old, attempt)
        RefreshToken.objects.filter(jti=jti).update(
            revoked_at=timezone.now() - timedelta(seconds=auth.REFRESH_RETRY_SECONDS + 1),
        )
        late = self.client.post('/users/refresh', {'refresh': old, 'renewal_id': attempt}, content_type='application/json')
        self.assertEqual(late.status_code, 401)
