from datetime import timedelta
from uuid import UUID

from django.test import RequestFactory, TestCase
from django.utils import timezone

from Space.models import Space
from User.models import RefreshToken, User, WebPushSubscription
from utils import auth


class LoginDeviceTests(TestCase):
    path = '/users/me/login-devices'

    def setUp(self):
        space = Space.objects.create(name='Devices', slug='devices', email='device@example.test')
        self.user = User.create(space, 'Me', verified=True)
        self.other = User.create(space, 'Peer', verified=True)
        request = RequestFactory().get('/', HTTP_USER_AGENT='Mozilla iPhone Mobile Safari/605',
                                       HTTP_ORIGIN='https://frienden.6-79.cn')
        self.phone = auth.get_login_token(self.user, request)
        self.pc = auth.get_login_token(self.user, RequestFactory().get('/', HTTP_USER_AGENT='Windows Chrome/123'))
        self.peer = auth.get_login_token(self.other)

    def headers(self, login):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + login['auth']}

    def sessions(self, login):
        response = self.client.get(self.path, **self.headers(login))
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        return response.json()['body']

    def remove(self, key):
        return self.client.delete(self.path + '/' + key, **self.headers(self.phone))

    def test_alias_and_batch_logout_are_scoped(self):
        first, second = self.sessions(self.phone)
        result=self.client.post(self.path,{'id':second['id'],'alias':'Desk'},content_type='application/json',**self.headers(self.phone))
        self.assertEqual(result.status_code,200)
        self.assertEqual(self.sessions(self.pc)[0]['alias'],'Desk')
        self.assertEqual(self.client.delete(self.path,**self.headers(self.phone)).status_code,200)
        self.assertEqual(self.sessions(self.phone),[first])
        self.assertNotEqual(self.client.get(self.path,**self.headers(self.pc)).status_code,200)
        self.assertEqual(len(self.sessions(self.peer)),1)

    def test_wrap_midnight_and_scope(self):
        from User.login_devices import is_quiet
        path='/users/me/quiet-hours'
        value=dict(start=1380,end=420,zone='Asia/Shanghai')
        def save(row):
            return self.client.post(path,row,content_type='application/json',**self.headers(self.phone))
        self.assertEqual(save(value).json()['body']['quiet'],value)
        at=timezone.now().replace(hour=15,minute=0)
        self.assertTrue(is_quiet(self.user.pk,at))
        self.assertTrue(is_quiet(self.user.pk,at+timedelta(hours=6)))
        self.assertFalse(is_quiet(self.user.pk,at+timedelta(hours=8)))
        self.assertFalse(is_quiet(self.other.pk,at))
        self.assertNotEqual(save(dict(value,zone='nowhere')).status_code,200)
        self.assertNotEqual(save(dict(value,start=420)).status_code,200)
        self.assertEqual(save(dict(enabled=False)).status_code,200)
        self.assertFalse(is_quiet(self.user.pk,at))

    def test_rotation_and_retry_keep_one_device_and_removal_invalidates_both_tokens(self):
        initial = self.sessions(self.phone)
        self.assertEqual([row['current'] for row in initial], [True, False])
        self.assertEqual(initial[0]['client'], 'iPhone · Safari')
        self.assertEqual(initial[0]['site'], 'frienden.6-79.cn')
        self.assertEqual(set(initial[0]), {'id', 'client', 'site', 'login_at', 'verified_at', 'current'})
        attempt = 'a' * 32
        rotated = auth.refresh_login_token(self.pc['refresh'], attempt)
        retry = auth.refresh_login_token(self.pc['refresh'], attempt)
        self.assertEqual(rotated['refresh'], retry['refresh'])
        after = self.sessions(self.phone)
        self.assertEqual(len(after), 2)
        for key in ('id', 'login_at', 'client'):
            self.assertEqual(initial[1][key], after[1][key])
        self.assertEqual(self.remove(initial[1]['id']).status_code, 200)
        for login in (self.pc, rotated, retry):
            self.assertEqual(self.client.get(self.path, **self.headers(login)).status_code, 401)
            response = self.client.post('/users/refresh', {'refresh': login['refresh'], 'renewal_id': attempt},
                                        content_type='application/json')
            self.assertEqual(response.status_code, 401)
        self.assertEqual(len(self.sessions(self.phone)), 1)
        self.assertEqual(self.remove(initial[1]['id']).status_code, 200)

    def test_cannot_remove_current_or_another_account_and_hide_expired(self):
        me, pc = self.sessions(self.phone)
        peer = self.sessions(self.peer)[0]
        self.assertEqual(self.remove(me['id']).status_code, 400)
        self.remove(peer['id'])
        self.assertEqual(self.sessions(self.peer), [peer])
        RefreshToken.objects.filter(login_id=pc['id']).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.sessions(self.phone), [me])
        self.assertEqual(self.client.get(self.path, **self.headers(self.pc)).status_code, 401)
        self.assertNotEqual(self.client.get(self.path).status_code, 200)

    def test_older_client_renews_and_preserves_the_listed_identity(self):
        RefreshToken.objects.filter(login_id=self.pc['data']['sid']).update(
            login_id=None, login_at=None, client_label=None, login_site=None)
        old, _ = auth._encode_token(self.user.jwt_json(), auth.ACCESS_EXPIRE_SECONDS, auth.Symbols.ACCESS)
        self.assertEqual(self.client.get(self.path, HTTP_AUTHORIZATION='Bearer '+old).status_code, 401)
        dormant = self.sessions(self.phone)[1]
        self.assertFalse(dormant['client'])
        renewed = auth.refresh_login_token(self.pc['refresh'])
        self.assertEqual(self.sessions(renewed)[0]['id'], dormant['id'])
        self.assertEqual(len(self.sessions(self.phone)), 2)

    def test_unbinds_only_removed_login_and_blocks_late_registration(self):
        def bind(login, name):
            return WebPushSubscription.register(
                self.user, 'https://push.example.test/'+name, 'p256', 'auth', 'https://frienden.6-79.cn',
                login_id=UUID(login['data']['sid']))
        keep, drop = bind(self.phone, 'phone'), bind(self.pc, 'pc')
        self.assertEqual(self.remove(self.pc['data']['sid']).status_code, 200)
        keep.refresh_from_db()
        drop.refresh_from_db()
        self.assertTrue(keep.enabled)
        self.assertFalse(drop.enabled)
        self.assertFalse(drop.opted_in)
        self.assertIsNone(bind(self.pc, 'late'))
