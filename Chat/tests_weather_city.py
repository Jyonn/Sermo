import json
from unittest.mock import patch

from django.test import RequestFactory, TestCase

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatReadState, ChatTypeChoice
from Chat.weather_city import preferences, save
from Message.models import Message, MessageEvent, MessageEventTypeChoice, MessageTypeChoice, PinnedMessage
from Space.models import Space
from User.models import User
from utils.auth import get_login_token


class ChatWeatherCityTests(TestCase):
    hangzhou = 'CN-CITY-3301'
    california = 'US-CA'
    guangzhou = 'CN-CITY-4401'

    def setUp(self):
        space = Space.objects.create(name='Chat weather', slug='chat-weather', email='weather@example.com')
        self.user = User.create(space=space, name='Requester', language='zh-CN')
        self.peer = User.create(space=space, name='Recipient', language='zh-CN')
        self.outsider = User.create(space=space, name='Outsider')
        User.objects.filter(pk=self.user.pk).update(home_city_id=self.hangzhou)
        User.objects.filter(pk=self.peer.pk).update(home_city_id=self.california)
        Chat.ensure_direct_friendship(self.user, self.peer)
        self.chat = Chat.get_or_create_direct(self.user, self.peer)
        self.route = f'/chats/{self.chat.pk}/weather-city'

    def call(self, user, path=None, *, body=None, accept='application/json; message-kinds=weather-city-request'):
        headers = {'HTTP_AUTHORIZATION': f"Bearer {get_login_token(user)['auth']}"}
        headers['HTTP_ACCEPT'] = accept
        if body is None:
            return self.client.get(path or self.route, **headers)
        return self.client.post(path or self.route, body, content_type='application/json', **headers)

    def send(self):
        result = self.call(self.user, self.route + '/request', body={})
        self.assertEqual(result.status_code, 200, result.content)
        return result.json()['body']['message']

    @patch('Chat.weather_city.city_weather', return_value={'code': 2, 'daylight': True, 'expires_at': 2000000000})
    def test_city_preferences_are_private_per_conversation_and_work_in_groups(self, forecast):
        group = Chat.objects.create(space=self.user.space, created_by=self.user, chat_type=ChatTypeChoice.GROUP)
        ChatMember.objects.create(chat=group, user=self.user, status=ChatMemberStatusChoice.ACTIVE)
        group_route = f'/chats/{group.pk}/weather-city'
        self.assertEqual(self.call(self.user).json()['body']['city']['id'], self.hangzhou)
        forecast.assert_not_called()
        self.assertEqual(self.call(self.user, group_route, body={'source': 'custom', 'city_id': self.guangzhou}).status_code, 200)
        response = self.call(self.user, group_route + '?live=1')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response.json()['body']['city']['id'], self.guangzhou)
        forecast.assert_called_once_with(self.guangzhou)
        self.assertEqual(self.call(self.user).json()['body']['city']['id'], self.hangzhou)
        self.assertEqual(self.call(self.peer).json()['body']['city']['id'], self.california)
        self.assertEqual(self.call(self.outsider).status_code, 404)
        self.assertEqual(self.call(self.user, group_route + '/request', body={}).status_code, 404)
        self.assertEqual(self.call(self.user, group_route, body={'source': 'custom', 'city_id': 'bad-city'}).status_code, 400)
        self.assertEqual(self.call(self.user, group_route, body={'source': 'self'}).json()['body']['city']['id'], self.hangzhou)

    def test_only_recipient_can_answer_once_and_only_requester_gets_shared_city(self):
        message = self.send()
        self.assertEqual(message['type'], MessageTypeChoice.WEATHER_CITY_REQUEST)
        self.assertEqual(message['payload']['kind'], 'weather_city_request')
        self.assertEqual(Message.objects.get(pk=message['message_id']).type, MessageTypeChoice.WEATHER_CITY_REQUEST)
        legacy = self.call(self.user, self.route + '/request', body={}, accept='application/json')
        self.assertIn('Accept', legacy['Vary'])
        legacy_message = legacy.json()['body']['message']
        self.assertEqual(legacy_message['type'], MessageTypeChoice.SYSTEM)
        self.assertEqual(legacy_message['payload']['event'], 'weather_city_request')
        self.assertEqual(message['payload']['weather_city_recipient_id'], self.peer.pk)
        self.assertEqual(message['payload']['weather_city_status'], 'pending')
        self.assertEqual(ChatReadState.unread_count(self.chat, self.peer), 1)
        self.assertEqual(Message.latest_preview_for_user(self.chat, self.peer).pk, message['message_id'])
        self.assertEqual(self.send()['message_id'], message['message_id'])
        self.assertEqual(self.call(self.user).json()['body']['pending_request_id'], message['message_id'])
        route = self.route + f"/request/{message['message_id']}"
        self.assertEqual(self.call(self.user, route, body={'action': 'home'}).status_code, 404)
        self.assertEqual(self.call(self.outsider, route, body={'action': 'home'}).status_code, 404)
        self.assertEqual(self.call(self.peer, route, body={'action': 'location', 'city_id': 'bad'}).status_code, 400)
        self.assertEqual(self.call(self.peer, route, body={'action': 'home', 'city_id': self.hangzhou}).status_code, 409)
        answered = self.call(self.peer, route, body={'action': 'home', 'city_id': self.california})
        self.assertEqual(answered.status_code, 200, answered.content)
        self.assertEqual(answered.json()['body']['message']['payload']['weather_city_status'], 'shared')
        self.assertEqual(answered.json()['body']['message']['payload']['weather_city_name'], '加利福尼亚州')
        receipt = answered.json()['body']['response_message']
        self.assertEqual(receipt['type'], MessageTypeChoice.SYSTEM)
        self.assertEqual(receipt['user']['user_id'], self.peer.pk)
        self.assertEqual(receipt['payload']['target_message_id'], message['message_id'])
        self.assertEqual(receipt['payload']['invitation_outcome'], 'shared')
        self.assertEqual(Message.latest_preview_for_user(self.chat, self.user).pk, receipt['message_id'])
        self.assertEqual(ChatReadState.unread_count(self.chat, self.user), 1)
        self.assertNotIn(self.california, answered.content.decode())
        self.assertEqual(self.call(self.peer, route, body={'action': 'decline'}).status_code, 409)
        report = self.call(self.user).json()['body']
        self.assertEqual((report['source'], report['city']['id'], report['pending_request_id']), ('shared', self.california, None))
        self.assertIsNone(self.call(self.peer).json()['body']['shared_city'])
        self.assertEqual(Message.objects.filter(chat=self.chat, type=MessageTypeChoice.SYSTEM).count(), 1)
        self.assertEqual(MessageEvent.objects.filter(chat=self.chat, type=MessageEventTypeChoice.UPDATED).count(), 1)

    def test_decline_and_a_later_share_preserve_a_manually_changed_city(self):
        message = self.send()
        route = self.route + f"/request/{message['message_id']}"
        self.assertEqual(self.call(self.peer, route, body={'action': 'decline'}).status_code, 200)
        self.assertEqual(self.call(self.peer, route, body={'action': 'home'}).status_code, 409)
        self.assertIsNone(self.call(self.user).json()['body']['shared_city'])
        message = self.send()
        route = self.route + f"/request/{message['message_id']}"
        self.call(self.user, body={'source': 'custom', 'city_id': self.guangzhou})
        self.assertEqual(self.call(self.peer, route, body={'action': 'location', 'city_id': self.hangzhou}).status_code, 200)
        report = self.call(self.user).json()['body']
        self.assertEqual((report['source'], report['city']['id']), ('custom', self.guangzhou))
        self.assertEqual(report['shared_city']['id'], self.hangzhou)
        self.assertEqual(self.call(self.user, body={'source': 'shared'}).json()['body']['city']['id'], self.hangzhou)

    def test_owner_can_recall_request_and_recipient_cannot_respond_after_recall(self):
        message = self.send()
        message_id = message['message_id']
        path = f'/messages/?message_id={message_id}&scope=everyone'
        def recall(user):
            return self.client.delete(path, HTTP_AUTHORIZATION=f"Bearer {get_login_token(user)['auth']}")

        self.assertGreaterEqual(recall(self.peer).status_code, 400)
        self.assertEqual(recall(self.user).status_code, 200)
        self.assertIsNone(self.call(self.user).json()['body']['pending_request_id'])
        self.assertEqual(self.call(self.peer, f'{self.route}/request/{message_id}', body={'action': 'decline'}).status_code, 404)
        self.assertTrue(Message.objects.get(pk=message_id).is_deleted)
        self.assertNotEqual(self.send()['message_id'], message_id)

    def test_legacy_request_supports_pin_unpin_reply_and_local_delete(self):
        message_id = self.send()['message_id']
        message = Message.objects.get(pk=message_id)
        payload = Message._parse_payload(message.content)
        message.type = MessageTypeChoice.SYSTEM
        message.content = json.dumps({'kind': 'system', 'event': 'weather_city_request',
                                      **{key: value for key, value in payload.items() if key != 'kind'}}, separators=(',', ':'))
        message.save(update_fields=['type', 'content'])
        pinned = PinnedMessage.pin(message, self.peer)
        self.assertEqual(pinned.message_id, message_id)
        path = f'/messages/?message_id={message_id}'
        auth = {'HTTP_AUTHORIZATION': f"Bearer {get_login_token(self.user)['auth']}"}
        self.assertGreaterEqual(self.client.delete(path + '&scope=everyone', **auth).status_code, 400)
        PinnedMessage.unpin(message, self.peer)
        reply = Message.objects.create(chat=self.chat, user=self.peer, type=MessageTypeChoice.TEXT, content='Reply', reply_to=message)
        reply_text = reply.jsonl()['reply_to']['content']
        self.assertNotIn('weather_city_request', str(reply_text))
        self.assertEqual(self.client.delete(path + '&scope=me', **auth).status_code, 200)
        self.assertFalse(message.is_visible_to(self.user))
        self.assertTrue(message.is_visible_to(self.peer))
        self.assertEqual(self.call(self.peer, f'{self.route}/request/{message_id}', body={'action': 'decline'}).status_code, 200)

    def test_legacy_city_label_does_not_switch_when_a_new_city_is_shared(self):
        first_id = self.send()['message_id']
        self.call(self.peer, f'{self.route}/request/{first_id}', body={'action': 'location', 'city_id': self.hangzhou})
        first = Message.objects.get(pk=first_id)
        payload = Message._parse_payload(first.content)
        payload.pop('weather_city_id')
        first.content = json.dumps(payload, separators=(',', ':'))
        first.save(update_fields=['content'])
        value = preferences(self.chat, self.user)
        value.pop('shared_request')
        save(self.chat, self.user, value)

        request = RequestFactory().get('/messages/')
        request.user = self.user
        def city_name():
            first.refresh_from_db()
            return first.jsonl(request)['payload']['weather_city_name']
        self.assertEqual(city_name(), '杭州')
        second_id = self.send()['message_id']
        self.call(self.peer, f'{self.route}/request/{second_id}', body={'action': 'location', 'city_id': self.guangzhou})
        self.assertEqual(city_name(), '杭州')
