import json
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from PlatformAdmin.models import OperationsBatch, PlatformAuditLog
from PlatformAdmin.operations import (ClientFaultView, OperationsView, ReleaseSwitchView, CONFIG_KEY,
                                      enabled, flags_for, record)
from PlatformAdmin.validators import PlatformAdminErrors
from Space.models import Space
from User.models import User
from utils import auth


class OperationsTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        space = Space.objects.create(name='Ops', slug='ops', email='ops@example.com')
        self.user = User.create(space, 'member', verified=True)
        self.token = auth.get_login_token(self.user)['auth']
        self.admin = auth.get_platform_admin_token('admin@example.com')['auth']
        cache.delete(CONFIG_KEY)
        cache.delete(f'ops:fault:{self.user.pk}')

    def tearDown(self):
        cache.delete(CONFIG_KEY)

    def post(self, view, payload, token):
        request = self.factory.post('/', data=json.dumps(payload),content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {token}')
        return view.as_view()(request)

    def dashboard(self):
        return OperationsView.as_view()(self.factory.get('/', HTTP_AUTHORIZATION=f'Bearer {self.admin}'))

    def test_stable_rollout_and_revision(self):
        self.assertTrue(flags_for(self.user)['outbox'])
        data = dict(key='outbox', spaces=[self.user.space_id+1], percent=100, enabled=True, revision=0)
        with self.captureOnCommitCallbacks(execute=True):
            self.post(ReleaseSwitchView, data, self.admin)
        self.assertFalse(flags_for(self.user)['outbox'])
        with self.assertRaises(PlatformAdminErrors.DEBUG_REPORT_INVALID.__class__):
            self.post(ReleaseSwitchView, data, self.admin)
        self.assertEqual(PlatformAuditLog.objects.filter(action='operations.rollout').count(),1)
        data['spaces'] = []
        cohorts = [enabled('outbox', self.user, {'outbox':dict(data,percent=i)}) for i in range(101)]
        self.assertEqual(cohorts,sorted(cohorts))
        self.assertFalse(cohorts[0])
        self.assertTrue(cohorts[-1])

    def test_admin_required(self):
        result = self.client.get('/platform-admin/operations',HTTP_AUTHORIZATION=f'Bearer {self.token}')
        self.assertEqual(result.status_code, auth.AuthErrors.FORMAT.code)
        self.assertIsNone(result.json()['body'])

    def test_fault_allowlist_and_rate(self):
        payload=dict(area='chat',kind='render',release='dev',browser='webkit',
                     line=2,column=45,react=185,message='personal details')
        for _ in range(2):
            self.post(ClientFaultView,payload,self.token)
        self.assertEqual(OperationsBatch.objects.filter(kind='fault').count(),1)
        self.assertNotIn('personal details',str(self.dashboard()['faults']))

    def test_metrics_histogram(self):
        for code, elapsed in [(200,35),(401,100),(502,2000)]:
            record('GET test/<int:id>',code,elapsed)
        row = next(r for r in self.dashboard()['health'] if 'test/<' in r['route'])
        self.assertEqual((row['count'],row['errors'],row['rejected'],row['slow'],row['p95']),(3,1,1,1,2000))
        record('POST app',-1,4)
        self.assertEqual(next(r for r in self.dashboard()['health'] if r['route']=='POST app')['business'],1)
