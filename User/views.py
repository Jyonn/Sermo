import json
from datetime import timedelta
from django.views import View
from django.db import transaction
from django.utils import timezone
from notificator import NotificatorAPIError
from smartdjango import analyse, OK

from utils import auth, function
from utils.compact import compact_response
from utils.content_safety import ContentSafetyScene, check_user_text, is_miniprogram_request
from utils.auth import Request
from utils.qiniu import (
    issue_avatar_upload,
    validate_avatar_key,
    avatar_uri_for_key,
    issue_chat_background_upload,
    validate_chat_background_key,
)
from utils.global_settings import notificator
from utils.notificator_integration import (
    send_verification_mail,
    send_verification_sms,
    verification_message_text,
    verification_title,
)
from User.models import (
    User,
    NotificationPreference,
    NotificationEvent,
    UserStateEvent,
    NotificationTopicPreference,
    WebPushSubscription,
    RefreshToken,
    UserGestureLockPreference,
    UserContactVerificationCode,
    QQIdentity,
    InstantNotificationEndpoint,
    InstantNotificationVerification,
    InstantNotificationProviderChoice,
    UserPasswordRecoveryChallenge,
    UserNotificationChoice,
    UserWebReminderPreference,
    AccountSwitchTicket,
    UserEmojiUsage,
    PermanentVipCampaign,
    UserResourceInventory,
    UserFeatureDiscovery,
    WeChatMiniProgramIdentity,
)
from User.params import (
    AuthParams,
    UserParams,
    UserDeleteParams,
    UserPasswordParams,
    NotificationPreferenceParams,
    InstantNotificationEndpointParams,
    NotificationTopicPreferenceParams,
    NotificationEventParams,
    UserGestureLockPreferenceParams,
    UserWebReminderPreferenceParams,
    WebPushSubscriptionParams,
    UserContactVerificationCodeParams,
    UserGrowthEventParams,
    UserGrowthAcknowledgementParams,
    UserFeatureDiscoveryParams,
    UserPrivateAccountParams,
    UserSquareCommentModeParams,
    UserContactUnbindParams,
    QQIdentityParams,
    UserPasswordRecoveryParams,
    WeChatMiniProgramAuthParams,
    WeChatMiniProgramOnboardingParams,
)
from User.validators import UserErrors
from User.chat_date_magic import chat_date_magic_windows
from Space.models import Space
from User.qq_identity import claim_qq_identity


def _require_password_enabled(user):
    if not user.has_password:
        raise UserErrors.PASSWORD_NOT_SET


def _require_profile_edit_enabled(user):
    if user.has_password or WeChatMiniProgramIdentity.objects.filter(user=user).exists():
        return
    raise UserErrors.PASSWORD_NOT_SET


class WeChatMiniProgramLoginView(View):
    @analyse.json(
        WeChatMiniProgramAuthParams.code,
        WeChatMiniProgramAuthParams.nickname,
        WeChatMiniProgramAuthParams.language,
        WeChatMiniProgramAuthParams.space_slug,
    )
    def post(self, request: Request):
        from User.wechat_miniprogram import begin_wechat_login

        user, onboarding_ticket, space = begin_wechat_login(
            code=request.json.code,
            language=request.json.language,
            space_slug=request.json.space_slug,
        )
        if user is None:
            return dict(
                requires_account_choice=True,
                onboarding_ticket=onboarding_ticket,
                space=space.json(),
            )
        return dict(
            created=False,
            user=user.json_me(),
            space=user.space.json(),
            auth=auth.get_login_token(user, request, interactive=True),
        )


class WeChatMiniProgramOnboardingView(View):
    @analyse.json(
        WeChatMiniProgramOnboardingParams.ticket,
        WeChatMiniProgramOnboardingParams.mode,
        WeChatMiniProgramOnboardingParams.nickname,
        WeChatMiniProgramOnboardingParams.password,
        WeChatMiniProgramOnboardingParams.language,
        WeChatMiniProgramOnboardingParams.invite_code,
        WeChatMiniProgramOnboardingParams.join_receipt,
    )
    def post(self, request: Request):
        from User.wechat_miniprogram import complete_wechat_onboarding

        user, created = complete_wechat_onboarding(
            request.json.ticket,
            request.json.mode,
            nickname=request.json.nickname,
            password=request.json.password,
            language=request.json.language,
            check_content=is_miniprogram_request(request),
            invite_code=request.json.invite_code,
            join_receipt=request.json.join_receipt,
        )
        return dict(created=created, user=user.json_me(), space=user.space.json(),
                    auth=auth.get_login_token(user, request, interactive=True))


class WeChatMiniProgramBindingView(View):
    @auth.require_user
    def get(self, request: Request):
        return dict(bound=WeChatMiniProgramIdentity.objects.filter(
            user=request.user, space=request.user.space,
        ).exists())

    @auth.require_user
    @analyse.json(UserDeleteParams.password)
    def delete(self, request: Request):
        user = request.user
        _require_password_enabled(user)
        if not request.json.password or not function.verify_password(
            request.json.password, user.salt, user.password,
        ):
            raise UserErrors.PASSWORD_ERROR
        WeChatMiniProgramIdentity.objects.filter(user=user, space=user.space).delete()
        return dict(bound=False)


