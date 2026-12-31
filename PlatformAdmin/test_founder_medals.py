import datetime
import json
from unittest.mock import patch
from django.test import TestCase, RequestFactory
from django.utils import timezone
from Config.models import CI, Config
from PlatformAdmin.views import FounderMedalView, MemberListView
from PlatformAdmin.models import PlatformAuditLog
from Space.models import Space
from User.models import User, UserResourceInventory
from User.growth_notifications import begin_growth_awards, growth_award_total, reset_growth_awards
from utils import auth
from smartdjango import Error


class FounderMedalTests(TestCase):
    def setUp(self):
        Config.objects.update_or_create(key=CI.ADMIN_EMAIL, defaults={'value': 'admin@example.com'})
        self.space = Space.objects.create(name='Medal Space', slug='medals', email='owner@example.com')
        self.user = User.objects.create(space=self.space, name='Founder', lower_name='founder')
        self.token = auth.get_platform_admin_token('admin@example.com')['auth']

    def update(self, year=2026, enabled=True, token=None):
        request = RequestFactory().post('/platform-admin/members/1/founder-medal',
            data=json.dumps({'year': year, 'enabled': enabled}), content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token or self.token}')
        return FounderMedalView.as_view()(request, user_id=self.user.id)

    def test_grant_is_idempotent_public_and_audited(self):
        for _ in range(2):
            self.assertEqual(self.update()['founder_medal_years'], [2026])
        self.assertEqual(UserResourceInventory.objects.filter(user=self.user, reward_id='identity.founder.2026').count(), 1)
        self.assertEqual(self.user.jsonl()['founder_medal_years'], [2026])
        self.assertTrue(PlatformAuditLog.objects.filter(action='member.founder_medal_granted').exists())
        self.assertEqual(self.user.tiny_json()['growth_level_name'], self.space.level_names[0])
        other = User.objects.create(space=self.space, name='Other', lower_name='other')
        self.assertEqual(other.founder_medal_years(), [])
        cached = User.objects.prefetch_related('resource_inventory').get(id=self.user.id)
        self.assertEqual(cached.founder_medal_years(), [2026])

    def test_bonus_is_immediate_per_year_and_not_an_admin_reward(self):
        token = begin_growth_awards()
        try:
            self.update()
            self.update()
            self.assertEqual(growth_award_total(), 0)
        finally:
            reset_growth_awards(token)
        self.user.refresh_from_db()
        self.assertEqual(self.user.growth_score, 500)
        self.assertEqual(self.user.growth_level, 3)  # password cap still applies
        growth = self.user.calculate_growth()
        self.assertEqual(growth['founder_medal_points'], 500)
        self.assertEqual(growth['recent_events'][0]['key'], 'achievement:founder_medal:2026')
        self.assertEqual(growth['recent_events'][0]['points'], 500)
        self.assertEqual(growth['daily']['earned'], 0)
        self.assertEqual(growth['weekly']['earned'], 0)
        self.assertEqual(self.user.acknowledge_founder_medal(2026)['score'], 500)
        with patch('PlatformAdmin.views.timezone.localdate', return_value=datetime.date(2027, 1, 1)):
            self.update(year=2027)
        self.assertEqual(self.user.reconcile_growth(), 1000)
        self.assertEqual(self.user.growth_events.count(), 2)

    def test_existing_medals_are_backfilled_once_unless_revoked(self):
        for year, data in [(2026, {'acknowledged_at':'2026-01-01'}), (2027, {'revoked_at':'2027-01-01'})]:
            UserResourceInventory.objects.create(user=self.user, reward_id=f'identity.founder.{year}',
                resource_type='identity', source='system', metadata=data)
        self.assertEqual(self.user.calculate_growth()['score'], 500)
        self.assertEqual(self.user.calculate_growth()['pending_founder_medal_years'], [])
        self.assertEqual(list(self.user.growth_events.values_list('event_key', flat=True)),
                         ['achievement:founder_medal:2026'])

    def test_bonus_and_medal_roll_back_together(self):
        with patch('PlatformAdmin.views._audit', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.update()
        self.user.refresh_from_db()
        self.assertEqual(self.user.growth_score, 0)
        self.assertFalse(self.user.growth_events.exists())
        self.assertEqual(self.user.founder_medal_years(), [])

    def test_revocation_retains_history_and_regrant_restores(self):
        self.update()
        self.assertEqual(self.update(enabled=False)['founder_medal_years'], [])
        self.assertTrue(UserResourceInventory.objects.filter(user=self.user, reward_id='identity.founder.2026').exists())
        self.assertEqual(self.user.reconcile_growth(), 500)
        self.assertEqual(self.update()['founder_medal_years'], [2026])
        self.assertEqual(self.user.reconcile_growth(), 500)
        self.assertEqual(self.user.growth_events.count(), 1)

    def test_ceremony_acknowledgement_is_persistent_and_idempotent(self):
        self.update()
        self.assertEqual(self.user.calculate_growth()['pending_founder_medal_years'], [2026])
        self.assertEqual(self.user.acknowledge_founder_medal(2026)['pending_founder_medal_years'], [])
        self.assertEqual(self.user.acknowledge_founder_medal(2026)['pending_founder_medal_years'], [])
        self.update()
        self.assertEqual(self.user.founder_medal_years(pending_only=True), [])
        self.update(enabled=False)
        with self.assertRaises(Error):
            self.user.acknowledge_founder_medal(2026)
        self.update()
        self.assertEqual(self.user.founder_medal_years(pending_only=True), [2026])

    def test_cannot_acknowledge_unowned_or_malformed_awards(self):
        for year in [2026, True, '2026', None]:
            with self.assertRaises(Error):
                self.user.acknowledge_founder_medal(year)

    def test_admin_choices_start_at_2025_and_follow_the_server_year(self):
        request = RequestFactory().get('/platform-admin/members',
            HTTP_AUTHORIZATION=f'Bearer {self.token}')
        with patch('PlatformAdmin.views.timezone.localdate', return_value=datetime.date(2027, 1, 1)):
            members = MemberListView.as_view()(request, space_id=self.space.id)
        self.assertEqual(members[0]['founder_award_years'], [2027, 2026, 2025])

    def test_past_medals_are_independent_and_can_be_acknowledged(self):
        self.update(year=2026)
        self.assertEqual(self.update(year=2025)['founder_medal_years'], [2026, 2025])
        self.assertEqual(self.user.acknowledge_founder_medal(2025)['pending_founder_medal_years'], [2026])
        self.update(year=2025, enabled=False)
        self.update(year=2025)
        self.assertEqual(self.user.reconcile_growth(), 1000)
        self.assertEqual(self.user.growth_events.count(), 2)
        self.assertEqual(self.user.award_founder_medal_growth(2024), 0)

    def test_invalid_input_and_member_token_are_rejected(self):
        for year in [True, '2026', 2024, timezone.localdate().year + 1]:
            with self.assertRaises(Error):
                self.update(year=year)
        with self.assertRaises(Error):
            self.update(enabled='true')
        with self.assertRaises(Error):
            self.update(token=auth.get_login_token(self.user)['auth'])
        self.assertEqual(UserResourceInventory.objects.filter(user=self.user).count(), 0)
        self.assertFalse(self.user.growth_events.exists())
