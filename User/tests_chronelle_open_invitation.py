import json
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice
from Message.models import Message
from User.chronelle_account import binding_destination, config, return_context
from User.chronelle_friend_invitation import chat_signer, chat_ticket_cipher
from User.models import User
from User.tests_chronelle_friend_invitation import ChronelleFriendInvitationTests
from utils import auth


class ChronelleOpenInvitationTests(TestCase):
    setUp = ChronelleFriendInvitationTests.setUp
    bound = ChronelleFriendInvitationTests.bound
    call = ChronelleFriendInvitationTests.call
    make_friends = ChronelleFriendInvitationTests.make_friends

    def as_user(self, user):
        self.headers['HTTP_AUTHORIZATION'] = 'Bearer ' + auth.get_login_token(user)['auth']

    def ticket(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return json.loads(chat_ticket_cipher(config()[1]).decrypt(response.json()['body']['ticket'].encode()))

    def receipt(self, operation, result):
        claims = {key: operation[key] for key in ('client_id', 'origin', 'context', 'action')}
        receipt = chat_signer(config()[1], 'receipt').sign_object({**claims, 'result': result})
        return self.client.post('/users/chronelle/invitations/receipt', {'receipt': receipt}, content_type='application/json')

    @patch('User.chronelle_open_invitation.check_user_text')
    @patch('User.chronelle_open_invitation.calendar_groups', return_value=[{'id': 7, 'name': 'Personal'}])
    def test_open_invite_delivery_requires_chat_membership_and_join_is_individual(self, _groups, _safety):
        self.make_friends()
        direct = Chat.get_or_create_direct(self.user, self.other)
        group = Chat.objects.create(space=self.space, chat_type=1, created_by=self.user, title='Group')
        for user in [self.user, self.other]:
            ChatMember.objects.create(chat=group, user=user, status=ChatMemberStatusChoice.ACTIVE)
        self.bound()
        outsider = User.create(self.space, 'Outsider', verified=True)
        start = timezone.now() + timezone.timedelta(days=1)
        for chat in (direct, group):
            path = f'/users/chronelle/open-invitations/chats/{chat.pk}'
            self.as_user(self.user)
            options = self.call(path=path).json()['body']
            draft = {
                'context': options['context'], 'command_id': str(uuid4()), 'group_id': 7, 'title': 'Coffee',
                'start': start.isoformat(), 'end': (start + timezone.timedelta(hours=1)).isoformat(), 'timezone': 'UTC',
            }
            operation = self.ticket(self.call(draft, path))
            self.assertEqual(operation['action'], 'open_invite')
            self.assertNotIn('subjects', operation['payload'])
            result = {'id': str(uuid4())}
            response = self.receipt(operation, result)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.receipt(operation, result).json(), response.json())
            message = Message.objects.get(pk=response.json()['body']['message_id'])
            snapshot = message.jsonl()['payload']['calendar_invitation']
            self.assertTrue(snapshot['open_signup'])
            self.assertNotIn('invitation_id', snapshot)
            signup = f'/users/chronelle/open-invitations/{message.pk}'
            self.as_user(outsider)
            self.assertEqual(self.call(path=signup).status_code, 404)
            self.assertEqual(self.call(draft, path).status_code, 404)
            self.as_user(self.other)
            if chat == direct:
                self.assertTrue(self.call(path=signup).json()['body']['binding_required'])
                self.bound(self.other)
            self.assertEqual(binding_destination(self.other, return_context({
                'entry': 'chat', 'chat': chat.pk, 'invitation': message.pk,
            }))[1], {'chronelle_invite': message.pk})
            command = {'proposal_version': 1, 'group_id': 8, 'request_key': str(uuid4())}
            self.assertEqual(self.call({**command, 'action': 'decline'}, signup).status_code, 400)
            join = self.ticket(self.call(command, signup))
            self.assertEqual(join['action'], 'open_join')
            self.assertEqual(join['invitation_id'], result['id'])
            response = self.receipt(join, {'joined': True, 'status': 'open'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['body']['inviter']['user_id'], self.user.pk)
            self.assertEqual([member['user_id'] for member in response.json()['body']['attendees']], [self.other.pk])
            self.assertEqual(self.receipt(join, {'joined': True, 'status': 'open'}).status_code, 200)
            with patch('User.chronelle_open_invitation.remote', return_value={
                'can_join': False, 'accepted_subjects': [self.bound_subject(self.other)],
            }):
                response = self.call(path=signup)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertNotIn('accepted_subjects', response.json()['body'])
                self.assertEqual([member['user_id'] for member in response.json()['body']['attendees']], [self.other.pk])
            reply = Message.objects.get(chat=chat, user=self.other)
            payload = reply.jsonl()['payload']
            self.assertEqual((payload['target_message_id'], payload['invitation_kind'], payload['invitation_outcome']),
                             (message.pk, 'open_calendar', 'joined'))

    def bound_subject(self, user):
        from User.chronelle_open_invitation import binding_for
        return binding_for(user)['subject']