class HeartbeatView(View):
    @auth.require_user
    def get(self, request: Request):
        request.user.heartbeat()
        if request.GET.get('chat_date_magic') == '1':
            from Activity.room_lifecycle import gaming
            result = dict(chat_date_magic=chat_date_magic_windows(request.user))
            if request.GET.get('gaming') != '0' and gaming(request.user.pk, timezone.now()):
                result['gaming'] = True
            return result
        return OK

    post = get


class UserMeView(View):
    @auth.require_user
    def get(self, request: Request):
        return compact_response(request, request.user.json_me(), 'user-me')

    @auth.require_user
    @analyse.json(
        UserDeleteParams.password,
        UserDeleteParams.name_confirmation,
        UserDeleteParams.expected_grace_days,
    )
    @transaction.atomic
    def delete(self, request: Request):
        # Recheck the credential under the same lock as login and token rotation.
        user = User.objects.select_for_update().get(pk=request.user.pk)
        if user.is_deleted or user.deletion_due_at or not RefreshToken.objects.filter(
            user=user, login_id=request.login_id, revoked_at__isnull=True, expires_at__gt=timezone.now(),
        ).exists():
            raise auth.AuthErrors.REVOKED
        days = user.deletion_grace_days
        if request.json.expected_grace_days not in (None, days):
            # Never turn a previously confirmed delayed deletion into an immediate one.
            raise auth.AuthErrors.FORMAT
        if user.has_password:
            password = request.json.password
            if not password:
                raise UserErrors.ACCOUNT_DELETE_PASSWORD_REQUIRED
            if not function.verify_password(password, user.salt, user.password):
                raise UserErrors.PASSWORD_ERROR
        else:
            name_confirmation = request.json.name_confirmation
            if not name_confirmation:
                raise UserErrors.ACCOUNT_DELETE_NAME_CONFIRMATION_REQUIRED
            if name_confirmation != user.name:
                raise UserErrors.ACCOUNT_DELETE_NAME_CONFIRMATION_MISMATCH

        now = timezone.now()
        if days:
            user.deletion_due_at = now + timedelta(days=days)
            user.save(update_fields=['deletion_due_at'])
        else:
            user.remove()
        RefreshToken.objects.filter(user=user, revoked_at__isnull=True).update(revoked_at=now)
        AccountSwitchTicket.objects.filter(source_user=user, used_at__isnull=True).update(used_at=now)
        AccountSwitchTicket.objects.filter(target_user=user, used_at__isnull=True).update(used_at=now)
        WebPushSubscription.objects.filter(user=user, enabled=True).update(enabled=False, opted_in=False)
        if days:
            return dict(deletion_due_at=user.deletion_due_at.timestamp(), deletion_grace_days=days)
        return OK


class UserEmojiUsageView(View):
    @auth.require_user
    def get(self, request: Request):
        return UserEmojiUsage.top_for_user(request.user, limit=50)


class UserGrowthEventView(View):
    EVENTS = {
        'install_webapp': 'explore:install_webapp',
    }

    @auth.require_user
    @analyse.json(UserGrowthEventParams.event)
    def post(self, request: Request):
        key = self.EVENTS[request.json.event]
        awarded = request.user.award_growth(key)
        return dict(
            awarded=awarded,
            growth=request.user.calculate_growth(),
            resource_inventory=UserResourceInventory.payload_for(request.user),
        )


class UserGrowthReportView(View):
    @auth.require_user
    def get(self, request):
        from User.growth_report import growth_report
        return compact_response(request, growth_report(request.user), 'growth-report')


class UserFounderMedalAcknowledgementView(View):
    @auth.require_user
    def post(self, request):
        try:
            data = json.loads(request.body)
            year = data.get('year') if isinstance(data, dict) else None
        except (ValueError, TypeError):
            year = None
        return compact_response(request, request.user.acknowledge_founder_medal(year), 'growth')


class UserGrowthAcknowledgementView(View):
    @auth.require_user
    def get(self, request: Request):
        return compact_response(request, request.user.calculate_growth(), 'growth')

    @auth.require_user
    @analyse.json(UserGrowthAcknowledgementParams.level)
    def post(self, request: Request):
        return compact_response(request, request.user.acknowledge_growth_level(request.json.level), 'growth')


class UserFeatureDiscoveryView(View):
    @auth.require_user
    def get(self, request: Request):
        return UserFeatureDiscovery.status_for(request.user)

    @auth.require_user
    @analyse.json(UserFeatureDiscoveryParams.reward_id)
    def post(self, request: Request):
        return UserFeatureDiscovery.discover(request.user, request.json.reward_id)


