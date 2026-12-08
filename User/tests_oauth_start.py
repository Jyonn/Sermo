from urllib.parse import parse_qs, urlencode, urlsplit

from django.test import TestCase, override_settings

from Space.models import Space
from User.models import OAuthGrant
from User.oauth_registry import mutate
from User.oauth_requests import create, resolve
from User.oauth_start import SITE_COOKIE, SITE_ORIGINS


@override_settings(OAUTH_SPACE_REQUESTS_ENABLED=True, LANGUAGES=[('en', 'English'), ('zh-CN', '简体中文')])
class OAuthStartTests(TestCase):
    callback = 'https://app.jyonn.space/callback?flow=login'

    @classmethod
    def setUpTestData(cls):
        mutate(actor='fixture', admin=True, data={
            'client_id': 'fixture',
            'name': 'Research & <Notes>',
            'redirect_uris': [cls.callback, 'https://app.6-79.cn/callback'],
            'scopes': ['profile'],
        })
        cls.space = Space.objects.create(name='OAuth test', slug='oauth-test', email='oauth@example.test')

    def parameters(self, **overrides):
        return {
            'client_id': 'fixture', 'redirect_uri': self.callback, 'response_type': 'code', 'scope': 'profile',
            'state': 'fixture-state/+#?&=', 'code_challenge': 'a' * 43, 'code_challenge_method': 'S256',
            **overrides,
        }

    def assert_consent_target(self, url, site, parameters):
        parsed = urlsplit(url)
        self.assertEqual(f'{parsed.scheme}://{parsed.netloc}', SITE_ORIGINS[site])
        self.assertEqual(parsed.path, '/oauth/authorize')
        self.assertEqual(parsed.fragment, '')
        self.assertEqual(parse_qs(parsed.query), {key: [value] for key, value in parameters.items()})

    def test_chooser_renders_all_sites_and_uses_the_initiating_apps_mirror(self):
        params = self.parameters(login_hint='oauth-test:11')
        response = self.client.get('/oauth/start', params, HTTP_REFERER='https://app.6-79.cn/',
                                   HTTP_ACCEPT_LANGUAGE='zh-CN')
        self.assertContains(response, '选择登录站点')
        self.assertContains(response, 'Research &amp; &lt;Notes&gt;')
        for origin in SITE_ORIGINS.values():
            self.assertContains(response, urlsplit(origin).hostname)
        self.assert_consent_target(response.context['automatic'], 'friendenMirror', params)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Referrer-Policy'], 'no-referrer')
        self.assertIn("frame-ancestors 'none'", response['Content-Security-Policy'])
        self.assertNotIn(SITE_COOKIE, response.cookies)

    def test_manual_choice_remembers_only_the_site_for_future_automatic_routing(self):
        params = self.parameters()
        for site in SITE_ORIGINS:
            response = self.client.get('/oauth/start', {**params, 'site': site})
            self.assertEqual(response.status_code, 302)
            self.assert_consent_target(response['Location'], site, params)
            self.assertEqual(response.cookies[SITE_COOKIE].value, site)
            self.assertTrue(response.cookies[SITE_COOKIE]['secure'])
            self.assertTrue(response.cookies[SITE_COOKIE]['httponly'])
        automatic = self.client.get('/oauth/start', {**params, 'mode': 'auto'})
        self.assert_consent_target(automatic['Location'], site, params)
        self.assertNotIn(SITE_COOKIE, automatic.cookies)
        self.assertFalse(OAuthGrant.objects.exists())

    def test_automatic_fallback_can_use_registered_mirror_callback(self):
        params = self.parameters(redirect_uri='https://app.6-79.cn/callback')
        response = self.client.get('/oauth/start', {**params, 'mode': 'auto'})
        self.assert_consent_target(response['Location'], 'friendenMirror', params)
        self.client.cookies[SITE_COOKIE] = 'unknown-site'
        response = self.client.get('/oauth/start', self.parameters(mode='auto'))
        self.assert_consent_target(response['Location'], 'friendenPrimary', self.parameters())

    def test_mirror_hint_is_routing_only_and_yields_to_a_remembered_site(self):
        params = self.parameters()
        routed = {**params, 'mode': 'auto', 'site_hint': 'friendenMirror'}
        self.assert_consent_target(self.client.get('/oauth/start', routed)['Location'], 'friendenMirror', params)
        self.client.cookies[SITE_COOKIE] = 'primary'
        self.assert_consent_target(self.client.get('/oauth/start', routed)['Location'], 'primary', params)
        bad = self.client.get('/oauth/start', {**routed, 'site_hint': 'https://unregistered.example/'})
        self.assertEqual(bad.status_code, 400)

    def test_invalid_inputs_stay_on_the_api_host_and_never_echo_the_callback(self):
        for overrides in (
            {'redirect_uri': 'https://unregistered.example/callback'},
            {'code_challenge_method': 'plain'},
            {'state': 'short'},
            {'scope': 'email'},
            {'mode': 'unknown'},
            {'mode': 'auto', 'site': 'friendenMirror'},
            {'site': 'https://unregistered.example/'},
            {'login_hint': 'oauth-test:9007199254740992'},
        ):
            with self.subTest(overrides=overrides):
                response = self.client.get('/oauth/start', self.parameters(**overrides))
                self.assertEqual(response.status_code, 400)
                self.assertNotIn('Location', response)
                self.assertNotContains(response, 'unregistered.example', status_code=400)
        duplicate = '/oauth/start?' + urlencode(self.parameters()) + '&state=another-value'
        self.assertEqual(self.client.get(duplicate).status_code, 400)

    def test_bound_request_is_forwarded_unconsumed_and_disallows_overrides(self):
        request_id = create(self.parameters(space_id=self.space.id))['request_id']
        response = self.client.get('/oauth/start', {'request_id': request_id, 'site': 'friendenPrimary'})
        self.assert_consent_target(response['Location'], 'friendenPrimary', {'request_id': request_id})
        self.assertIsNone(resolve(request_id).used_at)
        tampered = self.client.get('/oauth/start', {'request_id': request_id, 'state': 'x' * 20})
        self.assertEqual(tampered.status_code, 400)
