from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatTypeChoice
from Friendship.models import Friendship, FriendshipStatusChoice
from Space.models import Space
from User.management.commands.finalize_account_deletions import finalize
from User.models import AccountSwitchTicket, User, UserRoleChoice, WeChatMiniProgramIdentity
from utils import auth


class AccountDeletionTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='Home', slug='home-test', email='home@test.com')
        self.user = User.create(self.space, 'Alice', password='secret123', email='alice@test.com', verified=True)
        self.login = auth.get_login_token(self.user)
        self.peer = User.create(self.space, 'Bob')
        Chat.ensure_direct_friendship(self.user, self.peer)
        self.friend = Friendship.objects.get(user_low=self.user, user_high=self.peer)
        group = Chat.objects.create(space=self.space, chat_type=ChatTypeChoice.GROUP, created_by=self.peer)
        self.member = ChatMember.objects.create(chat=group, user=self.user, status=ChatMemberStatusChoice.ACTIVE)

    def delete(self, login=None, **proof):
        return self.client.delete('/users/me', proof or {'password': 'secret123'},
                                  content_type='application/json',
                                  HTTP_AUTHORIZATION='Bearer ' + (login or self.login)['auth'])

    def join(self, password='secret123'):
        return self.client.post('/spaces/join', dict(
            slug=self.space.slug, name=self.user.name, password=password, language='en', new_user_intent='check',
        ), content_type='application/json')

    def assert_intact(self):
        self.user.refresh_from_db()
        self.friend.refresh_from_db()
        self.member.refresh_from_db()
        self.assertFalse(self.user.is_deleted)
        self.assertEqual(self.user.lower_name, 'alice')
        self.assertEqual(self.friend.status, FriendshipStatusChoice.ACCEPTED)
        self.assertEqual(self.member.status, ChatMemberStatusChoice.ACTIVE)

    def test_verified_waits_exactly_fifteen_days_and_old_devices_cannot_cancel(self):
        other = auth.get_login_token(self.user)
        now = timezone.now()
        with patch('django.utils.timezone.now', return_value=now):
            days = self.user.json_me()['deletion_grace_days']
            self.assertEqual(days, 15)
            reply = self.delete(password='secret123', expected_grace_days=days)
        self.assertEqual(reply.status_code, 200, reply.content[:240])
        self.assert_intact()
        due = now + timedelta(days=15)
        self.assertEqual(self.user.deletion_due_at, due)
        self.assertEqual(reply.json()['body']['deletion_due_at'], due.timestamp())
        for login in (self.login, other):
            self.assertEqual(self.client.get('/users/me', HTTP_AUTHORIZATION='Bearer ' + login['auth']).status_code, 401)
            self.assertEqual(self.client.post('/users/refresh', dict(refresh=login['refresh']),
                                              content_type='application/json').status_code, 401)
        self.assertEqual(self.delete().status_code, 401)
        self.assertNotEqual(self.join('wrong-password').status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.deletion_due_at, due)
        with patch('django.utils.timezone.now', return_value=due - timedelta(microseconds=1)):
            call_command('finalize_account_deletions')
            reply = self.join()
        self.assertEqual(reply.status_code, 200, reply.content[:240])
        self.assertTrue(reply.json()['body']['auth']['deletion_cancelled'])
        self.assertFalse(finalize(self.user.pk, due))
        self.assert_intact()
        self.assertIsNone(self.user.deletion_due_at)
        self.assertNotIn('deletion_cancelled', self.join().json()['body']['auth'])
        self.assertEqual(self.delete().status_code, 401)

    def test_exact_deadline_cannot_be_undone_even_before_worker_runs(self):
        self.delete()
        self.user.refresh_from_db()
        with patch('django.utils.timezone.now', return_value=self.user.deletion_due_at):
            self.assertNotEqual(self.join().status_code, 200)
            call_command('finalize_account_deletions', dry_run=True)
            self.assert_intact()
            call_command('finalize_account_deletions')
            call_command('finalize_account_deletions')
        self.user.refresh_from_db()
        self.friend.refresh_from_db()
        self.member.refresh_from_db()
        self.assertTrue(self.user.is_deleted)
        self.assertIsNone(self.user.deletion_due_at)
        self.assertNotEqual(self.user.lower_name, 'alice')
        self.assertEqual(self.friend.status, FriendshipStatusChoice.DELETED)
        self.assertEqual(self.member.status, ChatMemberStatusChoice.LEFT)

    def test_other_space_login_does_not_cancel_until_switch_exchange(self):
        space = Space.objects.create(name='Other', slug='other-test', email='other@test.com')
        owner = User.create(space, 'Alice', email=self.user.email, verified=True)
        old = AccountSwitchTicket.issue(owner, self.user.pk)
        self.delete()
        auth.get_login_token(owner, interactive=True)
        self.assertIsNotNone(User.objects.get(pk=self.user.pk).deletion_due_at)
        path = '/users/switch-account/exchange'
        self.assertNotEqual(self.client.post(path, dict(ticket=old.token), content_type='application/json').status_code, 200)
        ticket = AccountSwitchTicket.issue(owner, self.user.pk)
        reply = self.client.post(path, dict(ticket=ticket.token), content_type='application/json')
        self.assertEqual(reply.status_code, 200, reply.content[:240])
        self.assertTrue(reply.json()['body']['auth']['deletion_cancelled'])
        self.assert_intact()
        self.assertIsNone(self.user.deletion_due_at)

    def test_wechat_login_and_nickname_proof(self):
        user = User.create(self.space, 'Mobile', verified=True)
        login = auth.get_login_token(user)
        WeChatMiniProgramIdentity.objects.create(space=self.space, user=user, app_id='wx', open_id='id')
        self.assertNotEqual(self.delete(login, name_confirmation='No').status_code, 200)
        self.assertEqual(self.delete(login, name_confirmation=user.name).status_code, 200)
        with patch('User.wechat_miniprogram.exchange_code', return_value=dict(app_id='wx', open_id='id', union_id='')):
            reply = self.client.post('/users/wechat-miniprogram/login',
                                     dict(code='fixture', space_slug=self.space.slug), content_type='application/json')
        self.assertEqual(reply.status_code, 200, reply.content[:240])
        self.assertTrue(reply.json()['body']['auth']['deletion_cancelled'])
        user.refresh_from_db()
        self.assertIsNone(user.deletion_due_at)

    def test_failed_confirmation_basic_immediate_and_official_forbidden(self):
        self.assertNotEqual(self.delete(password='wrong-password').status_code, 200)
        self.assert_intact()
        self.assertIsNone(self.user.deletion_due_at)
        basic = auth.get_login_token(self.peer)
        self.assertEqual(self.peer.deletion_grace_days, 0)
        self.assertNotEqual(self.delete(basic, name_confirmation=self.peer.name, expected_grace_days=15).status_code, 200)
        self.assertEqual(self.delete(basic, name_confirmation=self.peer.name).status_code, 200)
        self.peer.refresh_from_db()
        self.assertTrue(self.peer.is_deleted)
        official = User.objects.get(space=self.space, role=UserRoleChoice.OFFICIAL)
        self.assertNotEqual(self.delete(auth.get_login_token(official), name_confirmation=official.name).status_code, 200)
        official.refresh_from_db()
        self.assertFalse(official.is_deleted)
        self.assertIsNone(official.deletion_due_at)

    def test_admin_removal_keeps_immediate_semantics(self):
        self.delete()
        self.user.refresh_from_db()
        self.user.remove()
        self.assertTrue(self.user.is_deleted)
        self.assertIsNone(self.user.deletion_due_at)
        self.assertFalse(finalize(self.user.pk, timezone.now() + timedelta(days=16)))

    def test_failed_token_issue_rolls_back_and_stale_batch_cannot_delete_new_request(self):
        self.delete()
        self.user.refresh_from_db()
        due = self.user.deletion_due_at
        with patch('utils.auth._issue_refresh_token', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            auth.get_login_token(self.user, interactive=True)
        self.assertEqual(User.objects.get(pk=self.user.pk).deletion_due_at, due)
        next_login = self.join().json()['body']['auth']
        self.assertEqual(self.delete(next_login).status_code, 200)
        self.assertFalse(finalize(self.user.pk, due))
        self.assert_intact()
        self.assertGreater(self.user.deletion_due_at, due)