class PermanentVipCampaignView(View):
    @auth.require_user
    def get(self, request: Request):
        from User.vip_privileges import permanent_vip_privileges

        return dict(PermanentVipCampaign.status_for(request.user), privileges=permanent_vip_privileges())

    @auth.require_user
    def post(self, request: Request):
        from User.vip_privileges import permanent_vip_privileges

        payload = PermanentVipCampaign.claim_for(request.user)
        payload['resource_inventory'] = UserResourceInventory.payload_for(request.user)
        payload['privileges'] = permanent_vip_privileges()
        return payload


class RefreshView(View):
    @analyse.json(AuthParams.refresh, AuthParams.renewal_id)
    def post(self, request: Request):
        return auth.refresh_login_token(request.json.refresh, request.json.renewal_id, request)


class LogoutView(View):
    @analyse.json(AuthParams.refresh, AuthParams.renewal_id)
    def post(self, request: Request):
        auth.revoke_refresh_token(request.json.refresh, request.json.renewal_id)
        return OK


class AccountSwitchListView(View):
    @auth.require_user
    def get(self, request: Request):
        return [
            dict(
                user=target.tiny_json(),
                space=target.space.json(),
            )
            for target in AccountSwitchTicket.available_targets(request.user)
        ]


class AccountSwitchTicketView(View):
    @auth.require_user
    @analyse.json(AuthParams.account_user_id)
    def post(self, request: Request):
        ticket = AccountSwitchTicket.issue(request.user, request.json.user_id)
        return dict(
            token=ticket.token,
            expires_in=AccountSwitchTicket.EXPIRE_SECONDS,
            space=ticket.target_user.space.json(),
        )


class AccountSwitchExchangeView(View):
    @analyse.json(AuthParams.switch_ticket)
    def post(self, request: Request):
        user = AccountSwitchTicket.exchange(request.json.ticket)
        return dict(space=user.space.json(), auth=auth.get_login_token(user, request, interactive=True))


class PrivateAccountView(View):
    @auth.require_user
    @analyse.json(UserPrivateAccountParams.enabled)
    def post(self, request: Request):
        request.user.set_private_account(bool(request.json.enabled))
        return request.user.json_me()


class SquareCommentModeView(View):
    @auth.require_user
    @analyse.json(UserSquareCommentModeParams.mode)
    def post(self, request: Request):
        request.user.square_comment_mode = request.json.mode
        request.user.save(update_fields=['square_comment_mode'])
        return dict(square_comment_mode=request.user.square_comment_mode)


class NotificationPreferenceView(View):
    @auth.require_user
    def get(self, request: Request):
        _require_password_enabled(request.user)
        prefs = NotificationPreference.ensure_defaults(request.user)
        return [pref.json() for pref in prefs]

    @auth.require_user
    @analyse.json(
        NotificationPreferenceParams.channel,
        NotificationPreferenceParams.enabled,
        NotificationPreferenceParams.offline_threshold_minutes,
        NotificationPreferenceParams.hide_message_content,
        NotificationPreferenceParams.open_chat_on_tap,
        NotificationPreferenceParams.bark_icon_mode,
    )
    def post(self, request: Request):
        _require_password_enabled(request.user)
        enabled = request.json.enabled
        hide_message_content = request.json.hide_message_content
        open_chat_on_tap = request.json.open_chat_on_tap
        pref = NotificationPreference.set_preference(
            user=request.user,
            channel=request.json.channel,
            enabled=None if enabled is None else bool(enabled),
            offline_threshold_minutes=request.json.offline_threshold_minutes,
            hide_message_content=None if hide_message_content is None else bool(hide_message_content),
            open_chat_on_tap=None if open_chat_on_tap is None else bool(open_chat_on_tap),
            bark_icon_mode=request.json.bark_icon_mode,
        )
        return pref.json()


class InstantNotificationEndpointView(View):
    @auth.require_user
    def get(self, request: Request):
        _require_password_enabled(request.user)
        return [item.json() for item in request.user.instant_notification_endpoints.order_by('provider')]

    @auth.require_user
    @analyse.json(
        InstantNotificationEndpointParams.verification_id,
        InstantNotificationEndpointParams.code,
    )
    def post(self, request: Request):
        _require_password_enabled(request.user)
        try:
            verification = InstantNotificationVerification.verify(
                request.user,
                request.json.verification_id,
                request.json.code,
            )
        except ValueError:
            raise UserErrors.INSTANT_ENDPOINT_CODE_INVALID
        endpoint, _created = InstantNotificationEndpoint.objects.update_or_create(
            user=request.user,
            provider=verification.provider,
            defaults=dict(
                target=verification.target,
                secret=verification.secret,
                enabled=True,
                verified_at=timezone.now(),
            ),
        )
        NotificationPreference.set_preference(
            request.user,
            UserNotificationChoice.BARK,
            enabled=True,
        )
        return endpoint.json()


