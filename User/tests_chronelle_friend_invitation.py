import json
from uuid import uuid4
from unittest.mock import patch

from django.test import TestCase

from Friendship.models import Friendship, FriendshipStatusChoice
from Message.models import Message, MessageEvent, MessageEventTypeChoice, MessageTypeChoice
from User import tests_chronelle_account as fixtures
from User.chronelle_account import BindingFailure, config, store
from User.chronelle_friend_invitation import chat_signer, chat_ticket_cipher
from User.models import NotificationEvent, User
from utils import auth


class ChronelleFriendInvitationTests(TestCase):
    setUp = fixtures.ChronelleAccountTests.setUp
    bound = fixtures.ChronelleAccountTests.bound
    call = fixtures.ChronelleAccountTests.call

    def path_for_friend(self, options=False):
        return f'/users/{self.other.pk}/chronelle/invitations' + ('?options=1' if options else '')

    def make_friends(self):
        return Friendship.objects.create(
            space=self.space, user_low=self.user, user_high=self.other, status=FriendshipStatusChoice.ACCEPTED,
        )

    def draft(self, context):
        return {
            'context': context, 'command_id': str(uuid4()), 'title': 'Coffee',
            'start': '2026-12-01T10:00:00+08:00', 'end': '2026-12-01T10:30:00+08:00',
            'timezone': 'Asia/Shanghai', 'group_id': 7,
        }

    @patch('User.chronelle_friend_invitation.check_user_text')
    @patch('User.chronelle_friend_invitation.remote')
    def test_direct_invitation_and_reply_are_delivered_once_by_authenticated_receipt(self, remote, _):
        self.make_friends()
        sender_account, sender = self.bound()
        _, recipient = self.bound(self.other)
        self.headers['HTTP_ORIGIN'] = 'https://frienden.6-79.cn'
        remote.return_value = [{'id': 7, 'name': 'Personal'}]
        options = self.call(path=self.path_for_friend(options=True)).json()['body']
        remote.reset_mock()
        client_id, secret, _ = config()
        receipt_path = '/users/chronelle/invitations/receipt'

        def receipt(operation, result):
            claims = {field: operation[field] for field in ('client_id', 'origin', 'context', 'action')}
            token = chat_signer(secret, 'receipt').sign_object({**claims, 'result': result})
            return self.client.post(receipt_path, {'receipt': token}, content_type='application/json')

        draft = self.draft(options['context'])
        issued = self.call(draft, self.path_for_friend() + '?transport=direct')
        self.assertEqual(issued.status_code, 200, issued.content)
        ticket = issued.json()['body']
        self.assertEqual(ticket['url'], 'https://chronelle.6-79.cn/api/oauth/chat-invitations/')
        self.assertEqual(ticket['client_id'], client_id)
        self.assertEqual(set(ticket), {'url', 'client_id', 'ticket'})
        create = json.loads(chat_ticket_cipher(secret).decrypt(ticket['ticket'].encode(), ttl=120))
        self.assertEqual(create['grant_id'], sender['binding']['binding_id'])
        self.assertEqual(create['payload']['subjects'], [recipient['binding']['subject']])
        self.assertEqual(create['key'], f"frienden-chat-{draft['command_id']}")
        self.assertNotIn('access_token', create)
        self.assertFalse(Message.objects.filter(type=MessageTypeChoice.CHRONELLE_INVITE).exists())
        bad = self.client.post(receipt_path, {'receipt': ticket['ticket']}, content_type='application/json')
        self.assertEqual(bad.status_code, 403)

        event = {'id': str(uuid4())}
        received = receipt(create, event)
        self.assertEqual(received.status_code, 200, received.content)
        self.assertEqual(receipt(create, event).json(), received.json())
        message = Message.objects.get(pk=received.json()['body']['message_id'])
        path = f'/users/chronelle/invitations/{message.pk}?transport=direct'
        command = {'action': 'accept', 'proposal_version': 1, 'group_id': 8, 'request_key': str(uuid4())}
        self.assertEqual(self.call(command, path).status_code, 403)

        self.headers['HTTP_AUTHORIZATION'] = 'Bearer ' + auth.get_login_token(self.other)['auth']
        sender_account.delete()
        issued = self.call(command, path)
        self.assertEqual(issued.status_code, 200, issued.content)
        respond = json.loads(chat_ticket_cipher(secret).decrypt(issued.json()['body']['ticket'].encode(), ttl=120))
        self.assertEqual(respond['grant_id'], recipient['binding']['binding_id'])
        self.assertEqual(respond['invitation_id'], event['id'])
        detail = {
            **create['context']['proposal'], 'all_day': False, 'location': '', 'description': '',
            'status': 'accepted', 'can_respond': False, 'proposal_version': 1,
        }
        for _ in range(2):
            result = receipt(respond, detail)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()['body'], detail)
        self.assertEqual(Message.objects.filter(type=MessageTypeChoice.CHRONELLE_INVITE).count(), 1)
        self.assertEqual(Message.objects.filter(chat=message.chat, type=MessageTypeChoice.SYSTEM, user=self.other).count(), 1)
        self.assertEqual(message.sync_events.filter(type=MessageEventTypeChoice.UPDATED).count(), 1)
        remote.assert_not_called()

    @patch('User.chronelle_friend_invitation.remote')
    def test_only_accepted_friends_with_distinct_bindings_are_eligible(self, remote):
        self.bound()
        self.assertEqual(self.call(path=self.path_for_friend()).json()['body'], {'available': False})
        relation = self.make_friends()
        self.assertEqual(self.call(path=self.path_for_friend()).json()['body'], {'available': False})
        self.bound(self.other)
        response = self.call(path=self.path_for_friend())
        self.assertEqual(response.json()['body'], {'available': True})
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        relation.remove(self.user)
        self.assertEqual(self.call(path=self.path_for_friend()).json()['body'], {'available': False})
        remote.assert_not_called()

    @patch('User.chronelle_friend_invitation.check_user_text')
    @patch('User.chronelle_friend_invitation.remote')
    def test_sends_only_to_friend_using_organizer_grant_and_idempotency_key(self, remote, _):
        self.make_friends()
        _, sender = self.bound()
        _, recipient = self.bound(self.other)
        self.headers['HTTP_ORIGIN'] = 'https://frienden.6-79.cn'
        remote.return_value = [{'id': 7, 'name': 'Personal', 'categories': []}]
        options = self.call(path=self.path_for_friend(options=True)).json()['body']
        self.assertEqual(options['groups'], [{'id': 7, 'name': 'Personal'}])
        self.assertNotIn(recipient['binding']['subject'], str(options))
        self.assertEqual(remote.call_args.kwargs['token'], sender['access_token'])

        draft = self.draft(options['context'])
        invitation = str(uuid4())
        remote.return_value = {'id': invitation, 'share_token': 'private'}
        for _attempt in range(2):
            response = self.call(draft, self.path_for_friend())
            self.assertEqual(response.status_code, 200)
            message_id = response.json()['body']['message_id']
            self.assertEqual(response.json()['body'], {'id': invitation, 'message_id': message_id})
            self.assertEqual(remote.call_args.args, (
                'https://chronelle.6-79.cn', '/api/oauth/calendar/invitations/',
            ))
            submitted = remote.call_args.kwargs
            self.assertEqual(submitted['key'], f"frienden-chat-{draft['command_id']}")
            self.assertEqual(submitted['token'], sender['access_token'])
            self.assertEqual(submitted['body']['subjects'], [recipient['binding']['subject']])
            self.assertNotIn('context', submitted['body'])
        message = Message.objects.get(type=MessageTypeChoice.CHRONELLE_INVITE)
        self.assertEqual(message.pk, message_id)
        self.assertTrue(message.is_visible_to(self.other))
        self.assertEqual(message.jsonl()['payload']['calendar_invitation']['title'], 'Coffee')
        self.assertNotIn(invitation, str(message.jsonl()['payload']))
        self.assertEqual(message.sync_events.filter(type=MessageEventTypeChoice.CREATED).count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(user=self.other, payload__message_id=message.pk).count(), 1)

    @patch('User.chronelle_friend_invitation.check_user_text')
    @patch('User.chronelle_friend_invitation.remote')
    def test_acceptance_updates_invitation_and_sends_one_system_response(self, remote, _):
        self.check_response(remote, 'accept', 'accepted')

    @patch('User.chronelle_friend_invitation.check_user_text')
    @patch('User.chronelle_friend_invitation.remote')
    def test_decline_updates_invitation_and_sends_one_system_response(self, remote, _):
        self.check_response(remote, 'decline', 'declined')

    def check_response(self, remote, action, status):
        self.make_friends()
        self.bound()
        self.bound(self.other)
        remote.return_value = [{'id': 7, 'name': 'Personal'}]
        context = self.call(path=self.path_for_friend(options=True)).json()['body']['context']
        invitation = str(uuid4())
        remote.return_value = {'id': invitation}
        created = self.call(self.draft(context), self.path_for_friend()).json()['body']
        message = Message.objects.get(pk=created['message_id'])
        path = f'/users/chronelle/invitations/{message.pk}'
        command = {'action': action, 'proposal_version': 2}
        if action == 'accept':
            command['group_id'] = 8
        response = {**command, 'request_key': str(uuid4())}
        self.assertEqual(self.call(response, path).status_code, 403)

        outsider = User.create(self.space, 'Other user', verified=True)
        self.headers['HTTP_AUTHORIZATION'] = 'Bearer ' + auth.get_login_token(outsider)['auth']
        self.assertEqual(self.call(path=path).status_code, 404)

        self.headers['HTTP_AUTHORIZATION'] = 'Bearer ' + auth.get_login_token(self.other)['auth']
        result = {
            'title': 'Coffee', 'start': '2026-12-01T10:00:00+08:00', 'end': '2026-12-01T10:30:00+08:00',
            'timezone': 'Asia/Shanghai', 'location': 'Coffee shop', 'status': 'pending', 'proposal_version': 2,
            'can_respond': True, 'participants': [{'status': 'pending', 'share': 'private'}],
        }
        remote.side_effect = [result, [{'id': 8, 'name': 'Home'}]]
        detail = self.call(path=path).json()['body']
        self.assertTrue(detail['can_respond'])
        self.assertEqual(detail['groups'], [{'id': 8, 'name': 'Home'}])
        self.assertNotIn('private', str(detail))

        remote.side_effect = None
        remote.return_value = {**result, 'can_respond': False, 'participants': [{'status': status}]}
        for _attempt in range(2):
            self.assertEqual(self.call(response, path).json()['body']['status'], status)
        self.assertEqual(remote.call_args.args[1], f'/api/oauth/calendar/respond/{invitation}/')
        self.assertEqual(remote.call_args.kwargs['key'], f"frienden-chat-response-{response['request_key']}")
        self.assertEqual(remote.call_args.kwargs['body'], command)
        message.refresh_from_db()
        self.assertEqual(message.jsonl()['payload']['calendar_invitation']['status'], status)
        self.assertEqual(message.sync_events.filter(type=MessageEventTypeChoice.UPDATED).count(), 1)
        reply = Message.objects.get(chat=message.chat, user=self.other, type=MessageTypeChoice.SYSTEM)
        self.assertTrue(MessageEvent.visible_for_user(self.user).filter(message=reply).exists())
        self.assertFalse(MessageEvent.visible_for_user(outsider).filter(message=reply).exists())
        card = reply.jsonl()['payload']
        self.assertEqual((card['event'], card['target_message_id'], card['invitation_kind'], card['invitation_outcome']),
                         ('invitation_response', message.pk, 'calendar', status))
        self.assertEqual(reply.sync_events.filter(type=MessageEventTypeChoice.CREATED).count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(user=self.user, payload__message_id=reply.pk).count(), 1)
        self.assertEqual(self.call(path=f'/users/chronelle/invitations/{reply.pk}').status_code, 404)

    @patch('User.chronelle_friend_invitation.check_user_text')
    @patch('User.chronelle_friend_invitation.remote')
    def test_rejects_rebound_accounts_invalid_origins_and_supplied_recipients(self, remote, _):
        self.make_friends()
        self.bound()
        row, recipient = self.bound(self.other)
        remote.return_value = [{'id': 7, 'name': 'Personal'}]
        options = self.call(path=self.path_for_friend(options=True)).json()['body']
        draft = self.draft(options['context'])

        self.headers['HTTP_ORIGIN'] = 'https://untrusted.example'
        self.assertEqual(self.call(draft, self.path_for_friend()).status_code, 403)
        self.headers['HTTP_ORIGIN'] = 'https://frienden.jyonn.space'
        self.assertEqual(self.call({**draft, 'subjects': [str(uuid4())]}, self.path_for_friend()).status_code, 400)

        remote.side_effect = BindingFailure('invitation_recipient_unavailable', 403)
        response = self.call(draft, self.path_for_friend())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['message'], 'invitation_recipient_unavailable')
        remote.reset_mock()
        recipient['binding']['subject'] = str(uuid4())
        store(row, recipient)
        self.assertEqual(self.call(draft, self.path_for_friend()).json()['message'], 'binding_superseded')
        remote.assert_not_called()
