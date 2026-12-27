import datetime
import hashlib
import hmac
import json
from base64 import b32decode
from unittest.mock import patch

from django.test import RequestFactory, TestCase
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone

from Config.models import CI, Config
from PlatformAdmin.models import (
    PlatformAdminEmailCode,
    PlatformAdminEmailReviewRecord,
    PlatformAdminEmailReviewState,
    PlatformAdminSecurity,
    PlatformAuditLog,
)
from PlatformAdmin.views import (
    ChatMessageView,
    EmailCodeView,
    EmailDeliveryListView,
    EmailReviewDetailView,
    EmailReviewView,
    LoginView,
    MessageDeliveryView,
    SpaceFeatureGrantView,
)
from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatTypeChoice
from Space.models import Space, SpaceFeatureGrant, SpaceFeatureKeyChoice
from User.models import (
    NotificationDelivery, NotificationDeliveryStatusChoice, NotificationEvent,
    NotificationEventTypeChoice, User, UserNotificationChoice, UserRoleChoice,
)
from Message.models import FlashImage, ForwardBundle, ForwardBundleItem, Message, MessageEvent, MessageTypeChoice
from utils import auth
from utils.notificator_integration import send_reviewable_mail


class PlatformAdminEmailReviewTests(TestCase):
    def setUp(self):
        Config.objects.update_or_create(key=CI.ADMIN_EMAIL, defaults={'value': 'admin@example.com'})
        self.token = auth.get_platform_admin_token('admin@example.com')['auth']

    def authorization(self):
        return {'HTTP_AUTHORIZATION': f'Bearer {self.token}'}

    @patch('utils.notificator_integration.notificator')
    def test_review_captures_exactly_twenty_then_stops(self, mail):
        mail.mail.return_value = {'request_id': 'mail-review'}
        mail = mail.mail
        PlatformAdminEmailReviewState.start()

        for index in range(21):
            send_reviewable_mail(
                f'user-{index}@example.com',
                format='markdown',
                title=f'Message {index}',
                body=f'Body {index}',
                locale='zh-CN',
            )

        state = PlatformAdminEmailReviewState.primary()
        self.assertFalse(state.enabled)
        self.assertEqual(state.captured_count, 20)
        self.assertEqual(PlatformAdminEmailReviewRecord.objects.count(), 20)
        self.assertEqual(mail.call_count, 21)
        first = PlatformAdminEmailReviewRecord.objects.get(sequence=1)
        last = PlatformAdminEmailReviewRecord.objects.get(sequence=20)
        self.assertEqual(first.body_text, 'Body 0')
        self.assertEqual(last.recipient, 'user-19@example.com')
        self.assertEqual(last.status, PlatformAdminEmailReviewRecord.STATUS_SENT)
        self.assertEqual(last.request_id, 'mail-review')

    @patch('utils.notificator_integration.notificator')
    def test_review_records_failed_email_content(self, _mail):
        _mail.mail.side_effect = RuntimeError('provider unavailable')
        PlatformAdminEmailReviewState.start()

        with self.assertRaises(RuntimeError):
            send_reviewable_mail(
                'failed@example.com',
                format='verification',
                title='Verify account',
                body={'code': '123456', 'time': 10},
                recipient_name='Recipient',
            )

        record = PlatformAdminEmailReviewRecord.objects.get()
        self.assertEqual(record.status, PlatformAdminEmailReviewRecord.STATUS_FAILED)
        self.assertEqual(record.body, {'code': '123456', 'time': 10})
        self.assertIn('provider unavailable', record.detail)

    @patch('utils.notificator_integration.notificator')
    def test_review_api_resets_batch_and_protects_body_detail(self, _mail):
        _mail.mail.return_value = {'request_id': 'detail'}
        PlatformAdminEmailReviewState.start()
        send_reviewable_mail(
            'reader@example.com',
            format='markdown',
            title='Readable title',
            body='Full body',
            footer_note='Footer',
        )
        record = PlatformAdminEmailReviewRecord.objects.get()

        list_request = RequestFactory().get('/platform-admin/email-review', **self.authorization())
        payload = EmailReviewView.as_view()(list_request)
        self.assertEqual(payload['captured_count'], 1)
        self.assertNotIn('body_text', payload['items'][0])

        detail_request = RequestFactory().get(
            f'/platform-admin/email-review/{record.id}',
            **self.authorization(),
        )
        detail = EmailReviewDetailView.as_view()(detail_request, record_id=record.id)
        self.assertEqual(detail['body_text'], 'Full body')
        self.assertTrue(PlatformAuditLog.objects.filter(
            action='email.review_detail_viewed',
            target_id=record.id,
        ).exists())

        restart_request = RequestFactory().post(
            '/platform-admin/email-review',
            data='{"enabled":true}',
            content_type='application/json',
            **self.authorization(),
        )
        restarted = EmailReviewView.as_view()(restart_request)
        self.assertTrue(restarted['enabled'])
        self.assertEqual(restarted['captured_count'], 0)
        self.assertFalse(PlatformAdminEmailReviewRecord.objects.exists())


