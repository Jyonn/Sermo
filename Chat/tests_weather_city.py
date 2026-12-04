from unittest.mock import patch

from django.test import TestCase

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatReadState, ChatTypeChoice
from Message.models import Message, MessageEvent, MessageEventTypeChoice, MessageTypeChoice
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

    def call(self, user, path=None, *, body=None):
        headers = {'HTTP_AUTHORIZATION': f"Bearer {get_login_token(user)['auth']}"}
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
        self.assertEqual(message['type'], MessageTypeChoice.SYSTEM)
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
