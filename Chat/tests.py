import json
from datetime import datetime, timedelta, timezone as datetime_timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberRoleChoice, ChatMemberStatusChoice, ChatPurposeChoice, ChatReadState, ChatTypeChoice, ChatUserPreference, SubmissionInvite, SubmissionInviteStatusChoice, SubmissionMemberRoleChoice, SubmissionStatusChoice
from Message.models import ForwardBundle, MediaAsset, MediaResource, Message, MessageEvent, MessageTypeChoice, PinnedMessage
from Space.models import Space, SpaceOperator
from Sticker.models import StickerAsset
from User.models import AnonymousPersona, NotificationEvent, User, UserStateEvent, UserStateEventKindChoice
from utils import auth


class SubmissionChatTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(
            name='Submission Space',
            slug='submissions',
            email='admin@example.com',
            group_square_enabled=True,
            submission_enabled=True,
            admin_phone='+8613800000000',
            admin_phone_verified_at=timezone.now(),
        )
        self.official = self.space.ensure_official_user()
        self.author = User.create(self.space, 'Author', verified=True)
        self.operator = User.create(self.space, 'Operator', verified=True)
        SpaceOperator.objects.create(space=self.space, user=self.operator)

    def authorization(self, user):
        return {'HTTP_AUTHORIZATION': f"Bearer {auth.get_login_token(user)['auth']}"}

    def test_submission_is_created_with_first_message_and_isolated_from_chat_list(self):
        response = self.client.post(
            '/chats/submissions/start',
            data=json.dumps({
                'peer_user_id': self.operator.id,
                'title': 'Campus confession',
                'client_draft_id': 'draft-1',
                'client_message_id': 'message-1',
                'type': MessageTypeChoice.TEXT,
                'content': 'Please publish this anonymously.',
                'resource_id': None,
            }),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(response.status_code, 200, response.content)
        chat = Chat.objects.get(id=response.json()['body']['chat']['chat_id'])
        self.assertEqual(chat.purpose, ChatPurposeChoice.SUBMISSION)
        self.assertEqual(Message.objects.filter(chat=chat).count(), 1)

        ordinary = self.client.get('/chats/', **self.authorization(self.author)).json()['body']
        submissions = self.client.get('/chats/?purpose=submission', **self.authorization(self.author)).json()['body']
        reviewer_drafts = self.client.get('/chats/?purpose=submission&role=reviewer', **self.authorization(self.operator)).json()['body']
        self.assertNotIn(chat.id, [item['chat_id'] for item in ordinary])
        self.assertIn(chat.id, [item['chat_id'] for item in submissions])
        self.assertEqual(reviewer_drafts, [])
        self.assertTrue(chat.is_owner(self.operator))

        submitted = self.client.post(
            f'/chats/submissions/submit?chat_id={chat.id}',
            **self.authorization(self.author),
        )
        self.assertEqual(submitted.status_code, 200, submitted.content)
        self.assertEqual(submitted.json()['body']['chat_id'], chat.id)
        self.assertEqual(submitted.json()['body']['submission']['status'], 'review')
        reviewer_rows = self.client.get('/chats/?purpose=submission&role=reviewer', **self.authorization(self.operator)).json()['body']
        self.assertIn(chat.id, [item['chat_id'] for item in reviewer_rows])
        self.assertEqual(reviewer_rows[0]['submission']['status'], 'review')

    def test_submission_list_and_messages_work_when_regular_chat_is_disabled(self):
        chat, _created = Chat.create_submission(
            self.author,
            self.operator,
            'Submission without chat',
            'submission-without-chat',
        )
        self.space.chat_enabled = False
        self.space.save(update_fields=['chat_enabled'])

        listed = self.client.get(
            '/chats/?purpose=submission&role=author',
            **self.authorization(self.author),
        )
        sent = self.client.post(
            f'/messages/?chat_id={chat.id}',
            data=json.dumps({
                'type': MessageTypeChoice.TEXT,
                'content': 'Submission remains available.',
                'client_message_id': 'submission-chat-disabled-message',
                'mention_user_ids': [],
                'resource_id': None,
                'reply_to_message_id': None,
            }),
            content_type='application/json',
            **self.authorization(self.author),
        )

        self.assertEqual(listed.status_code, 200, listed.content)
        self.assertIn(chat.id, [item['chat_id'] for item in listed.json()['body']])
        self.assertEqual(sent.status_code, 200, sent.content)

        ordinary = self.client.get('/chats/', **self.authorization(self.author))
        self.assertEqual(ordinary.status_code, 403, ordinary.content)
        self.assertEqual(ordinary.json()['identifier'], 'SPACE@CHAT_DISABLED')

    def test_operator_can_review_submission_authored_by_space_official(self):
        chat, _ = Chat.create_submission(
            self.official,
            self.operator,
            'Official submission',
            'official-submission',
        )
        Message.create(chat, self.official, MessageTypeChoice.TEXT, 'Official draft')
        chat.submission_record.submit(self.official)

        response = self.client.post(
            f'/chats/submissions/status?chat_id={chat.id}',
            data=json.dumps({'action': 'ready'}),
            content_type='application/json',
            **self.authorization(self.operator),
        )

        self.assertEqual(response.status_code, 200, response.content)
        chat.submission_record.refresh_from_db()
        self.assertEqual(chat.submission_record.status, SubmissionStatusChoice.READY)

    def test_legacy_submission_recipient_can_review_without_active_member_row(self):
        chat, _ = Chat.create_submission(self.official, self.operator, 'Legacy submission', 'legacy-submission')
        Message.create(chat, self.official, MessageTypeChoice.TEXT, 'Legacy draft')
        chat.submission_record.submit(self.official)
        ChatMember.objects.filter(chat=chat, user=self.operator).delete()
        outsider = User.create(self.space, 'Outsider', verified=True)

        forbidden = self.client.post(
            f'/chats/submissions/status?chat_id={chat.id}',
            data=json.dumps({'action': 'ready'}),
            content_type='application/json',
            **self.authorization(outsider),
        )
        self.assertIsNone(forbidden.json()['body'])
        chat.submission_record.refresh_from_db()
        self.assertEqual(chat.submission_record.status, SubmissionStatusChoice.REVIEW)

        response = self.client.post(
            f'/chats/submissions/status?chat_id={chat.id}',
            data=json.dumps({'action': 'ready'}),
            content_type='application/json',
            **self.authorization(self.operator),
        )

        self.assertEqual(response.status_code, 200, response.content)
        chat.submission_record.refresh_from_db()
        self.assertEqual(chat.submission_record.status, SubmissionStatusChoice.READY)

    def test_submission_start_is_idempotent(self):
        payload = {
            'peer_user_id': self.operator.id,
            'title': 'One draft',
            'client_draft_id': 'same-draft',
            'client_message_id': 'same-message',
            'type': MessageTypeChoice.TEXT,
            'content': 'Only once',
            'resource_id': None,
        }
        first = self.client.post('/chats/submissions/start', data=json.dumps(payload), content_type='application/json', **self.authorization(self.author))
        second = self.client.post('/chats/submissions/start', data=json.dumps(payload), content_type='application/json', **self.authorization(self.author))
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.json()['body']['chat']['chat_id'], second.json()['body']['chat']['chat_id'])
        self.assertEqual(Chat.objects.filter(purpose=ChatPurposeChoice.SUBMISSION).count(), 1)
        self.assertEqual(Message.objects.filter(chat_id=first.json()['body']['chat']['chat_id']).count(), 1)

    def test_submission_rounds_hide_current_work_and_release_it_on_transition(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Round trip', 'round-trip')
        submission = chat.submission_record
        ChatReadState.mark_read(chat, self.operator)

        draft = Message.create(chat, self.author, MessageTypeChoice.TEXT, 'draft round')
        self.assertIn(draft.id, Message.visible_for_user(chat, self.author).values_list('id', flat=True))
        self.assertNotIn(draft.id, Message.visible_for_user(chat, self.operator).values_list('id', flat=True))
        self.assertEqual(ChatReadState.unread_count(chat, self.operator), 0)
        baseline = MessageEvent.sync_baseline_for_user(self.operator)['next_after']

        submission.submit(self.author)
        submission.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(submission.current_round, 2)
        self.assertIsNotNone(draft.submission_visible_at)
        self.assertIn(draft.id, Message.visible_for_user(chat, self.operator).values_list('id', flat=True))
        self.assertEqual(ChatReadState.unread_count(chat, self.operator), 1)
        sync = MessageEvent.sync_for_user(self.operator, baseline, 20)
        self.assertTrue(any(event.get('message', {}).get('message_id') == draft.id for event in sync['events']), sync)

        review = Message.create(chat, self.operator, MessageTypeChoice.TEXT, 'review round')
        self.assertNotIn(review.id, Message.visible_for_user(chat, self.author).values_list('id', flat=True))
        self.assertEqual(ChatReadState.unread_count(chat, self.author), 0)
        self.assertIn(draft.id, Message.visible_for_user(chat, self.author).values_list('id', flat=True))
        submission.review(self.operator, 'revision')
        submission.refresh_from_db()
        self.assertEqual(submission.current_round, 3)
        self.assertIn(review.id, Message.visible_for_user(chat, self.author).values_list('id', flat=True))

        revision = Message.create(chat, self.author, MessageTypeChoice.TEXT, 'revision round')
        self.assertNotIn(revision.id, Message.visible_for_user(chat, self.operator).values_list('id', flat=True))
        self.assertIn(draft.id, Message.visible_for_user(chat, self.operator).values_list('id', flat=True))
        self.assertIn(review.id, Message.visible_for_user(chat, self.operator).values_list('id', flat=True))

    def test_submission_invite_uses_private_card_and_consent_reveals_full_history(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Invite review', 'invite-draft')
        old_message = Message.create(chat, self.author, MessageTypeChoice.TEXT, 'Earlier context')
        chat.submission_record.submit(self.author)
        invited = User.create(self.space, 'Invited', verified=True)

        non_friend = self.client.post(
            f'/chats/submissions/invites?chat_id={chat.id}',
            data=json.dumps({'user_id': invited.id, 'role': 'author'}),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(non_friend.json()['identifier'], 'CHAT@TARGET_NOT_FRIEND')
        self.assertFalse(SubmissionInvite.objects.filter(chat=chat, invitee=invited).exists())

        Chat.ensure_direct_friendship(self.author, invited)
        response = self.client.post(
            f'/chats/submissions/invites?chat_id={chat.id}',
            data=json.dumps({'user_id': invited.id, 'role': 'author'}),
            content_type='application/json',
            **self.authorization(self.author),
        )
        self.assertEqual(response.status_code, 200, response.content)
        invitation = SubmissionInvite.objects.get(chat=chat, invitee=invited)
        self.assertEqual(invitation.role, SubmissionMemberRoleChoice.AUTHOR)
        self.assertEqual(invitation.status, SubmissionInviteStatusChoice.PENDING)
        self.assertFalse(ChatMember.objects.filter(chat=chat, user=invited).exists())
        self.assertFalse(chat.has_active_member(invited))
        card = Message.objects.get(type=MessageTypeChoice.SUBMISSION_INVITE)
        self.assertEqual(card.user, self.author)
        self.assertTrue(card.chat.direct)
        self.assertTrue(card.chat.has_active_member(invited))
        card_payload = card.jsonl(request=SimpleNamespace(user=invited))['payload']['invitation']
        self.assertEqual(card_payload['invite_id'], invitation.id)
        self.assertEqual(card_payload['submission']['title'], 'Invite review')
        self.assertTrue(card_payload['can_accept'])

        accepted = self.client.post(
            f'/chats/submissions/invite?invite_id={invitation.id}',
            **self.authorization(invited),
        )
        self.assertEqual(accepted.status_code, 200, accepted.content)
        member = ChatMember.objects.get(chat=chat, user=invited)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, SubmissionInviteStatusChoice.ACCEPTED)
        self.assertTrue(chat.has_active_member(invited))
        self.assertEqual(member.joined_at, chat.created_at)
        self.assertIn(old_message.id, Message.visible_for_user(chat, invited).values_list('id', flat=True))
        reply = Message.objects.get(chat=card.chat, user=invited, type=MessageTypeChoice.SYSTEM)
        payload = reply.jsonl()['payload']
        self.assertEqual((payload['target_message_id'], payload['invitation_outcome']), (card.pk, 'accepted'))
        with self.assertRaises(Exception):
            chat.leave(invited)

    def test_only_originator_can_invite_additional_authors(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Collaborative', 'collaborative-draft')
        coauthor = User.create(self.space, 'Coauthor', verified=True)
        second_reviewer = User.create(self.space, 'Second reviewer', verified=True)
        SpaceOperator.objects.create(space=self.space, user=second_reviewer)

        Chat.ensure_direct_friendship(self.author, coauthor)
        author_invite, _card = chat.invite_submission_member(self.author, coauthor, SubmissionMemberRoleChoice.AUTHOR)
        reviewer_invite, _ = chat.invite_submission_member(
            self.operator, second_reviewer, SubmissionMemberRoleChoice.REVIEWER,
        )
        with self.assertRaises(Exception):
            chat.invite_submission_member(self.operator, coauthor, SubmissionMemberRoleChoice.AUTHOR)
        with self.assertRaises(Exception):
            chat.invite_submission_member(self.author, second_reviewer, SubmissionMemberRoleChoice.REVIEWER)

        author_invite.accept(coauthor)
        reviewer_invite.accept(second_reviewer)
        author_invite.refresh_from_db()
        self.assertEqual(author_invite.role, SubmissionMemberRoleChoice.AUTHOR)

        Message.create(chat, coauthor, MessageTypeChoice.TEXT, 'Shared draft')
        with self.assertRaises(Exception):
            chat.submission_record.submit(coauthor)
        chat.submission_record.submit(self.author)
        Message.create(chat, self.operator, MessageTypeChoice.TEXT, 'Reviewed together')
        chat.submission_record.review(self.operator, 'revision')

        payload = chat.submission_record.jsonl()
        self.assertEqual({user['user_id'] for user in payload['authors']}, {self.author.id, coauthor.id})
        self.assertEqual({user['user_id'] for user in payload['reviewers']}, {self.operator.id, second_reviewer.id})
        author_rows = Chat.get_user_chats(coauthor, purpose=ChatPurposeChoice.SUBMISSION, submission_role='author')
        self.assertIn(chat, author_rows)

    def test_only_original_author_can_permanently_delete_submission(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Delete me', 'delete-draft')
        Message.create(chat, self.author, MessageTypeChoice.TEXT, 'Private draft')

        denied = self.client.delete(
            f'/chats/submissions/delete?chat_id={chat.id}',
            **self.authorization(self.operator),
        )
        self.assertEqual(denied.json()['identifier'], 'CHAT@FORBIDDEN')
        self.assertTrue(Chat.objects.filter(id=chat.id).exists())

        deleted = self.client.delete(
            f'/chats/submissions/delete?chat_id={chat.id}',
            **self.authorization(self.author),
        )
        self.assertEqual(deleted.status_code, 200, deleted.content)
        self.assertFalse(Chat.objects.filter(id=chat.id).exists())
        self.assertFalse(Message.objects.filter(chat_id=chat.id).exists())

    def test_invited_author_can_send_but_cannot_manage_submission(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Limited coauthor', 'limited-coauthor-draft')
        coauthor = User.create(self.space, 'Limited coauthor', verified=True)
        next_author = User.create(self.space, 'Next author', verified=True)
        Chat.ensure_direct_friendship(self.author, coauthor)
        Chat.ensure_direct_friendship(coauthor, next_author)
        invitation, _card = chat.invite_submission_member(self.author, coauthor, SubmissionMemberRoleChoice.AUTHOR)
        invitation.accept(coauthor)

        message = Message.create(chat, coauthor, MessageTypeChoice.TEXT, 'I can contribute to the draft')
        self.assertEqual(message.user_id, coauthor.id)
        self.assertTrue(chat.submission_record.can_send(coauthor))

        with self.assertRaises(Exception):
            chat.submission_record.submit(coauthor)
        with self.assertRaises(Exception):
            chat.submission_record.withdraw(coauthor)
        with self.assertRaises(Exception):
            chat.invite_submission_member(coauthor, next_author, SubmissionMemberRoleChoice.AUTHOR)

    def test_operator_can_be_invited_as_author_but_cannot_invite_members(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Choose one role', 'dual-role-draft')
        invited = User.create(self.space, 'Dual role operator', verified=True)
        SpaceOperator.objects.create(space=self.space, user=invited)

        Chat.ensure_direct_friendship(self.author, invited)
        author_invite, _ = chat.invite_submission_member(self.author, invited, SubmissionMemberRoleChoice.AUTHOR)
        author_invite.accept(invited)
        self.assertEqual(ChatMember.objects.get(chat=chat, user=invited).submission_role, SubmissionMemberRoleChoice.AUTHOR)
        with self.assertRaises(Exception):
            chat.invite_submission_member(invited, self.author, SubmissionMemberRoleChoice.AUTHOR)

    def test_submission_invite_expires_after_seven_days(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Expiring invite', 'expiring-invite-draft')
        invited = User.create(self.space, 'Late invitee', verified=True)
        Chat.ensure_direct_friendship(self.author, invited)
        invitation, _ = chat.invite_submission_member(self.author, invited, SubmissionMemberRoleChoice.AUTHOR)
        invitation.expires_at = timezone.now() - timedelta(seconds=1)
        invitation.save(update_fields=['expires_at'])

        response = self.client.post(
            f'/chats/submissions/invite?invite_id={invitation.id}',
            **self.authorization(invited),
        )
        self.assertEqual(response.json()['identifier'], 'CHAT@SUBMISSION_INVITE_EXPIRED')
        self.assertFalse(ChatMember.objects.filter(chat=chat, user=invited).exists())

    def test_submission_workflow_enforces_sending_and_draft_recall(self):
        chat, _ = Chat.create_submission(self.author, self.operator, 'Workflow', 'workflow-draft')
        draft_message = Message.create(chat, self.author, MessageTypeChoice.TEXT, 'Editable draft')
        delete = self.client.delete(
            f'/messages/?message_id={draft_message.id}&scope=everyone',
            **self.authorization(self.author),
        )
        self.assertEqual(delete.status_code, 200, delete.content)
        final_draft = Message.create(chat, self.author, MessageTypeChoice.TEXT, 'Final draft')
        submission = chat.submission_record
        submission.submit(self.author)
        self.assertEqual(submission.status, SubmissionStatusChoice.REVIEW)
        historical_recall = self.client.delete(
            f'/messages/?message_id={final_draft.id}&scope=everyone',
            **self.authorization(self.author),
        )
        self.assertEqual(historical_recall.json()['identifier'], 'MESSAGE@RECALL_WINDOW_EXPIRED')
        with self.assertRaises(Exception):
            Message.create(chat, self.author, MessageTypeChoice.TEXT, 'Locked author message')
        reviewer_draft = Message.create(chat, self.operator, MessageTypeChoice.TEXT, 'Reviewer draft')
        reviewer_recall = self.client.delete(
            f'/messages/?message_id={reviewer_draft.id}&scope=everyone',
            **self.authorization(self.operator),
        )
        self.assertEqual(reviewer_recall.status_code, 200, reviewer_recall.content)
        Message.create(chat, self.operator, MessageTypeChoice.TEXT, 'Please revise')
        revision = self.client.post(
            f'/chats/submissions/status?chat_id={chat.id}',
            data=json.dumps({'action': 'revision'}),
            content_type='application/json',
            **self.authorization(self.operator),
        )
        self.assertEqual(revision.status_code, 200, revision.content)
        self.assertEqual(revision.json()['body']['submission']['status'], 'revision')
        submission.refresh_from_db()
        review_chat = Chat.get_or_create_direct(self.official, self.author)
        revision_notice = Message.objects.filter(chat=review_chat, type=MessageTypeChoice.OFFICIAL_NOTICE).latest('id')
        self.assertEqual(revision_notice._parse_payload(revision_notice.content)['event'], 'submission_revision')
        self.assertEqual(revision_notice.user_id, self.official.id)
        self.assertEqual(revision_notice._parse_payload(revision_notice.content)['actor_user_id'], self.operator.id)
        self.assertIn('Workflow', revision_notice.system_message_text(self.author))
        self.assertNotIn(self.operator.name, revision_notice.system_message_text(self.author))
        Message.create(chat, self.author, MessageTypeChoice.TEXT, 'Revision')
        submission.submit(self.author)
        submission.review(self.operator, 'ready')
        ready_notice = Message.objects.filter(chat=review_chat, type=MessageTypeChoice.OFFICIAL_NOTICE).latest('id')
        self.assertEqual(ready_notice._parse_payload(ready_notice.content)['event'], 'submission_ready')
        with self.assertRaises(Exception):
            Message.create(chat, self.operator, MessageTypeChoice.TEXT, 'Locked reviewer message')

    def test_author_can_withdraw_until_submission_is_published(self):
        statuses = (
            SubmissionStatusChoice.DRAFT,
            SubmissionStatusChoice.REVIEW,
            SubmissionStatusChoice.REVISION,
            SubmissionStatusChoice.READY,
        )
        for index, status in enumerate(statuses):
            chat, _ = Chat.create_submission(self.author, self.operator, f'Withdraw {index}', f'withdraw-{index}')
            submission = chat.submission_record
            submission.status = status
            submission.save(update_fields=['status'])
            response = self.client.post(
                f'/chats/submissions/withdraw?chat_id={chat.id}',
                **self.authorization(self.author),
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['body']['submission']['status'], 'withdrawn')

        published_chat, _ = Chat.create_submission(self.author, self.operator, 'Published', 'withdraw-published')
        type(published_chat.submission_record).objects.filter(pk=published_chat.submission_record.pk).update(
            status=SubmissionStatusChoice.PUBLISHED,
        )
        rejected = self.client.post(
            f'/chats/submissions/withdraw?chat_id={published_chat.id}',
            **self.authorization(self.author),
        )
        self.assertEqual(rejected.json()['identifier'], 'CHAT@SUBMISSION_TRANSITION_FORBIDDEN')
        self.assertIsNone(rejected.json()['body'])

        foreign_chat, _ = Chat.create_submission(self.author, self.operator, 'Foreign', 'withdraw-foreign')
        foreign = self.client.post(
            f'/chats/submissions/withdraw?chat_id={foreign_chat.id}',
            **self.authorization(self.operator),
        )
        self.assertEqual(foreign.json()['identifier'], 'CHAT@SUBMISSION_TRANSITION_FORBIDDEN')
        self.assertIsNone(foreign.json()['body'])


class ChatNotificationPreferenceTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='Mute Test', slug='mute-test', email='admin@example.com')
        self.sender = User.create(self.space, 'Sender', verified=True)
        self.recipient = User.create(self.space, 'Recipient', verified=True)
        self.chat = Chat.objects.create(
            space=self.space,
            chat_type=ChatTypeChoice.GROUP,
            title='Muted group',
            created_by=self.sender,
        )
        ChatMember.objects.create(
            chat=self.chat,
            user=self.sender,
            role=ChatMemberRoleChoice.OWNER,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )
        ChatMember.objects.create(
            chat=self.chat,
            user=self.recipient,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )

    def authorization(self, user):
        return {'HTTP_AUTHORIZATION': f"Bearer {auth.get_login_token(user)['auth']}"}

    def test_anonymous_group_message_keeps_ownership_and_masks_author(self):
        from User.oauth_chat import serialize_message

        request_body = dict(type=MessageTypeChoice.TEXT, content='A quiet idea', anonymous=1,
                            client_message_id='sender-private-key')
        url = f'/messages/?chat_id={self.chat.id}'
        sent = self.client.post(url, data=request_body, content_type='application/json', **self.authorization(self.sender))
        self.assertEqual(sent.status_code, 200, sent.content)
        sent_message = sent.json()['body']
        self.assertTrue(sent_message['is_mine'])
        self.assertEqual(sent_message['client_message_id'], 'sender-private-key')
        self.assertEqual(sent_message['user']['user_id'], 0)
        self.assertTrue(sent_message['user']['anonymous'])

        message = Message.objects.get(pk=sent_message['message_id'])
        self.assertEqual(message.user, self.sender)
        self.assertEqual(list(message.appearance), ['anonymous_persona'])
        repeated = self.client.post(url, data=request_body, content_type='application/json', **self.authorization(self.sender))
        self.assertEqual(repeated.json()['body']['message_id'], message.id)
        visible = self.client.get(f'{url}&limit=10', **self.authorization(self.recipient))
        self.assertEqual(visible.status_code, 200, visible.content)
        visible_message = next(row for row in visible.json()['body'] if row['message_id'] == message.id)
        self.assertFalse(visible_message['is_mine'])
        self.assertIsNone(visible_message['client_message_id'])
        self.assertEqual(visible_message['user'], sent_message['user'])

        request = SimpleNamespace(user=self.recipient)
        reply = Message.create(self.chat, self.recipient, MessageTypeChoice.TEXT, 'Agreed', reply_to=message)
        self.assertEqual(reply.jsonl(request=request)['reply_to']['user'], visible_message['user'])
        bundle = ForwardBundle.create_from_messages([message], self.recipient, request=request)
        self.assertEqual(bundle.items.get().author, visible_message['user'])
        self.assertEqual(serialize_message(message, self.recipient)['user'], visible_message['user'])
        sync = MessageEvent.sync_for_user(self.recipient, after=0, limit=50, request=request)
        event_message = next(row['message'] for row in sync['events'] if row['message_id'] == message.id)
        self.assertEqual(event_message['user'], visible_message['user'])

        event = NotificationEvent.objects.get(user=self.recipient, payload__message_id=message.id)
        self.assertIsNone(event.actor_id)
        self.assertTrue(event.json()['actor']['anonymous'])
        self.assertNotIn(self.sender.name, ' '.join(event.render_delivery_message()))

        recalled = self.client.delete(f'/messages/?message_id={message.id}&scope=everyone', **self.authorization(self.sender))
        self.assertEqual(recalled.status_code, 200, recalled.content)
        message.refresh_from_db()
        self.assertTrue(message.is_deleted)
        self.assertFalse(Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM).exists())

    def test_anonymous_group_message_keeps_media_and_locations_under_the_same_identity(self):
        lease = self.client.post('/users/me/anonymous-identity', {'chat_id': self.chat.id}, content_type='application/json',
                                 **self.authorization(self.sender)).json()['body']
        media = {}
        for name, kind in [('camera.jpg', MediaAsset.KIND_IMAGE), ('notes.pdf', MediaAsset.KIND_FILE)]:
            asset = MediaAsset.objects.create(source_key=name, source_uri=f'https://example.test/{name}',
                                             kind=kind, status=MediaAsset.STATUS_READY, file_size=1024)
            media[kind] = MediaResource.acquire(self.sender, asset, kind, name)
        sticker = StickerAsset.objects.create(content_hash='a' * 64, storage_key='test-sticker.png', pixel_width=80, pixel_height=80)
        requests = [
            (MessageTypeChoice.STICKER, json.dumps({'asset_id': sticker.pk}), None, 'sticker'),
            (MessageTypeChoice.IMAGE, '', media[MediaAsset.KIND_IMAGE].pk, 'image'),
            (MessageTypeChoice.LOCATION, json.dumps({'latitude': 30, 'longitude': 120, 'address': 'Test park'}), None, 'location'),
            (MessageTypeChoice.FILE, '', media[MediaAsset.KIND_FILE].pk, 'file'),
        ]
        url = f'/messages/?chat_id={self.chat.id}'
        message_ids = []
        with patch.object(User, 'require_capability') as require:
            for kind, content, resource_id, payload_kind in requests:
                with self.subTest(kind=kind):
                    response = self.client.post(
                        url, dict(type=kind, content=content, resource_id=resource_id, anonymous=1, anonymous_token=lease['token']),
                        content_type='application/json', **self.authorization(self.sender),
                    )
                    self.assertEqual(response.status_code, 200, response.content)
                    row = response.json()['body']
                    message_ids.append(row['message_id'])
                    self.assertEqual(row['payload']['kind'], payload_kind)
                    self.assertEqual(row['user']['anonymous_persona'], lease['persona'])
                    self.assertEqual(row['user']['user_id'], 0)
                    self.assertTrue(row['is_mine'])
                    self.assertNotIn('source_user', row['payload'])
            for capability in ('image', 'file', 'sticker', 'location'):
                require.assert_any_call(f'chat.message.send.{capability}')
        inbox = self.client.get(url + '&limit=10', **self.authorization(self.recipient)).json()['body']
        self.assertEqual(len(inbox), 4)
        for row in inbox:
            self.assertIn(row['message_id'], message_ids)
            self.assertEqual(row['user']['anonymous_persona'], lease['persona'])
            self.assertFalse(row['is_mine'])
        self.assertEqual(NotificationEvent.objects.filter(user=self.recipient, payload__chat_id=self.chat.id,
                                                          actor__isnull=True, payload__anonymous_actor=True).count(), 4)

    def test_anonymous_group_message_rejects_unsupported_types(self):
        response = self.client.post(
            f'/messages/?chat_id={self.chat.id}',
            data=dict(type=MessageTypeChoice.VIDEO, content='some-video', anonymous=1),
            content_type='application/json',
            **self.authorization(self.sender),
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()['identifier'], 'MESSAGE@ANONYMOUS_GROUP_TEXT_ONLY')

    def test_temporary_personas_are_unique_scoped_and_discardable(self):
        endpoint = '/users/me/anonymous-identity'
        send_url = f'/messages/?chat_id={self.chat.id}'

        def issue(user, **options):
            response = self.client.post(endpoint, {'chat_id': self.chat.id, **options}, content_type='application/json',
                                        **self.authorization(user))
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()['body']

        sender = issue(self.sender)
        recipient = issue(self.recipient)
        self.assertNotEqual(sender['persona']['id'], recipient['persona']['id'])
        self.assertNotEqual(sender['persona']['hue'], recipient['persona']['hue'])
        body = dict(type=MessageTypeChoice.TEXT, content='A message', anonymous=1, anonymous_token=sender['token'])
        stranger_send = self.client.post(send_url, body, content_type='application/json', **self.authorization(self.recipient))
        self.assertEqual(stranger_send.status_code, 403)
        sent = self.client.post(send_url, body, content_type='application/json', **self.authorization(self.sender))
        self.assertEqual(sent.status_code, 200, sent.content)
        author = sent.json()['body']['user']
        self.assertEqual(author['anonymous_persona'], sender['persona'])
        self.assertNotIn(sender['token'], sent.content.decode())
        self.assertEqual(author['user_id'], 0)
        discarded = self.client.delete(endpoint, {'anonymous_token': sender['token']}, content_type='application/json',
                                       **self.authorization(self.sender))
        self.assertEqual(discarded.status_code, 200, discarded.content)
        late = self.client.post(send_url, body, content_type='application/json', **self.authorization(self.sender))
        self.assertEqual(late.status_code, 403)
        AnonymousPersona.objects.filter(user=self.sender, scope='chat', target_id=self.chat.id).update(expires_at=timezone.now())
        restored = issue(self.sender)
        self.assertEqual(restored['persona'], sender['persona'])
        self.assertNotEqual(restored['token'], sender['token'])
        replacement = issue(self.sender, rotate=1)
        self.assertNotIn(replacement['persona']['id'], (sender['persona']['id'], recipient['persona']['id']))
        stale = self.client.post(send_url, {**body, 'anonymous_token': restored['token']}, content_type='application/json',
                                 **self.authorization(self.sender))
        self.assertEqual(stale.status_code, 403)
        self.assertEqual(issue(self.sender)['persona'], replacement['persona'])
        self.assertEqual(Message.objects.get(pk=sent.json()['body']['message_id']).appearance['anonymous_persona'], sender['persona'])

    def test_muted_group_suppresses_external_notification_but_keeps_unread(self):
        preference_response = self.client.post(
            f'/chats/preference?chat_id={self.chat.id}',
            data=json.dumps({'notifications_muted': 1}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertEqual(preference_response.status_code, 200, preference_response.content)
        self.assertTrue(preference_response.json()['body']['notifications_muted'])

        message = Message.create(self.chat, self.sender, MessageTypeChoice.TEXT, 'still delivered')
        events = NotificationEvent.emit_message_notifications(message, actor=self.sender, enqueue=False)
        self.assertFalse(any(event.user_id == self.recipient.id for event in events))

        chat_list = self.client.get('/chats/', **self.authorization(self.recipient))
        self.assertEqual(chat_list.status_code, 200, chat_list.content)
        payload = next(item for item in chat_list.json()['body'] if item['chat_id'] == self.chat.id)
        self.assertEqual(payload['unread_count'], 1)
        self.assertTrue(payload['notifications_muted'])
        self.assertFalse(payload['unread_badge_muted'])
        self.assertEqual(payload['last_message']['content'], 'still delivered')

    def test_weak_unread_keeps_count_but_marks_badge_as_muted(self):
        ChatUserPreference.update(self.chat, self.recipient, unread_badge_muted=True)
        Message.create(self.chat, self.sender, MessageTypeChoice.TEXT, 'quiet unread')

        chat_list = self.client.get('/chats/', **self.authorization(self.recipient))
        payload = next(item for item in chat_list.json()['body'] if item['chat_id'] == self.chat.id)

        self.assertEqual(payload['unread_count'], 1)
        self.assertTrue(payload['notifications_muted'])
        self.assertTrue(payload['unread_badge_muted'])

    def test_unmuted_group_keeps_normal_notification_behavior(self):
        message = Message.create(self.chat, self.sender, MessageTypeChoice.TEXT, 'notify me')
        events = NotificationEvent.emit_message_notifications(message, actor=self.sender, enqueue=False)
        self.assertTrue(any(event.user_id == self.recipient.id for event in events))
        self.assertFalse(ChatUserPreference.ensure(self.chat, self.recipient).notifications_muted)

    def test_owner_sets_system_group_background_and_member_can_override_it(self):
        with patch('User.models.User.require_capability', return_value=None):
            background_response = self.client.post(
                f'/chats/group/background?chat_id={self.chat.id}',
                data=json.dumps({'background_theme': 'paper'}),
                content_type='application/json',
                **self.authorization(self.sender),
            )
        self.assertEqual(background_response.status_code, 200, background_response.content)
        self.assertEqual(background_response.json()['body']['group_background_theme'], 'paper')

        preference_response = self.client.post(
            f'/chats/preference?chat_id={self.chat.id}',
            data=json.dumps({'use_personal_background': 1}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertEqual(preference_response.status_code, 200, preference_response.content)
        self.assertTrue(preference_response.json()['body']['use_personal_background'])

        chat_list = self.client.get('/chats/', **self.authorization(self.recipient)).json()['body']
        payload = next(item for item in chat_list if item['chat_id'] == self.chat.id)
        self.assertEqual(payload['group_background_theme'], 'paper')
        self.assertTrue(payload['use_personal_background'])

    def test_group_background_rejects_personal_styles_and_non_owner_updates(self):
        for theme in ('custom', 'weather-dunhuang', 'weather-persian', 'weather-mosaic'):
            with self.subTest(theme=theme):
                personal = self.client.post(
                    f'/chats/group/background?chat_id={self.chat.id}',
                    data=json.dumps({'background_theme': theme}),
                    content_type='application/json',
                    **self.authorization(self.sender),
                )
                self.assertIsNone(personal.json()['body'])

        non_owner = self.client.post(
            f'/chats/group/background?chat_id={self.chat.id}',
            data=json.dumps({'background_theme': 'paper'}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertIsNone(non_owner.json()['body'])
        self.chat.refresh_from_db()
        self.assertEqual(self.chat.group_background_theme, '')

    def test_group_background_is_unset_by_default(self):
        self.chat.refresh_from_db()
        self.assertEqual(self.chat.group_background_theme, '')
        chat_list = self.client.get('/chats/', **self.authorization(self.recipient)).json()['body']
        payload = next(item for item in chat_list if item['chat_id'] == self.chat.id)
        self.assertEqual(payload['group_background_theme'], '')

    def test_owner_can_unset_group_background(self):
        self.chat.group_background_theme = 'paper'
        self.chat.save(update_fields=['group_background_theme'])

        response = self.client.post(
            f'/chats/group/background?chat_id={self.chat.id}',
            data=json.dumps({'background_theme': ''}),
            content_type='application/json',
            **self.authorization(self.sender),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['body']['group_background_theme'], '')
        self.chat.refresh_from_db()
        self.assertEqual(self.chat.group_background_theme, '')

    def test_owner_can_mute_and_unmute_group_member_with_system_messages(self):
        muted = self.client.post(
            f'/chats/group/mutes?chat_id={self.chat.id}',
            data=json.dumps({'user_id': self.recipient.id, 'duration': '10m'}),
            content_type='application/json',
            **self.authorization(self.sender),
        )
        self.assertEqual(muted.status_code, 200, muted.content)
        member = ChatMember.objects.get(chat=self.chat, user=self.recipient)
        self.assertTrue(member.mute_payload()['active'])
        self.assertFalse(member.mute_payload()['permanent'])

        blocked = self.client.post(
            f'/messages/?chat_id={self.chat.id}',
            data=json.dumps({'type': MessageTypeChoice.TEXT, 'content': 'blocked'}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertEqual(blocked.json()['identifier'], 'MESSAGE@CHAT_MUTED')

        unmuted = self.client.delete(
            f'/chats/group/mutes?chat_id={self.chat.id}&user_id={self.recipient.id}',
            **self.authorization(self.sender),
        )
        self.assertEqual(unmuted.status_code, 200, unmuted.content)
        sent = self.client.post(
            f'/messages/?chat_id={self.chat.id}',
            data=json.dumps({'type': MessageTypeChoice.TEXT, 'content': 'allowed'}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertEqual(sent.status_code, 200, sent.content)
        events = [json.loads(value)['event'] for value in Message.objects.filter(
            chat=self.chat,
            type=MessageTypeChoice.SYSTEM,
        ).order_by('id').values_list('content', flat=True)]
        self.assertEqual(events, ['group_member_muted', 'group_member_unmuted'])

    def test_expired_group_mute_allows_sending_and_member_cannot_mute(self):
        member = ChatMember.objects.get(chat=self.chat, user=self.recipient)
        member.chat_muted_until = timezone.now() - timedelta(seconds=1)
        member.save(update_fields=['chat_muted_until'])
        sent = self.client.post(
            f'/messages/?chat_id={self.chat.id}',
            data=json.dumps({'type': MessageTypeChoice.TEXT, 'content': 'after expiry'}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertEqual(sent.status_code, 200, sent.content)

        forbidden = self.client.post(
            f'/chats/group/mutes?chat_id={self.chat.id}',
            data=json.dumps({'user_id': self.sender.id, 'duration': '2m'}),
            content_type='application/json',
            **self.authorization(self.recipient),
        )
        self.assertEqual(forbidden.json()['identifier'], 'CHAT@FORBIDDEN')

    def test_operator_in_group_can_mute_regular_member(self):
        operator = User.create(self.space, 'Operator', verified=True)
        SpaceOperator.objects.create(space=self.space, user=operator)
        ChatMember.objects.create(
            chat=self.chat,
            user=operator,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )
        response = self.client.post(
            f'/chats/group/mutes?chat_id={self.chat.id}',
            data=json.dumps({'user_id': self.recipient.id, 'duration': 'permanent'}),
            content_type='application/json',
            **self.authorization(operator),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(ChatMember.objects.get(chat=self.chat, user=self.recipient).mute_payload()['permanent'])

        protected_owner = self.client.post(
            f'/chats/group/mutes?chat_id={self.chat.id}',
            data=json.dumps({'user_id': self.sender.id, 'duration': '10s'}),
            content_type='application/json',
            **self.authorization(operator),
        )
        self.assertEqual(protected_owner.json()['identifier'], 'CHAT@FORBIDDEN')

    def test_operator_cannot_mute_operator_but_official_can(self):
        first_operator = User.create(self.space, 'First Operator', verified=True)
        second_operator = User.create(self.space, 'Second Operator', verified=True)
        official = self.space.ensure_official_user()
        SpaceOperator.objects.create(space=self.space, user=first_operator)
        SpaceOperator.objects.create(space=self.space, user=second_operator)
        for user in (first_operator, second_operator, official):
            ChatMember.objects.create(
                chat=self.chat, user=user, status=ChatMemberStatusChoice.ACTIVE,
                joined_at=timezone.now(),
            )

        denied = self.client.post(
            f'/chats/group/mutes?chat_id={self.chat.id}',
            data=json.dumps({'user_id': second_operator.id, 'duration': '10m'}),
            content_type='application/json',
            **self.authorization(first_operator),
        )
        self.assertEqual(denied.json()['identifier'], 'CHAT@FORBIDDEN')

        allowed = self.client.post(
            f'/chats/group/mutes?chat_id={self.chat.id}',
            data=json.dumps({'user_id': second_operator.id, 'duration': '10m'}),
            content_type='application/json',
            **self.authorization(official),
        )
        self.assertEqual(allowed.status_code, 200, allowed.content)
        self.assertTrue(ChatMember.objects.get(chat=self.chat, user=second_operator).mute_payload()['active'])

    def test_removed_member_and_remaining_members_receive_chat_state_event(self):
        UserStateEvent.objects.all().delete()

        self.chat.remove_member(self.sender, self.recipient)

        self.assertTrue(UserStateEvent.objects.filter(
            user=self.sender,
            kind=UserStateEventKindChoice.CHATS_CHANGED,
            resource_id=self.chat.id,
        ).exists())
        self.assertTrue(UserStateEvent.objects.filter(
            user=self.recipient,
            kind=UserStateEventKindChoice.CHATS_CHANGED,
            resource_id=self.chat.id,
        ).exists())

    def test_group_rename_creates_attributed_system_message_once(self):
        with patch.object(self.sender, 'require_capability'):
            self.chat.rename(self.sender, 'A clearer name')
            self.chat.rename(self.sender, 'A clearer name')

        messages = Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM)
        self.assertEqual(messages.count(), 1)
        message = messages.get()
        self.assertEqual(message.user_id, self.sender.id)
        self.assertEqual(message._payload_for_type()['event'], 'group_renamed')
        self.assertEqual(message._payload_for_type()['old_title'], 'Muted group')
        self.assertEqual(message._payload_for_type()['new_title'], 'A clearer name')

    def test_user_message_factory_rejects_system_message(self):
        with self.assertRaises(Exception) as raised:
            Message.create(self.chat, self.sender, MessageTypeChoice.SYSTEM, 'forged')
        self.assertIn('System messages cannot be managed by users', str(raised.exception))
        with self.assertRaises(Exception):
            Message.create(self.chat, self.sender, MessageTypeChoice.SUBMISSION_INVITE, '{"invitation_id":1}')

        with self.assertRaises(Exception):
            Message.create(self.chat, self.sender, MessageTypeChoice.OFFICIAL_NOTICE, 'forged')
        with self.assertRaises(Exception):
            Message.create_official_notice(self.recipient, self.sender, 'operator_assigned')

    def test_official_notice_is_notifiable_unread_and_used_as_chat_preview(self):
        SpaceOperator.objects.create(space=self.space, user=self.sender)
        notice_chat = Chat.get_or_create_direct(self.space.ensure_official_user(), self.recipient)
        unread_before = ChatReadState.unread_count(notice_chat, self.recipient)

        notice = Message.create_official_notice(
            self.recipient,
            self.sender,
            'operator_assigned',
        )

        self.assertEqual(notice.chat_id, notice_chat.id)
        self.assertEqual(notice.user_id, self.space.official_user_id)
        self.assertEqual(notice._parse_payload(notice.content)['actor_user_id'], self.sender.id)
        self.assertEqual(ChatReadState.unread_count(notice_chat, self.recipient), unread_before + 1)
        self.assertEqual(notice._payload_for_type()['kind'], 'official_notice')
        self.assertTrue(NotificationEvent.objects.filter(
            user=self.recipient,
            payload__message_id=notice.id,
        ).exists())
        payload = self.client.get('/chats/', **self.authorization(self.recipient)).json()['body']
        chat_payload = next(item for item in payload if item['chat_id'] == notice_chat.id)
        self.assertEqual(chat_payload['last_message']['message_id'], notice.id)

    def test_system_message_is_not_notified_unread_or_used_as_chat_preview(self):
        ordinary = Message.create(self.chat, self.sender, MessageTypeChoice.TEXT, 'visible preview')
        system = Message.create_system(self.chat, self.sender, 'group_renamed', new_title='Quiet rename')

        events = NotificationEvent.emit_message_notifications(system, actor=self.sender, enqueue=False)
        self.assertEqual(events, [])
        self.assertEqual(ChatReadState.unread_count(self.chat, self.recipient), 1)

        chat_list = self.client.get('/chats/', **self.authorization(self.recipient))
        payload = next(item for item in chat_list.json()['body'] if item['chat_id'] == self.chat.id)
        self.assertEqual(payload['last_message']['message_id'], ordinary.id)
        self.assertEqual(payload['last_chat_at'], ordinary.created_at.timestamp())
        self.assertEqual(self.chat.json()['last_message']['message_id'], ordinary.id)

        self.recipient.language = 'zh-CN'
        serialized = system.jsonl(request=SimpleNamespace(user=self.recipient))
        self.assertEqual(serialized['content'], 'Sender 将群名修改为“Quiet rename”')
        self.assertEqual(serialized['payload']['text'], serialized['content'])

    def test_pin_state_changes_create_system_messages_once(self):
        message = Message.create(self.chat, self.sender, MessageTypeChoice.TEXT, 'pin target')

        PinnedMessage.pin(message, self.sender)
        PinnedMessage.pin(message, self.sender)
        PinnedMessage.unpin(message, self.sender)
        PinnedMessage.unpin(message, self.sender)

        events = list(
            Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM)
            .order_by('id')
            .values_list('content', flat=True)
        )
        self.assertEqual(len(events), 2)
        self.assertEqual([json.loads(content)['event'] for content in events], [
            'message_pinned',
            'message_unpinned',
        ])

    def test_locked_message_cannot_be_recalled_until_unlocked(self):
        message = Message.create(self.chat, self.sender, MessageTypeChoice.TEXT, 'keep this')
        PinnedMessage.pin(message, self.sender)

        locked_response = self.client.delete(
            f'/messages/?message_id={message.id}&scope=everyone',
            **self.authorization(self.sender),
        )
        self.assertEqual(locked_response.status_code, 403, locked_response.content)
        self.assertEqual(locked_response.json()['identifier'], 'MESSAGE@MESSAGE_LOCKED')
        message.refresh_from_db()
        self.assertFalse(message.is_deleted)

        PinnedMessage.unpin(message, self.sender)
        unlocked_response = self.client.delete(
            f'/messages/?message_id={message.id}&scope=everyone',
            **self.authorization(self.sender),
        )
        self.assertEqual(unlocked_response.status_code, 200, unlocked_response.content)
        message.refresh_from_db()
        self.assertTrue(message.is_deleted)
        notice = Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM).order_by('-id').first()
        self.assertEqual(notice._payload_for_type()['event'], 'message_recalled')
        self.assertEqual(notice.user_id, self.sender.id)
        self.recipient.language='en'
        self.assertIn('recalled a message',notice.system_message_text(self.recipient))
        self.recipient.language='zh-CN'
        self.assertIn('撤回了一条消息', notice.system_message_text(self.recipient))

    def test_member_departure_creates_system_message_before_leaving(self):
        self.chat.leave(self.recipient)

        message = Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM).get()
        self.assertEqual(message.user_id, self.recipient.id)
        self.assertEqual(message._payload_for_type()['event'], 'member_left')

    def test_batch_member_removal_creates_one_combined_system_message(self):
        another = User.create(self.space, 'Another', verified=True)
        ChatMember.objects.create(
            chat=self.chat,
            user=another,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )

        self.chat.remove_members(self.sender, [self.recipient, another])

        messages = Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM)
        self.assertEqual(messages.count(), 1)
        payload = messages.get()._payload_for_type()
        self.assertEqual(payload['event'], 'members_removed')
        self.assertEqual(payload['member_names'], ['Recipient', 'Another'])

    def test_owner_can_transfer_group_to_active_member(self):
        self.chat.transfer_ownership(self.sender, self.recipient)

        self.assertFalse(self.chat.is_owner(self.sender))
        self.assertTrue(self.chat.is_owner(self.recipient))
        payload = Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM).get()._payload_for_type()
        self.assertEqual(payload['event'], 'ownership_transferred')
        self.assertEqual(payload['new_owner_name'], 'Recipient')

    def test_non_owner_cannot_transfer_group(self):
        with self.assertRaises(Exception):
            self.chat.transfer_ownership(self.recipient, self.sender)

        self.assertTrue(self.chat.is_owner(self.sender))


class GroupMessageVisibilityBoundaryTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='History Boundary', slug='history', email='admin@example.com')
        self.owner = User.create(self.space, 'Owner', verified=True)
        self.new_member = User.create(self.space, 'New Member', verified=True)
        self.chat = Chat.objects.create(
            space=self.space,
            chat_type=ChatTypeChoice.GROUP,
            title='Private history',
            created_by=self.owner,
        )
        ChatMember.objects.create(
            chat=self.chat,
            user=self.owner,
            role=ChatMemberRoleChoice.OWNER,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )
        self.old_message = Message.create(self.chat, self.owner, MessageTypeChoice.TEXT, 'before joining')
        PinnedMessage.objects.create(chat=self.chat, message=self.old_message, pinned_by=self.owner)
        self.membership = ChatMember.objects.create(
            chat=self.chat,
            user=self.new_member,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )
        self.new_message = Message.create(self.chat, self.owner, MessageTypeChoice.TEXT, 'after joining')

    def authorization(self, user):
        return {'HTTP_AUTHORIZATION': f"Bearer {auth.get_login_token(user)['auth']}"}

    def test_history_search_unread_and_pins_start_at_joined_at(self):
        visible_ids = list(Message.visible_for_user(self.chat, self.new_member).values_list('id', flat=True))
        self.assertEqual(visible_ids, [self.new_message.id])
        self.assertEqual(ChatReadState.unread_count(self.chat, self.new_member), 1)

        history = self.client.get(
            f'/messages/?chat_id={self.chat.id}&limit=50',
            **self.authorization(self.new_member),
        )
        self.assertEqual([item['message_id'] for item in history.json()['body']], [self.new_message.id])

        search = self.client.get(
            f'/messages/search?chat_id={self.chat.id}&keyword=before&limit=30',
            **self.authorization(self.new_member),
        )
        self.assertEqual(search.json()['body']['items'], [])

        pins = self.client.get(
            f'/messages/pins?chat_id={self.chat.id}',
            **self.authorization(self.new_member),
        )
        self.assertEqual(pins.json()['body'], [])

    def test_sync_does_not_deliver_pre_join_message_payload(self):
        sync = self.client.get('/messages/sync-v2?after=0&limit=100', **self.authorization(self.new_member))
        events = sync.json()['body']['events']
        old_event = next(event for event in events if event['message_id'] == self.old_message.id)
        new_event = next(event for event in events if event['message_id'] == self.new_message.id)
        self.assertNotIn('message', old_event)
        self.assertEqual(new_event['message']['message_id'], self.new_message.id)

    def test_search_excludes_sticker_messages(self):
        sticker = Message.objects.create(
            chat=self.chat,
            user=self.owner,
            type=MessageTypeChoice.STICKER,
            content='{"kind":"sticker","asset_id":999999}',
        )
        system = Message.objects.create(chat=self.chat, user=self.owner, type=MessageTypeChoice.SYSTEM, content='system activity')

        search = self.client.get(
            f'/messages/search?chat_id={self.chat.id}&limit=30',
            **self.authorization(self.new_member),
        )

        body = search.json()['body']
        message_ids = [item['message_id'] for item in body['items']]
        self.assertIn(self.new_message.id, message_ids)
        self.assertNotIn(sticker.id, message_ids)
        self.assertNotIn(system.id, message_ids)
        self.assertEqual(body['total_count'], 1)

    def test_search_calendar_returns_first_visible_message_for_shanghai_day(self):
        later = Message.create(self.chat, self.owner, MessageTypeChoice.TEXT, 'later that day')
        next_month = Message.create(self.chat, self.owner, MessageTypeChoice.TEXT, 'next month')
        first_time = datetime(2026, 8, 12, 16, 30, tzinfo=datetime_timezone.utc)
        later_time = datetime(2026, 8, 13, 3, 0, tzinfo=datetime_timezone.utc)
        ChatMember.objects.filter(id=self.membership.id).update(
            joined_at=datetime(2026, 1, 1, tzinfo=datetime_timezone.utc),
        )
        Message.objects.filter(id=self.old_message.id).update(
            created_at=datetime(2025, 12, 31, tzinfo=datetime_timezone.utc),
        )
        Message.objects.filter(id=self.new_message.id).update(created_at=first_time)
        Message.objects.filter(id=later.id).update(created_at=later_time)
        Message.objects.filter(id=next_month.id).update(
            created_at=datetime(2026, 8, 31, 16, 30, tzinfo=datetime_timezone.utc),
        )

        response = self.client.get(
            f'/messages/search/calendar?chat_id={self.chat.id}&year=2026&month=8',
            **self.authorization(self.new_member),
        )

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()['body']
        self.assertEqual(body['days'], [
            {'date': '2026-08-13', 'first_message_id': self.new_message.id},
            {'date': '2026-09-01', 'first_message_id': next_month.id},
        ])
        self.assertEqual(body['range'], {
            'earliest_date': '2026-08-13',
            'latest_date': '2026-09-01',
        })