class InstantNotificationEndpointCodeView(View):
    @auth.require_user
    @analyse.json(
        InstantNotificationEndpointParams.provider,
        InstantNotificationEndpointParams.target,
        InstantNotificationEndpointParams.secret,
    )
    def post(self, request: Request):
        _require_password_enabled(request.user)
        try:
            verification = InstantNotificationVerification.issue(
                request.user,
                request.json.provider,
                request.json.target,
                request.json.secret,
            )
        except ValueError:
            raise UserErrors.INSTANT_ENDPOINT_INVALID
        title = verification_title('contact', request.user.language)
        body = verification_message_text(
            verification.code,
            InstantNotificationVerification.EXPIRE_SECONDS // 60,
            request.user.language,
        )
        try:
            if verification.provider == InstantNotificationProviderChoice.BARK:
                notificator.bark(verification.target, title=title, body=body)
            elif verification.provider == InstantNotificationProviderChoice.NTFY:
                notificator.ntfy(
                    verification.target,
                    title=title,
                    body=body,
                    token=verification.secret,
                )
            elif verification.provider == InstantNotificationProviderChoice.GOTIFY:
                notificator.gotify(
                    verification.target,
                    verification.secret,
                    title=title,
                    body=body,
                )
            else:
                notificator.pushdeer(
                    verification.target,
                    title=title,
                    body=body,
                    server=verification.secret,
                )
        except Exception as error:
            verification.used_at = timezone.now()
            verification.save(update_fields=['used_at'])
            raise UserErrors.CONTACT_SEND_FAILED(details=error)
        return dict(
            verification_id=verification.id,
            expires_in=InstantNotificationVerification.EXPIRE_SECONDS,
        )


class InstantNotificationEndpointDetailView(View):
    @auth.require_user
    @analyse.json(InstantNotificationEndpointParams.enabled)
    def post(self, request: Request, endpoint_id: int):
        _require_password_enabled(request.user)
        endpoint = InstantNotificationEndpoint.objects.filter(id=endpoint_id, user=request.user).first()
        if endpoint is None:
            raise UserErrors.INSTANT_ENDPOINT_INVALID
        endpoint.set_enabled(request.json.enabled)
        return endpoint.json()

    @auth.require_user
    def delete(self, request: Request, endpoint_id: int):
        _require_password_enabled(request.user)
        endpoint = InstantNotificationEndpoint.objects.filter(id=endpoint_id, user=request.user).first()
        if endpoint is None:
            raise UserErrors.INSTANT_ENDPOINT_INVALID
        endpoint.delete()
        if not InstantNotificationEndpoint.active_for_user(request.user).exists():
            NotificationPreference.set_preference(
                request.user,
                UserNotificationChoice.BARK,
                enabled=False,
            )
        return OK


class NotificationTopicPreferenceView(View):
    @auth.require_user
    def get(self, request: Request):
        return NotificationTopicPreference.matrix(request.user)

    @auth.require_user
    @analyse.json(
        NotificationTopicPreferenceParams.channel,
        NotificationTopicPreferenceParams.topic,
        NotificationTopicPreferenceParams.audience,
        NotificationTopicPreferenceParams.enabled,
    )
    def post(self, request: Request):
        pref = NotificationTopicPreference.set_enabled(
            request.user,
            request.json.channel,
            request.json.topic,
            request.json.audience,
            bool(request.json.enabled),
        )
        return dict(
            channel=pref.channel,
            topic=pref.topic,
            audience=pref.audience,
            supported=NotificationTopicPreference.supports_channel(pref.topic, pref.channel),
            enabled=pref.enabled,
        )


class NotificationEventView(View):
    @auth.require_user
    def get(self, request: Request):
        visible_events = NotificationEvent.visible_for(request.user)
        queryset = visible_events.select_related('actor').order_by('-id')
        if request.GET.get('category') == 'square':
            queryset = queryset.filter(event_type__in=NotificationEvent.SQUARE_TYPES)
        if request.GET.get('unread_only') == '1':
            queryset = queryset.filter(is_read=False)
        try:
            limit = min(50, max(1, int(request.GET.get('limit', 30))))
        except (TypeError, ValueError):
            limit = 30
        try:
            before = int(request.GET.get('before')) if request.GET.get('before') else None
        except (TypeError, ValueError):
            before = None
        if before:
            queryset = queryset.filter(id__lt=before)
        rows = list(queryset[:limit + 1])
        return dict(
            events=[event.json() for event in rows[:limit]],
            unread_count=visible_events.filter(is_read=False, event_type__in=NotificationEvent.SQUARE_TYPES).count(),
            has_more=len(rows) > limit,
        )

    @auth.require_user
    @analyse.json(NotificationEventParams.statement_id)
    def post(self, request: Request):
        updated, unread_count = NotificationEvent.mark_square_events_read(
            request.user,
            request.json.statement_id,
        )
        return dict(updated=updated, unread_count=unread_count)


class UserStateEventBaselineView(View):
    @auth.require_user
    def get(self, request: Request):
        from PlatformAdmin.operations import flags_for
        from User.login_devices import device_state
        return dict(next_after=UserStateEvent.baseline(request.user), features=flags_for(request.user),
                    routine=device_state(request.user,request.login_id))