class PlatformAdminSecurityTests(TestCase):
    password = 'test-platform-password-2026'

    def setUp(self):
        Config.objects.update_or_create(key=CI.ADMIN_EMAIL, defaults={'value': 'admin@example.com'})

    def test_totp_accepts_current_counter(self):
        secret = PlatformAdminSecurity.new_secret()
        at = timezone.now().replace(microsecond=0)
        timestamp = int(at.timestamp())
        padded = secret + '=' * ((8 - len(secret) % 8) % 8)
        digest = hmac.new(b32decode(padded), (timestamp // 30).to_bytes(8, 'big'), hashlib.sha1).digest()
        index = digest[-1] & 0x0F
        code = f'{(int.from_bytes(digest[index:index + 4], "big") & 0x7FFFFFFF) % 1_000_000:06d}'
        self.assertTrue(PlatformAdminSecurity.verify_totp(secret, code, at=at))
        self.assertFalse(PlatformAdminSecurity.verify_totp(secret, 'not-a-code', at=at))

    def test_login_consumes_email_code_and_writes_audit_log(self):
        PlatformAdminEmailCode.objects.create(
            email='admin@example.com',
            code='123456',
            expires_at=timezone.now() + datetime.timedelta(minutes=5),
        )
        request = RequestFactory().post(
            '/platform-admin/login',
            data=json.dumps({'email':'admin@example.com','method':'enroll','email_code':'123456','password':self.password}),
            content_type='application/json',
        )
        response = LoginView.as_view()(request)
        self.assertIn('auth', response)
        self.assertEqual(auth.decrypt(response['auth'], expected_type='platform_admin_access')['email'], 'admin@example.com')
        self.assertIsNotNone(PlatformAdminEmailCode.objects.get().consumed_at)
        self.assertTrue(PlatformAuditLog.objects.filter(action='auth.login').exists())

    def test_legacy_admin_is_directed_to_first_password_setup(self):
        security = PlatformAdminSecurity.primary()
        security.mfa_enabled = True
        security.save(update_fields=['mfa_enabled'])
        response = self.client.post('/platform-admin/login', {
            'email': 'admin@example.com', 'method': 'password', 'password': self.password,
        }, content_type='application/json')
        self.assertEqual(response.json()['identifier'], 'PLATFORMADMIN@PASSWORD_SETUP_REQUIRED')
        security.refresh_from_db()
        self.assertEqual(security.login_attempts, 0)

    def test_enrollment_prompts_for_bound_factor_only_after_valid_email_code(self):
        security = PlatformAdminSecurity.primary()
        security.mfa_enabled = True
        security.recovery_code_hashes = [security.hash_recovery_code('test-enrollment-recovery')]
        security.save(update_fields=['mfa_enabled', 'recovery_code_hashes'])
        email_code = PlatformAdminEmailCode.objects.create(
            email='admin@example.com', code='123456', expires_at=timezone.now() + datetime.timedelta(minutes=5),
        )
        payload = {'email': 'admin@example.com', 'method': 'enroll', 'email_code': email_code.code, 'password': self.password}

        def login(**overrides):
            return self.client.post('/platform-admin/login', {**payload, **overrides}, content_type='application/json').json()

        self.assertEqual(login(email_code='654321')['identifier'], 'PLATFORMADMIN@CODE_INVALID')
        self.assertEqual(login()['identifier'], 'PLATFORMADMIN@MFA_REQUIRED')
        self.assertEqual(login(factor_method='recovery', code='incorrect')['identifier'], 'PLATFORMADMIN@MFA_INVALID')
        email_code.refresh_from_db()
        security.refresh_from_db()
        self.assertIsNone(email_code.consumed_at)
        self.assertFalse(security.password_hash)
        authorized = login(factor_method='recovery', code='test-enrollment-recovery')
        self.assertIn('auth', authorized['body'])
        email_code.refresh_from_db()
        security.refresh_from_db()
        self.assertIsNotNone(email_code.consumed_at)
        self.assertEqual(security.recovery_code_hashes, [])
        self.assertNotIn('auth', login(method='password')['body'])

    def test_platform_admin_can_grant_and_revoke_qq_binding(self):
        space = Space.objects.create(name='QQ Space', slug='qq-space', email='qq@example.com')
        token = auth.get_platform_admin_token('admin@example.com')['auth']
        url = f'/platform-admin/spaces/{space.id}/features/{SpaceFeatureKeyChoice.QQ_IDENTITY_BINDING}'
        grant_request = RequestFactory().post(
            url,
            data='{"enabled":true}',
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        granted = SpaceFeatureGrantView.as_view()(
            grant_request,
            space_id=space.id,
            feature_key=SpaceFeatureKeyChoice.QQ_IDENTITY_BINDING,
        )
        self.assertTrue(granted['qq_binding_granted'])
        grant = SpaceFeatureGrant.objects.get(space=space)
        self.assertEqual(grant.granted_by, 'admin@example.com')

        space.qq_binding_enabled = True
        space.save(update_fields=['qq_binding_enabled'])
        revoke_request = RequestFactory().post(
            url,
            data='{"enabled":false}',
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        revoked = SpaceFeatureGrantView.as_view()(
            revoke_request,
            space_id=space.id,
            feature_key=SpaceFeatureKeyChoice.QQ_IDENTITY_BINDING,
        )
        self.assertFalse(revoked['qq_binding_granted'])
        self.assertFalse(revoked['qq_binding_enabled'])

    def test_platform_admin_can_grant_dev_to_arbitrary_space_without_enabling_it(self):
        space = Space.objects.create(name='Community', slug='community', email='community@example.test')
        token = auth.get_platform_admin_token('admin@example.com')['auth']
        key = SpaceFeatureKeyChoice.OAUTH_DEVELOPER
        for enabled in (True, False):
            request = RequestFactory().post(
                f'/platform-admin/spaces/{space.id}/features/{key}',
                data=json.dumps({'enabled': enabled}), content_type='application/json',
                HTTP_AUTHORIZATION=f'Bearer {token}',
            )
            result = SpaceFeatureGrantView.as_view()(request, space_id=space.id, feature_key=key)
            self.assertEqual(result['oauth_developer_granted'], enabled)
            self.assertFalse(result['oauth_developer_enabled'])
            self.assertFalse(result['qq_binding_granted'])

    def test_mfa_login_requires_password_and_consumes_challenge(self):
        from django.contrib.auth.hashers import make_password

        secret = PlatformAdminSecurity.new_secret()
        security = PlatformAdminSecurity.primary()
        security.totp_secret = secret
        security.mfa_enabled = True
        security.password_hash = make_password(self.password)
        security.save()

        email_request = RequestFactory().post(
            '/platform-admin/email-code',
            data='{"email":"admin@example.com"}',
            content_type='application/json',
        )
        email_response = EmailCodeView.as_view()(email_request)
        self.assertIn('masked_email', email_response)
        self.assertFalse(PlatformAdminEmailCode.objects.exists())

        at = timezone.now().replace(microsecond=0)
        timestamp = int(at.timestamp())
        padded = secret + '=' * ((8 - len(secret) % 8) % 8)
        digest = hmac.new(b32decode(padded), (timestamp // 30).to_bytes(8, 'big'), hashlib.sha1).digest()
        index = digest[-1] & 0x0F
        mfa_code = f'{(int.from_bytes(digest[index:index + 4], "big") & 0x7FFFFFFF) % 1_000_000:06d}'
        def login(**data):
            return self.client.post('/platform-admin/login', {'email':'admin@example.com', **data}, content_type='application/json')

        with patch('PlatformAdmin.models.timezone.now', return_value=at):
            self.assertNotEqual(login(method='totp', code=mfa_code).json()['identifier'], 'OK')
            first = login(method='password', password=self.password).json()['body']
            self.assertNotIn('auth', first)
            second = {'method':'totp', 'code':mfa_code, 'challenge':first['challenge']}
            self.assertIn('auth', login(**second).json()['body'])
            self.assertNotEqual(login(**second).json()['identifier'], 'OK')

    def test_audit_serialization_ignores_anonymous_django_user(self):
        request = RequestFactory().get('/platform-admin/chats/1/messages')
        request.user = AnonymousUser()
        message = Message(type=MessageTypeChoice.MAP_ACCESS, content='{}')
        message._state.fields_cache['user'] = type('AuditMessageUser', (), {
            'space_id': 1,
            'tiny_json': lambda self: {'user_id': 1, 'name': 'sender'},
        })()

        payload = message._payload_for_type(request=request)

        self.assertEqual(payload['kind'], 'map_access')
        self.assertNotIn('access', payload)
        self.assertNotIn('chat_access', payload)

    def test_chat_audit_includes_deleted_messages_and_pagination(self):
        space = Space.objects.create(name='Audit Space', slug='audit-space', email='owner@example.com')
        user = User.objects.create(space=space, name='Audited User', role=UserRoleChoice.MEMBER)
        chat = Chat.objects.create(space=space, chat_type=ChatTypeChoice.GROUP, title='Audit Chat', created_by=user)
        ChatMember.objects.create(chat=chat, user=user, status=ChatMemberStatusChoice.ACTIVE)
        deleted = Message.objects.create(chat=chat, user=user, type=MessageTypeChoice.TEXT, content='deleted evidence', is_deleted=True)
        Message.objects.create(chat=chat, user=user, type=MessageTypeChoice.TEXT, content='visible message')
        request = RequestFactory().get(
            f'/platform-admin/chats/{chat.id}/messages?reason=incident&limit=1&perspective_user_id={user.id}',
            HTTP_AUTHORIZATION=f'Bearer {auth.get_platform_admin_token("admin@example.com")["auth"]}',
        )

        first_page = ChatMessageView.as_view()(request, chat_id=chat.id)
        next_request = RequestFactory().get(
            f'/platform-admin/chats/{chat.id}/messages?reason=incident&limit=1&before={first_page["next_before"]}',
            HTTP_AUTHORIZATION=f'Bearer {auth.get_platform_admin_token("admin@example.com")["auth"]}',
        )
        second_page = ChatMessageView.as_view()(next_request, chat_id=chat.id)

        self.assertTrue(first_page['has_more'])
        self.assertEqual(first_page['first_person_user_id'], user.id)
        self.assertEqual(second_page['messages'][0]['message_id'], deleted.id)
        self.assertTrue(second_page['messages'][0]['is_deleted'])

    def test_chat_audit_serializes_replies_without_normal_user_session(self):
        space = Space.objects.create(name='Reply Audit Space', slug='replyaudit', email='owner@example.com')
        user = User.objects.create(space=space, name='Audited User', role=UserRoleChoice.MEMBER)
        chat = Chat.objects.create(space=space, chat_type=ChatTypeChoice.GROUP, title='Reply Audit', created_by=user)
        ChatMember.objects.create(chat=chat, user=user, status=ChatMemberStatusChoice.ACTIVE)
        original = Message.objects.create(chat=chat, user=user, type=MessageTypeChoice.TEXT, content='original')
        reply = Message.objects.create(
            chat=chat,
            user=user,
            type=MessageTypeChoice.TEXT,
            content='reply',
            reply_to=original,
        )
        request = RequestFactory().get(
            f'/platform-admin/chats/{chat.id}/messages?reason=reply-audit&limit=50',
            HTTP_AUTHORIZATION=f'Bearer {auth.get_platform_admin_token("admin@example.com")["auth"]}',
        )
        request.user = AnonymousUser()

        payload = ChatMessageView.as_view()(request, chat_id=chat.id)

        reply_payload = next(item for item in payload['messages'] if item['message_id'] == reply.id)
        self.assertEqual(reply_payload['reply_to']['message_id'], original.id)
        self.assertEqual(reply_payload['reply_to']['content'], 'original')

    def test_audit_flash_image_preview_is_private_and_does_not_record_views(self):
        space = Space.objects.create(name='Flash Audit', slug='flash-audit', email='owner@example.com')
        sender = User.objects.create(space=space, name='Sender', role=UserRoleChoice.MEMBER)
        recipient = User.objects.create(space=space, name='Recipient', lower_name='recipient', role=UserRoleChoice.MEMBER)
        chat = Chat.objects.create(space=space, chat_type=ChatTypeChoice.GROUP, title='Private Chat', created_by=sender)
        message = Message.objects.create(chat=chat, user=sender, type=MessageTypeChoice.FLASH_IMAGE, is_deleted=True)
        photo = FlashImage.objects.create(
            message=message, storage_key='private/flash.jpg', pixels=b'', thumbnail='Ymx1cnJlZA==',
            pending_viewers=[recipient.id], viewed_users=[], expires_at=timezone.now() - datetime.timedelta(days=1),
        )
        admin_auth = {'HTTP_AUTHORIZATION': f'Bearer {auth.get_platform_admin_token("admin@example.com")["auth"]}'}
        user_auth = {'HTTP_AUTHORIZATION': f'Bearer {auth.get_login_token(recipient)["auth"]}'}
        url = f'/platform-admin/chats/{chat.id}/messages/{message.id}/flash-image'
        self.assertGreaterEqual(self.client.post(url, {'reason': 'incident'}, content_type='application/json', **user_auth).status_code, 400)
        self.assertEqual(self.client.post(url, {}, content_type='application/json', **admin_auth).status_code, 403)
        wrong_chat = f'/platform-admin/chats/{chat.id + 1}/messages/{message.id}/flash-image'
        self.assertEqual(self.client.post(wrong_chat, {'reason': 'incident'}, content_type='application/json', **admin_auth).status_code, 404)
        listing = self.client.get(f'/platform-admin/chats/{chat.id}/messages?reason=incident', **admin_auth)
        preview = listing.json()['body']['messages'][0]['payload']
        self.assertTrue(preview['flash_audit_available'])
        self.assertEqual(preview['flash_thumbnail'], photo.thumbnail)
        self.assertNotIn(photo.storage_key, listing.content.decode())
        events = MessageEvent.objects.filter(message=message).count()
        with patch('PlatformAdmin.views.read_photo', return_value=b'\xff\xd8\xfffixture') as read:
            for _ in range(2):
                response = self.client.post(url, {'reason': 'incident'}, content_type='application/json', **admin_auth)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response['Content-Type'], 'image/jpeg')
                self.assertIn('no-store', response['Cache-Control'])
                self.assertEqual(response.content, b'\xff\xd8\xfffixture')
            self.assertEqual(read.call_count, 2)
        photo.refresh_from_db()
        self.assertEqual(photo.pending_viewers, [recipient.id])
        self.assertEqual(photo.viewed_users, [])
        self.assertEqual(MessageEvent.objects.filter(message=message).count(), events)
        self.assertEqual(PlatformAuditLog.objects.filter(action='message.flash_image_viewed', target_id=message.id, summary='incident').count(), 2)

    def test_audit_flash_image_uses_the_forwarded_delivery_position(self):
        space = Space.objects.create(name='Forward Audit', slug='forward-audit', email='owner@example.com')
        sender = User.objects.create(space=space, name='Sender', role=UserRoleChoice.MEMBER)
        chat = Chat.objects.create(space=space, chat_type=ChatTypeChoice.GROUP, title='Forwarded Chat', created_by=sender)
        bundle = ForwardBundle.objects.create(created_by=sender)
        message = Message.objects.create(chat=chat, user=sender, type=MessageTypeChoice.FORWARD_BUNDLE, forward_bundle=bundle)
        ForwardBundleItem.objects.create(bundle=bundle, position=1, author={'user_id': sender.id, 'name': sender.name},
                                         message_type=MessageTypeChoice.FLASH_IMAGE, sent_at=timezone.now())
        photo = FlashImage.objects.create(message=message, position=1, pixels=b'\xff\xd8\xffforwarded', expires_at=timezone.now())
        headers = {'HTTP_AUTHORIZATION': f'Bearer {auth.get_platform_admin_token("admin@example.com")["auth"]}'}
        listing = self.client.get(f'/platform-admin/chats/{chat.id}/messages?reason=incident', **headers).json()['body']
        item = listing['messages'][0]['payload']['items'][0]['payload']
        self.assertEqual((item['flash_message_id'], item['flash_position']), (message.id, 1))
        url = f'/platform-admin/chats/{chat.id}/messages/{message.id}/flash-image'
        self.assertEqual(self.client.post(url, {'reason': 'incident'}, content_type='application/json', **headers).status_code, 404)
        response = self.client.post(url, {'reason': 'incident', 'position': 1}, content_type='application/json', **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, photo.pixels)

    def test_message_delivery_audit_is_read_only_and_logged(self):
        space = Space.objects.create(name='Delivery Space', slug='delivery-space', email='owner@example.com')
        user = User.objects.create(space=space, name='Sender', role=UserRoleChoice.MEMBER)
        chat = Chat.objects.create(space=space, chat_type=ChatTypeChoice.GROUP, title='Delivery Chat', created_by=user)
        message = Message.objects.create(chat=chat, user=user, type=MessageTypeChoice.TEXT, content='trace me')
        request = RequestFactory().get(
            f'/platform-admin/messages/{message.id}/deliveries?reason=delayed-push',
            HTTP_AUTHORIZATION=f'Bearer {auth.get_platform_admin_token("admin@example.com")["auth"]}',
        )

        payload = MessageDeliveryView.as_view()(request, message_id=message.id)

        self.assertEqual(payload['message']['message_id'], message.id)
        self.assertEqual(payload['trace']['members'], 0)
        self.assertEqual(payload['trace']['events'], [])
        self.assertEqual(payload['recipients'], [])
        self.assertEqual(payload['totals']['deliveries'], 0)
        self.assertTrue(PlatformAuditLog.objects.filter(
            action='message.deliveries_viewed',
            target_id=message.id,
        ).exists())

    def test_email_delivery_list_returns_masked_paginated_send_times(self):
        space = Space.objects.create(name='Mail Space', slug='mail-space', email='owner@example.com')
        user = User.objects.create(
            space=space,
            name='Recipient',
            email='recipient@example.com',
            role=UserRoleChoice.MEMBER,
        )
        attempted_at = timezone.now().replace(microsecond=0)
        deliveries = []
        for index in range(3):
            event = NotificationEvent.objects.create(
                space=space,
                user=user,
                event_type=NotificationEventTypeChoice.DIRECT_MESSAGE,
                payload={'kind': 'direct_message'},
            )
            deliveries.append(NotificationDelivery.objects.create(
                event=event,
                channel=UserNotificationChoice.EMAIL,
                status=NotificationDeliveryStatusChoice.SENT,
                attempted_at=attempted_at + datetime.timedelta(seconds=index),
            ))
        token = auth.get_platform_admin_token('admin@example.com')['auth']
        first_request = RequestFactory().get(
            '/platform-admin/email-deliveries?limit=2',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )

        first_page = EmailDeliveryListView.as_view()(first_request)
        second_request = RequestFactory().get(
            f'/platform-admin/email-deliveries?limit=2&before={first_page["next_before"]}',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        second_page = EmailDeliveryListView.as_view()(second_request)

        self.assertTrue(first_page['has_more'])
        self.assertEqual([item['delivery_id'] for item in first_page['items']], [deliveries[2].id, deliveries[1].id])
        self.assertEqual(first_page['items'][0]['recipient'], 're***@example.com')
        self.assertEqual(first_page['items'][0]['attempted_at'], (attempted_at + datetime.timedelta(seconds=2)).timestamp())
        self.assertEqual([item['delivery_id'] for item in second_page['items']], [deliveries[0].id])
        self.assertFalse(second_page['has_more'])
        self.assertEqual(PlatformAuditLog.objects.filter(action='email.deliveries_viewed').count(), 2)
