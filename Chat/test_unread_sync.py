from django.test import TestCase
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatReadState, ChatTypeChoice, ChatUserPreference
from Message.models import Message, MessageEvent, MessageTypeChoice
from Space.models import Space
from User.models import User, UserStateEvent
from Chat.validators import ChatErrors
from utils import auth


class ChatUnreadSyncTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='Unread Test', slug='unread-test', email='admin@example.com')
        self.me = User.create(self.space, 'Me', verified=True)
        self.peer = User.create(self.space, 'Peer', verified=True)
        self.chat = Chat.objects.create(
            space=self.space,
            chat_type=ChatTypeChoice.GROUP,
            title='Unread group',
            created_by=self.me,
        )
        for user in (self.me, self.peer):
            ChatMember.objects.create(
                chat=self.chat,
                user=user,
                status=ChatMemberStatusChoice.ACTIVE,
                joined_at=timezone.now(),
            )

    def test_organizer_scopes_and_uses_explicit_bulk_receipt_cursors(self):
        import json
        headers = dict(HTTP_AUTHORIZATION='Bearer '+auth.get_login_token(self.me)['auth'])

        def change(action, value=None, ids=None, **extra):
            return self.client.post('/chats/organizer',data=json.dumps(dict(
                ids=ids or [self.chat.pk],action=action,value=value,**extra)),content_type='application/json',**headers)

        self.assertIsNone(change('archived',True,ids=[self.chat.pk,99999]).json()['body'])
        self.assertFalse(ChatUserPreference.objects.filter(user=self.me,archived=True).exists())
        self.assertEqual(change('folder','Friends').status_code,200)
        self.assertEqual(change('snoozed_until',60).status_code,200)
        self.assertEqual(ChatUserPreference.silenced().get(user=self.me).folder,'Friends')
        self.assertFalse(ChatUserPreference.silenced().filter(user=self.peer).exists())
        self.assertEqual(change('snoozed_until',0).status_code,200)
        self.assertFalse(ChatUserPreference.silenced().filter(user=self.me).exists())
        first = Message.create(self.chat,self.peer,MessageTypeChoice.TEXT,'first')
        Message.create(self.chat,self.peer,MessageTypeChoice.TEXT,'second')
        self.assertEqual(change('read',through={str(self.chat.pk):first.pk}).json()['body']['items'][0]['unread_count'],1)

    def test_own_messages_never_count_as_unread(self):
        Message.create(self.chat, self.me, MessageTypeChoice.TEXT, 'sent by me')

        self.assertEqual(ChatReadState.unread_count(self.chat, self.me), 0)
        self.assertEqual(ChatReadState.unread_count(self.chat, self.peer), 1)

    def test_read_cursor_stops_at_visible_message_and_cannot_go_backwards(self):
        first = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'one')
        second = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'two')
        third = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, '@Me hi', mention_user_ids=[self.me.pk])
        Message.objects.filter(pk=third.pk).update(created_at=second.created_at)
        for cursor in [second.pk, first.pk, second.pk]:
            state = ChatReadState.mark_read(self.chat, self.me, cursor)
            self.assertEqual(state.last_read_message_id, second.pk)
            self.assertEqual(state.last_read_at, second.created_at)
            self.assertEqual(ChatReadState.unread_count(self.chat, self.me), 1)
            self.assertTrue(ChatReadState.has_unread_mention(self.chat, self.me))
        self.assertEqual(UserStateEvent.objects.filter(user=self.me, kind='chat.read').count(), 1)
        self.assertFalse(UserStateEvent.objects.filter(user=self.peer, kind='chat.read').exists())
        ChatReadState.mark_read(self.chat, self.me, third.pk)
        self.assertEqual(ChatReadState.unread_count(self.chat, self.me), 0)
        self.assertFalse(ChatReadState.has_unread_mention(self.chat, self.me))

    def test_read_cursor_rejects_invisible_or_invalid_anchor(self):
        message = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'private')
        Message.objects.filter(pk=message.pk).update(is_deleted=True)
        for cursor in [0, -1, 2**64, message.pk, message.pk + 1000]:
            with self.assertRaises(type(ChatErrors.FORBIDDEN)):
                ChatReadState.mark_read(self.chat, self.me, cursor)
        self.assertFalse(ChatReadState.objects.filter(chat=self.chat, user=self.me).exists())

    def test_read_endpoint_and_user_scoped_delta_preserve_later_messages(self):
        first = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'first')
        Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'arrived during request')
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + auth.get_login_token(self.me)['auth']}
        response = self.client.post(f'/chats/read?chat_id={self.chat.pk}&through={first.pk}', **headers)
        self.assertEqual(response.status_code, 200, response.content)
        state = response.json()['body']
        self.assertEqual(state['unread_count'], 1)
        self.assertEqual(state['last_read_message_id'], first.pk)
        delta = self.client.get('/users/me/state-events?after=0', **headers).json()['body']
        self.assertEqual(delta['read_states'], [state])
        self.assertTrue(any(event['kind'] == 'chat.read' for event in delta['events']))
        ChatMember.objects.filter(chat=self.chat, user=self.me).delete()
        self.assertFalse(self.client.get('/users/me/state-events?after=0', **headers).json()['body']['read_states'])

    def test_sync_returns_authoritative_read_state_across_devices(self):
        Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'new message')
        first_sync = MessageEvent.sync_for_user(self.me, after=0, limit=50)
        first_state = next(state for state in first_sync['chat_states'] if state['chat_id'] == self.chat.id)

        self.assertEqual(first_state['unread_count'], 1)

        ChatReadState.mark_read(self.chat, self.me)
        second_sync = MessageEvent.sync_for_user(self.me, after=0, limit=50)
        second_state = next(state for state in second_sync['chat_states'] if state['chat_id'] == self.chat.id)

        self.assertEqual(second_state['unread_count'], 0)
        self.assertIsNotNone(second_state['last_read_at'])

    def test_new_device_baseline_skips_history_and_receives_future_events(self):
        historical = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'historical message')

        baseline = MessageEvent.sync_baseline_for_user(self.me)
        initial_sync = MessageEvent.sync_for_user(self.me, after=baseline['next_after'], limit=50)

        self.assertEqual(initial_sync['events'], [])

        future = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'future message')
        future_sync = MessageEvent.sync_for_user(self.me, after=baseline['next_after'], limit=50)

        self.assertNotIn(historical.id, [event['message_id'] for event in future_sync['events']])
        self.assertEqual([event['message_id'] for event in future_sync['events']], [future.id])

    def test_sync_baseline_ignores_events_outside_user_chats(self):
        outsider = User.create(self.space, 'Outsider', verified=True)
        outsider_chat = Chat.objects.create(
            space=self.space,
            chat_type=ChatTypeChoice.GROUP,
            title='Outsider group',
            created_by=outsider,
        )
        ChatMember.objects.create(
            chat=outsider_chat,
            user=outsider,
            status=ChatMemberStatusChoice.ACTIVE,
            joined_at=timezone.now(),
        )
        visible = Message.create(self.chat, self.peer, MessageTypeChoice.TEXT, 'visible')
        Message.create(outsider_chat, outsider, MessageTypeChoice.TEXT, 'hidden')

        baseline = MessageEvent.sync_baseline_for_user(self.me)
        visible_event_id = MessageEvent.objects.get(message=visible).id

        self.assertEqual(baseline['next_after'], visible_event_id)

    def test_mentions_and_weak_badges_are_synchronized_separately(self):
        message = Message.create(
            self.chat,
            self.peer,
            MessageTypeChoice.TEXT,
            '@Me 看这里',
            mention_user_ids=[self.me.id],
        )
        ChatUserPreference.update(self.chat, self.me, unread_badge_muted=True)

        sync = MessageEvent.sync_for_user(self.me, after=0, limit=50)
        state = next(state for state in sync['chat_states'] if state['chat_id'] == self.chat.id)
        message_event = next(event for event in sync['events'] if event['message_id'] == message.id)

        self.assertEqual(state['unread_count'], 1)
        self.assertTrue(state['unread_badge_muted'])
        self.assertTrue(state['has_unread_mention'])
        self.assertTrue(message_event['message']['mentioned_me'])

        ChatReadState.mark_read(self.chat, self.me)
        self.assertFalse(ChatReadState.has_unread_mention(self.chat, self.me))

    def test_structured_mention_token_records_user_and_renders_readable_text(self):
        message = Message.create(
            self.chat,
            self.peer,
            MessageTypeChoice.TEXT,
            f'<@{self.me.id}>不加空格也能识别',
        )

        self.assertEqual(list(message.chat_mentions.values_list('user_id', flat=True)), [self.me.id])
        self.assertEqual(message.preview_text(), '@Me不加空格也能识别')
        self.assertEqual(message.jsonl()['content'], '@Me不加空格也能识别')