class UserStateEventSyncView(View):
    @auth.require_user
    def get(self, request: Request):
        try:
            after = max(0, int(request.GET.get('after', 0)))
        except (TypeError, ValueError):
            after = 0
        try:
            limit = min(100, max(1, int(request.GET.get('limit', 50))))
        except (TypeError, ValueError):
            limit = 50

        rows = list(
            UserStateEvent.objects.filter(user=request.user, id__gt=after)
            .order_by('id')[:limit + 1]
        )
        events = rows[:limit]
        from Chat.models import ChatReadState, ChatMemberStatusChoice
        from User.models import UserStateEventKindChoice
        read_ids = {event.resource_id for event in events if event.kind == UserStateEventKindChoice.CHAT_READ}
        states = ChatReadState.objects.filter(
            user=request.user, chat_id__in=read_ids, chat__chat_members__user=request.user,
            chat__chat_members__status=ChatMemberStatusChoice.ACTIVE).select_related('chat')
        from PlatformAdmin.operations import flags_for
        from User.login_devices import device_state
        return dict(
            routine=device_state(request.user,request.login_id),
            features=flags_for(request.user),
            read_states=[state.snapshot(state.chat, request.user) for state in states],
            events=[event.json() for event in events],
            next_after=events[-1].id if events else after,
            has_more=len(rows) > limit,
        )


class UserWebReminderPreferenceView(View):
    @auth.require_user
    def get(self, request: Request):
        return UserWebReminderPreference.ensure(request.user).json()

    @auth.require_user
    @analyse.json(
        UserWebReminderPreferenceParams.sound_enabled,
        UserWebReminderPreferenceParams.title_enabled,
    )
    def post(self, request: Request):
        pref = UserWebReminderPreference.set_preference(
            user=request.user,
            sound_enabled=None if request.json.sound_enabled is None else bool(request.json.sound_enabled),
            title_enabled=None if request.json.title_enabled is None else bool(request.json.title_enabled),
        )
        return pref.json()


class UserGestureLockPreferenceView(View):
    @auth.require_user
    def get(self, request: Request):
        return UserGestureLockPreference.ensure(request.user).json()

    @auth.require_user
    @analyse.json(
        UserGestureLockPreferenceParams.enabled,
        UserGestureLockPreferenceParams.pattern_hash,
        UserGestureLockPreferenceParams.salt,
        UserGestureLockPreferenceParams.lock_after_minutes,
    )
    def post(self, request: Request):
        pref = UserGestureLockPreference.ensure(request.user)
        enabled = request.json.enabled
        pattern_hash = request.json.pattern_hash
        salt = request.json.salt
        if enabled is not None and bool(enabled):
            if request.user.email_verified_at is None:
                raise UserErrors.EMAIL_NOT_VERIFIED
            if not pattern_hash or not salt:
                raise UserErrors.GESTURE_LOCK_PAYLOAD_INVALID
        elif enabled is not None:
            pattern_hash = ''
            salt = ''

        pref = UserGestureLockPreference.set_preference(
            user=request.user,
            enabled=None if enabled is None else bool(enabled),
            pattern_hash=pattern_hash,
            salt=salt,
            lock_after_minutes=request.json.lock_after_minutes,
        )
        return pref.json()


class WebPushSubscriptionView(View):
    @auth.require_user
    def get(self, request: Request):
        from utils.webpush import vapid_public_key

        return dict(
            public_key=vapid_public_key(),
            subscriptions=[item.json() for item in WebPushSubscription.active_for_user(request.user)],
            bindings=[item.json() for item in WebPushSubscription.objects.filter(user=request.user, space_id=request.user.space_id)],
        )

    @auth.require_user
    @analyse.json(
        WebPushSubscriptionParams.endpoint,
        WebPushSubscriptionParams.p256dh,
        WebPushSubscriptionParams.auth,
        WebPushSubscriptionParams.origin,
        WebPushSubscriptionParams.restore_only,
        WebPushSubscriptionParams.previous_endpoint,
    )
    def post(self, request: Request):
        subscription = WebPushSubscription.register(
            user=request.user,
            endpoint=request.json.endpoint,
            p256dh=request.json.p256dh,
            auth=request.json.auth,
            origin=request.json.origin,
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
            restore_only=request.json.restore_only,
            previous_endpoint=request.json.previous_endpoint,
            login_id=request.login_id,
        )
        return subscription.json() if subscription else OK

    @auth.require_user
    @analyse.json(WebPushSubscriptionParams.endpoint, WebPushSubscriptionParams.previous_endpoint)
    def delete(self, request: Request):
        WebPushSubscription.disable_for_user(request.user, request.json.endpoint, request.json.previous_endpoint)
        return OK


