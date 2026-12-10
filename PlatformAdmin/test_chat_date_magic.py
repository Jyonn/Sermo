import json
from datetime import datetime
from unittest.mock import patch

from django.test import RequestFactory, TestCase
from django.urls import resolve
from smartdjango import Error, OK

from Config.models import CI, Config
from PlatformAdmin.models import ChatDateMagicGrant, PlatformAuditLog
from Space.models import Space
from User.models import User
from utils import auth


class ChatDateMagicTests(TestCase):
    def setUp(self):
        Config.objects.update_or_create(key=CI.ADMIN_EMAIL, defaults={'value': 'admin@example.com'})
        self.space = Space.objects.create(name='Magic Space', slug='magic', email='owner@example.com')
        self.another_space = Space.objects.create(name='Other Space', slug='other', email='other@example.com')
        self.member = User.objects.create(space=self.space, name='Member', lower_name='member')
        self.peer = User.objects.create(space=self.space, name='Peer', lower_name='peer')
        self.admin_token = auth.get_platform_admin_token('admin@example.com')['auth']
        self.factory = RequestFactory()

    def dispatch(self, path, token, body=None):
        match = resolve(path.split('?', 1)[0])
        request = self.factory.post(
            path, data=json.dumps(body or {}), content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        return match.func(request, **match.kwargs)

    def grant(self, date='2026-12-31', *, space=None, token=None):
        path = f'/platform-admin/spaces/{(space or self.space).id}/members/{self.member.id}/chat-date-magic'
        return self.dispatch(path, token or self.admin_token, {'date': date})

    def test_only_platform_admin_can_grant_to_selected_space_member(self):
        with patch('django.utils.timezone.now', return_value=datetime.fromisoformat('2026-12-30T15:00:00+08:00')):
            for invalid in ['2026-12-29', '2026-02-30', '20261231', None]:
                with self.assertRaises(Error):
                    self.grant(invalid)
            with self.assertRaises(Error):
                self.grant(space=self.another_space)
            with self.assertRaises(Error):
                self.grant(token=auth.get_login_token(self.peer)['auth'])
            with self.assertRaises(Error):
                self.grant(token=auth.get_space_login_token(self.space)['auth'])
            self.assertFalse(ChatDateMagicGrant.objects.exists())

    def test_grant_is_idempotent_and_audited_and_expires_at_space_midnight(self):
        before = datetime.fromisoformat('2026-12-30T23:59:59+08:00')
        starts = datetime.fromisoformat('2026-12-31T00:00:00+08:00')
        ends = datetime.fromisoformat('2027-01-01T00:00:00+08:00')
        heartbeat = '/users/heartbeat?chat_date_magic=1'

        with patch('django.utils.timezone.now', return_value=before):
            self.assertEqual(self.grant(), {'date': '2026-12-31', 'created': True})
            self.assertEqual(self.grant(), {'date': '2026-12-31', 'created': False})
            self.assertEqual(ChatDateMagicGrant.objects.count(), 1)
            audit = PlatformAuditLog.objects.get(action='member.chat_date_magic_granted')
            self.assertEqual(audit.target_id, self.member.id)
            self.assertEqual(audit.metadata['space_id'], self.space.id)
            token = auth.get_login_token(self.member)['auth']
            peer_token = auth.get_login_token(self.peer)['auth']
            window = {'date': '2026-12-31', 'starts_at': starts.timestamp(), 'ends_at': ends.timestamp()}
            self.assertEqual(self.dispatch('/users/heartbeat', token), OK)
            self.assertEqual(self.dispatch(heartbeat, token), {'chat_date_magic': [window]})
            self.assertEqual(self.dispatch(heartbeat, peer_token), {'chat_date_magic': []})

        with patch('django.utils.timezone.now', return_value=ends):
            token = auth.get_login_token(self.member)['auth']
            self.assertEqual(self.dispatch(heartbeat, token), {'chat_date_magic': []})

        self.member.space = self.another_space
        self.member.save(update_fields=['space'])
        with patch('django.utils.timezone.now', return_value=starts):
            token = auth.get_login_token(self.member)['auth']
            self.assertEqual(self.dispatch(heartbeat, token), {'chat_date_magic': []})