class PasswordView(View):
    @auth.require_user
    def get(self, request: Request):
        from User.password_policy import password_policy
        return dict(has_password=request.user.has_password,
                    channels=UserPasswordRecoveryChallenge.recovery_channels(request.user),
                    policy=password_policy(request.user))

    @auth.require_user
    @analyse.json(
        UserPasswordParams.old_password,
        UserPasswordParams.new_password,
        UserPasswordParams.method,
        UserPasswordParams.challenge_id,
        UserPasswordParams.code,
        UserPasswordParams.reset_token,
    )
    def post(self, request: Request):
        from User.password_change import change_password
        user = change_password(request.user, request.json.new_password,
                               method=request.json.method or 'password',
                               old_password=request.json.old_password,
                               challenge_id=request.json.challenge_id, code=request.json.code,
                               reset_token=request.json.reset_token)
        return dict(has_password=user.has_password, auth=auth.get_login_token(user, request))


class PasswordVerifyView(View):
    @auth.require_user
    @analyse.json(UserPasswordParams.method, UserPasswordParams.old_password,
                  UserPasswordParams.challenge_id, UserPasswordParams.code)
    def post(self, request: Request):
        from User.password_change import verify_password_change
        return verify_password_change(request.user, method=request.json.method or 'password',
                                      old_password=request.json.old_password,
                                      challenge_id=request.json.challenge_id, code=request.json.code)


class PasswordCodeView(View):
    @auth.require_user
    @analyse.json(UserPasswordRecoveryParams.channel)
    def post(self, request: Request):
        return _send_password_code(request.user, request.json.channel)


class PasswordRecoveryLookupView(View):
    @analyse.json(
        UserPasswordRecoveryParams.slug,
        UserPasswordRecoveryParams.name,
    )
    def post(self, request: Request):
        space = Space.get_by_slug(request.json.slug)
        user = UserPasswordRecoveryChallenge.find_user(space, request.json.name)
        return dict(channels=UserPasswordRecoveryChallenge.recovery_channels(user))


class PasswordRecoveryCodeView(View):
    @analyse.json(
        UserPasswordRecoveryParams.slug,
        UserPasswordRecoveryParams.name,
        UserPasswordRecoveryParams.channel,
    )
    def post(self, request: Request):
        space = Space.get_by_slug(request.json.slug)
        user = UserPasswordRecoveryChallenge.find_user(space, request.json.name)
        return _send_password_code(user, request.json.channel)


def _send_password_code(user, channel):
    challenge = UserPasswordRecoveryChallenge.issue(user, channel)
    expire_minutes = UserPasswordRecoveryChallenge.CODE_EXPIRE_SECONDS // 60
    title = verification_title('password_recovery', user.language)
    try:
        if challenge.channel == UserNotificationChoice.EMAIL:
            send_verification_mail(
                challenge.target, code=challenge.code, time=expire_minutes,
                title=title, language=user.language, recipient_name=user.name,
            )
        elif challenge.channel == UserNotificationChoice.SMS:
            send_verification_sms(
                challenge.target, code=challenge.code, time=expire_minutes,
                title=title, language=user.language,
            )
        else:
            raise UserErrors.PASSWORD_RECOVERY_CHANNEL_INVALID
    except NotificatorAPIError as error:
        challenge.used_at = timezone.now()
        challenge.save(update_fields=['used_at'])
        raise UserErrors.CONTACT_SEND_FAILED(details=error)
    return dict(challenge_id=challenge.id, expires_in=UserPasswordRecoveryChallenge.CODE_EXPIRE_SECONDS)


class PasswordRecoveryVerifyView(View):
    @analyse.json(
        UserPasswordRecoveryParams.challenge_id,
        UserPasswordRecoveryParams.code,
    )
    def post(self, request: Request):
        challenge = UserPasswordRecoveryChallenge.verify_code(
            request.json.challenge_id,
            request.json.code,
        )
        return dict(
            reset_token=challenge.reset_token,
            expires_in=UserPasswordRecoveryChallenge.RESET_EXPIRE_SECONDS,
        )


class PasswordRecoveryResetView(View):
    @analyse.json(
        UserPasswordRecoveryParams.reset_token,
        UserPasswordRecoveryParams.new_password,
    )
    def post(self, request: Request):
        UserPasswordRecoveryChallenge.reset_password(
            request.json.reset_token,
            request.json.new_password,
        )
        return OK


class ContactVerificationCodeRequestView(View):
    @auth.require_user
    @analyse.json(
        UserContactVerificationCodeParams.channel,
        UserContactVerificationCodeParams.target,
    )
    def post(self, request: Request):
        _require_password_enabled(request.user)
        channel = request.json.channel
        code_obj = UserContactVerificationCode.issue(
            user=request.user,
            channel=channel,
            target=request.json.target,
        )
        title = verification_title('contact', request.user.language)
        expire_minutes = UserContactVerificationCode.EXPIRE_SECONDS // 60
        try:
            if channel == UserNotificationChoice.EMAIL:
                send_verification_mail(
                    code_obj.target,
                    code=code_obj.code,
                    time=expire_minutes,
                    title=title,
                    language=request.user.language,
                    recipient_name=request.user.name,
                )
            elif channel == UserNotificationChoice.SMS:
                send_verification_sms(
                    code_obj.target,
                    code=code_obj.code,
                    time=expire_minutes,
                    title=title,
                    language=request.user.language,
                )
            else:
                raise UserErrors.CONTACT_CHANNEL_INVALID
        except NotificatorAPIError as e:
            raise UserErrors.CONTACT_SEND_FAILED(details=e)
        return dict(expires_in=UserContactVerificationCode.EXPIRE_SECONDS)


class ContactBindingConfirmView(View):
    @auth.require_user
    @analyse.json(
        UserContactVerificationCodeParams.channel,
        UserContactVerificationCodeParams.target,
        UserContactVerificationCodeParams.code,
    )
    def post(self, request: Request):
        _require_password_enabled(request.user)
        channel = request.json.channel
        target = request.json.target
        verification = UserContactVerificationCode.verify(
            user=request.user,
            channel=channel,
            target=target,
            code=request.json.code,
        )
        request.user.bind_contact(channel=channel, target=verification.target)
        if channel == UserNotificationChoice.EMAIL:
            NotificationPreference.set_preference(
                user=request.user,
                channel=UserNotificationChoice.EMAIL,
                enabled=True,
            )
        return request.user.json_me()


def _qq_identity_payload(user):
    identity = QQIdentity.objects.filter(user=user).first()
    return dict(
        available=user.space.qq_binding_available,
        bound=identity is not None and identity.verified_at is not None,
        qq=identity.qq if identity is not None else None,
        verified_at=identity.verified_at.timestamp() if identity and identity.verified_at else None,
        email_qq=_verified_email_qq(user),
    )


def _verified_email_qq(user):
    if user.email_verified_at is None or not user.email:
        return None
    local, separator, domain = user.email.strip().lower().partition('@')
    if separator != '@' or domain != 'qq.com' or not local.isdigit() or not 5 <= len(local) <= 20:
        return None
    return local


class QQIdentityView(View):
    @auth.require_user
    def get(self, request: Request):
        return _qq_identity_payload(request.user)

    @auth.require_user
    @analyse.json(QQIdentityParams.qq, QQIdentityParams.code)
    def post(self, request: Request):
        _require_password_enabled(request.user)
        request.user.space.require_qq_binding_enabled()
        target = f'{request.json.qq}@qq.com'
        with transaction.atomic():
            verification = UserContactVerificationCode.verify(
                user=request.user,
                channel=UserNotificationChoice.EMAIL,
                target=target,
                code=request.json.code,
            )
            claim_qq_identity(request.user, request.json.qq, verified_at=verification.used_at)
        return _qq_identity_payload(request.user)


class QQIdentityFromVerifiedEmailView(View):
    @auth.require_user
    def post(self, request: Request):
        _require_password_enabled(request.user)
        request.user.space.require_qq_binding_enabled()
        qq = _verified_email_qq(request.user)
        if qq is None:
            raise UserErrors.QQ_EMAIL_BINDING_UNAVAILABLE
        claim_qq_identity(request.user, qq, verified_at=request.user.email_verified_at)
        return _qq_identity_payload(request.user)


class QQIdentityCodeView(View):
    @auth.require_user
    @analyse.json(QQIdentityParams.qq)
    def post(self, request: Request):
        _require_password_enabled(request.user)
        request.user.space.require_qq_binding_enabled()
        target = f'{request.json.qq}@qq.com'
        code_obj = UserContactVerificationCode.issue(
            user=request.user,
            channel=UserNotificationChoice.EMAIL,
            target=target,
        )
        try:
            send_verification_mail(
                code_obj.target,
                code=code_obj.code,
                time=UserContactVerificationCode.EXPIRE_SECONDS // 60,
                title=verification_title('contact', request.user.language),
                language=request.user.language,
                recipient_name=request.user.name,
            )
        except NotificatorAPIError as error:
            raise UserErrors.CONTACT_SEND_FAILED(details=error)
        return dict(
            expires_in=UserContactVerificationCode.EXPIRE_SECONDS,
            target=code_obj.target,
        )


class ContactUnbindView(View):
    @auth.require_user
    @analyse.json(
        UserContactUnbindParams.channel,
        UserContactUnbindParams.code,
    )
    def delete(self, request: Request):
        channel = request.json.channel
        verification = None
        if channel in (UserNotificationChoice.EMAIL, UserNotificationChoice.SMS):
            target = request.user.email if channel == UserNotificationChoice.EMAIL else request.user.phone
            if not target:
                raise UserErrors.CONTACT_NOT_BOUND
            verification = UserContactVerificationCode.verify(
                user=request.user,
                channel=channel,
                target=target,
                code=request.json.code,
            )
        request.user.unbind_contact(channel, verification=verification)
        return request.user.json_me()


class WelcomeMessagesView(View):
    @auth.require_user
    def get(self, request: Request):
        from Message.models import WelcomeMessageTemplate

        return WelcomeMessageTemplate.payload_for(request.user, request=request)

    @auth.require_user
    @analyse.json(UserParams.welcome_messages)
    def post(self, request: Request):
        _require_password_enabled(request.user)
        from Message.models import WelcomeMessageTemplate

        messages = request.json().get('messages')
        text = '\n'.join(
            str(item.get('content') or '').strip()
            for item in (messages or [])
            if isinstance(item, dict) and item.get('type') == 0
        )
        check_user_text(request, text, ContentSafetyScene.COMMENT)
        WelcomeMessageTemplate.replace_for(request.user, messages)
        return WelcomeMessageTemplate.payload_for(request.user, request=request)


class UserNameView(View):
    @auth.require_user
    @analyse.json(UserParams.name)
    def post(self, request: Request):
        _require_profile_edit_enabled(request.user)
        check_user_text(request, request.json.name, ContentSafetyScene.PROFILE, nickname=request.json.name)
        request.user.set_name(request.json.name)
        return request.user.json_me()


class UserSignatureView(View):
    @auth.require_user
    @analyse.json(UserParams.signature)
    def post(self, request: Request):
        from Chat.models import Chat, ChatMemberStatusChoice, ChatTypeChoice
        from User.models import User
        _require_profile_edit_enabled(request.user)
        signature = request.json.signature
        if signature:
            check_user_text(request, signature, ContentSafetyScene.PROFILE)
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            if user.signature != signature:
                user.signature = signature
                user.save(update_fields=['signature'])
                chats = Chat.objects.filter(chat_members__user=user, chat_members__status=ChatMemberStatusChoice.ACTIVE,
                    chat_type=ChatTypeChoice.DIRECT, is_deleted=False, space_id=user.space_id)
                for chat in chats:
                    chat._emit_state_changed()
        return user.json_me()


class AvatarPresetView(View):
    @auth.require_user
    @analyse.json(UserParams.avatar_preset_id)
    def post(self, request: Request):
        request.user.set_preset_avatar(request.json.avatar_preset_id)
        return request.user.dictify('avatar_type', 'avatar_uri', 'avatar_cache_key')


class AvatarCustomUploadView(View):
    @auth.require_user
    @analyse.json(
        UserParams.avatar_file_name,
        UserParams.avatar_content_type,
    )
    def post(self, request: Request):
        _require_profile_edit_enabled(request.user)
        request.user.require_capability('menu.profile.avatar.custom')
        return issue_avatar_upload(
            file_name=request.json.file_name,
            content_type=request.json.content_type,
        )


class AvatarCustomView(View):
    @auth.require_user
    @analyse.json(UserParams.avatar_key)
    def post(self, request: Request):
        _require_profile_edit_enabled(request.user)
        key = validate_avatar_key(request.json.key)
        request.user.set_custom_avatar(avatar_uri_for_key(key))
        return request.user.dictify('avatar_type', 'avatar_uri', 'avatar_cache_key')


class ChatBackgroundUploadView(View):
    @auth.require_user
    @analyse.json(
        UserParams.avatar_file_name,
        UserParams.avatar_content_type,
    )
    def post(self, request: Request):
        request.user.require_capability('menu.personalization.background.use.custom')
        return issue_chat_background_upload(
            file_name=request.json.file_name,
            content_type=request.json.content_type,
        )


class ChatBackgroundView(View):
    @auth.require_user
    @analyse.json(
        UserParams.chat_background_theme,
        UserParams.chat_background_key,
    )
    def post(self, request: Request):
        from User.home_city import WEATHER_BACKGROUND_STYLES

        theme = request.json.chat_background_theme
        uri = ''
        if theme == 'custom':
            key = validate_chat_background_key(request.json.chat_background_key)
            uri = avatar_uri_for_key(key)
        if theme in WEATHER_BACKGROUND_STYLES:
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=request.user.pk)
                user.set_chat_background(theme)
        else:
            user = request.user.set_chat_background(theme, uri)
        return user.json_me()


class UserPersonalizationView(View):
    @auth.require_user
    @analyse.json(
        UserParams.chat_bubble_style,
        UserParams.avatar_frame_style,
        UserParams.statement_card_style,
        UserParams.show_self_avatar,
        UserParams.profile_card_theme,
        UserParams.record_shop_singer,
    )
    def post(self, request: Request):
        from Activity.record_shop import set_equipped_singer

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            bubble_changed = user.chat_bubble_style != request.json.chat_bubble_style
            user.set_personalization(
                chat_bubble_style=request.json.chat_bubble_style,
                avatar_frame_style=request.json.avatar_frame_style,
                statement_card_style=request.json.statement_card_style,
                show_self_avatar=request.json.show_self_avatar,
                profile_card_theme=request.json.profile_card_theme,
            )
            singer = request.json.record_shop_singer
            if singer is not None or bubble_changed:
                set_equipped_singer(user, singer if singer is not None else '')
        return user.json_me()


class UserLanguagePreferenceView(View):
    @auth.require_user
    @analyse.json(
        UserParams.language_preference,
        UserParams.system_language,
    )
    def post(self, request: Request):
        request.user.set_language_preference(
            request.json.language_preference,
            system_language=request.json.system_language,
        )
        return request.user.json_me()
