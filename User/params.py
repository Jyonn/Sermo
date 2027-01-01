import re

from django.utils.translation import gettext_lazy as _
from smartdjango import Params, Validator

from User.models import (
    User,
    SquareCommentMode,
    UserNotificationChoice,
    NotificationPreference,
    NotificationAudienceChoice,
    UserGestureLockPreference,
    UserWebReminderPreference,
    UserContactVerificationCode,
    WebPushSubscription,
)
from User.validators import UserErrors
from User.qq_identity import normalize_qq


class UserParams(metaclass=Params):
    model_class = User

    user_id = Validator('user_id', final_name='user').to(int).to(User.index)
    admin_user_id = Validator('user_id', final_name='user').to(int).to(User.index_any)
    name: Validator
    signature = Validator('signature').bool(
        lambda value: isinstance(value, str) and len(value) <= 80 and not any(ord(char) < 32 or ord(char) == 127 for char in value),
        message=_('Signature must be a single line of at most 80 characters'),
    ).to(lambda value: value.strip())
    lower_name: Validator
    password: Validator
    welcome_messages = Validator('messages').to(
        lambda value: value if isinstance(value, list) else (_ for _ in ()).throw(UserErrors.WELCOME_MESSAGES_INVALID)
    )
    avatar_preset_id = Validator('avatar_preset_id') \
        .to(int) \
        .to(User.validators.avatar_preset_id)
    avatar_key = Validator('key') \
        .to(str)
    avatar_file_name = Validator('file_name') \
        .to(str)
    avatar_content_type = Validator('content_type') \
        .to(str) \
        .null().default(None)
    chat_background_theme = Validator('theme', final_name='chat_background_theme') \
        .to(str) \
        .to(User.validators.chat_background_theme)
    chat_background_key = Validator('key', final_name='chat_background_key') \
        .to(str) \
        .null().default('')
    chat_bubble_style = Validator('chat_bubble_style').to(str).to(
        lambda value: User.validators.personalization('chat_bubble_style', value)
    )
    record_shop_singer = Validator('record_shop_singer').to(str).null().default(None)
    avatar_frame_style = Validator('avatar_frame_style').to(str).to(
        lambda value: User.validators.personalization('avatar_frame_style', value)
    )
    statement_card_style = Validator('statement_card_style').to(str).null().default(None).to(
        lambda value: User.validators.personalization('statement_card_style', value)
    )
    profile_card_theme = Validator('profile_card_theme').to(str).null().default(None).to(
        lambda value: User.validators.personalization('profile_card_theme', value)
    )
    show_self_avatar = Validator('show_self_avatar') \
        .null().default(None) \
        .to(lambda value: None if value is None else int(value)) \
        .bool(lambda value: value is None or value in (0, 1), message=_('invalid avatar display preference'))
    language = Validator('language') \
        .to(str) \
        .null().default(None) \
        .bool(lambda x: x is not None, message=_('language is required')) \
        .to(User.normalizers.language) \
        .exception(User.validators.language)
    language_preference = Validator('language_preference') \
        .to(str) \
        .to(User.validators.language_preference)
    system_language = Validator('system_language') \
        .to(str) \
        .to(User.normalizers.language) \
        .exception(User.validators.language)


class AuthParams(metaclass=Params):
    refresh = Validator('refresh') \
        .to(str) \
        .bool(lambda x: len(x) > 0, message=_('Empty refresh token'))
    renewal_id = Validator('renewal_id').null().default(None).bool(
        lambda value: value is None or (isinstance(value, str) and re.fullmatch(r'[a-f0-9]{32}', value) is not None),
        message=_('Invalid renewal identifier'),
    )
    account_user_id = Validator('user_id').to(int)
    switch_ticket = Validator('ticket').to(str).bool(lambda x: len(x.strip()) > 0, message=_('Empty account switch ticket'))


class WeChatMiniProgramAuthParams(metaclass=Params):
    code = Validator('code').to(str).to(lambda value: value.strip()).bool(
        lambda value: bool(value), message=_('Empty WeChat login code'),
    )
    nickname = Validator('nickname').to(str).null().default(None).to(
        lambda value: value.strip() if value else None,
    )
    language = Validator('language').to(str).null().default('zh-CN').to(User.normalizers.language).exception(
        User.validators.language,
    )
    space_slug = Validator('space_slug').to(str).null().default(None).to(
        lambda value: value.strip().lower() if value else None,
    )


class WeChatMiniProgramOnboardingParams(metaclass=Params):
    ticket = Validator('ticket').to(str).to(lambda value: value.strip()).bool(
        lambda value: bool(value), message=_('Empty WeChat onboarding ticket'),
    )
    mode = Validator('mode').to(str).to(lambda value: value.strip().lower()).bool(
        lambda value: value in ('new', 'existing'), message=_('Invalid WeChat onboarding mode'),
    )
    nickname = Validator('nickname').to(str).null().default(None).to(
        lambda value: value.strip() if value else None,
    )
    password = Validator('password').to(str).null().default(None)
    invite_code = Validator('invite_code').to(str).null().default(None).bool(lambda value: value is None or len(value) <= 32)
    join_receipt = Validator('join_receipt').to(str).null().default(None).bool(lambda value: value is None or len(value) == 64)
    language = Validator('language').to(str).null().default('zh-CN').to(User.normalizers.language).exception(
        User.validators.language,
    )


class UserPrivateAccountParams(metaclass=Params):
    enabled = Validator('enabled').to(int).bool(lambda x: x in (0, 1), message=_('enabled should be 0 or 1'))


class UserSquareCommentModeParams(metaclass=Params):
    mode = Validator('mode').bool(
        lambda value: isinstance(value, str) and value in SquareCommentMode.values,
        message=_('Invalid Square comment mode'),
    )


class UserGrowthEventParams(metaclass=Params):
    event = Validator('event').to(str).bool(
        lambda value: value == 'install_webapp',
        message=_('Invalid growth event'),
    )


class UserGrowthAcknowledgementParams(metaclass=Params):
    level = Validator('level').to(int).bool(
        lambda value: 1 <= value <= 18,
        message=_('Invalid growth level'),
    )


class UserFeatureDiscoveryParams(metaclass=Params):
    reward_id = Validator('reward_id').to(str).to(lambda value: value.strip()).bool(
        lambda value: 0 < len(value) <= 80,
        message=_('Invalid feature discovery'),
    )


class UserPasswordParams(metaclass=Params):
    old_password = UserParams.password.copy().rename('old_password', final_name='old_password') \
        .null().default(None)
    new_password = Validator('new_password').to(str)
    method = Validator('method').to(str).null().default('password')
    challenge_id = Validator('challenge_id').to(int).null().default(None)
    code = Validator('code').to(str).null().default(None)
    reset_token = Validator('reset_token').to(str).null().default(None)


class UserPasswordRecoveryParams(metaclass=Params):
    slug = Validator('slug').to(str).to(lambda value: value.strip().lower())
    name = Validator('name').to(str).to(lambda value: value.strip())
    channel = Validator('channel').to(int)
    challenge_id = Validator('challenge_id').to(int)
    code = Validator('code').to(str).to(lambda value: value.strip())
    reset_token = Validator('reset_token').to(str).to(lambda value: value.strip())
    new_password = UserParams.password.copy().rename('new_password', final_name='new_password')


class UserDeleteParams(metaclass=Params):
    expected_grace_days = Validator('expected_grace_days').to(int).null().default(None)
    password = Validator('password') \
        .to(str) \
        .null().default(None) \
        .to(lambda x: None if x is None else x.strip())
    name_confirmation = Validator('name_confirmation') \
        .to(str) \
        .null().default(None) \
        .to(lambda x: None if x is None else x.strip())


class NotificationPreferenceParams(metaclass=Params):
    model_class = NotificationPreference

    channel = Validator('channel') \
        .to(int) \
        .bool(
            lambda x: x in (

                UserNotificationChoice.EMAIL,
                UserNotificationChoice.SMS,
                UserNotificationChoice.BARK,
            ),
            message=_('Invalid notification channel')
        )
    enabled = Validator('enabled') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1), message=_('enabled should be 0 or 1'))
    offline_threshold_minutes = Validator('offline_threshold_minutes') \
        .to(int) \
        .null().default(None) \
        .bool(
            lambda x: x is None or 1 <= x <= 10080,
            message=_('Invalid offline notification threshold')
        )
    hide_message_content = Validator('hide_message_content') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1), message=_('hide_message_content should be 0 or 1'))
    open_chat_on_tap = Validator('open_chat_on_tap') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1), message=_('open_chat_on_tap should be 0 or 1'))
    bark_icon_mode = Validator('bark_icon_mode') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1, 2), message=_('bark_icon_mode should be 0, 1 or 2'))


class InstantNotificationEndpointParams(metaclass=Params):
    provider = Validator('provider').to(str).to(lambda value: value.strip().lower())
    target = Validator('target').to(str).to(lambda value: value.strip())
    secret = Validator('secret').to(str).null().default(None).to(
        lambda value: value.strip() if value else None
    )
    verification_id = Validator('verification_id').to(int)
    code = Validator('code').to(str).to(lambda value: value.strip())
    enabled = Validator('enabled').to(int).bool(
        lambda value: value in (0, 1), message=_('enabled should be 0 or 1')
    )


class NotificationTopicPreferenceParams(metaclass=Params):
    channel = Validator('channel').to(int).bool(
        lambda value: value in range(4), message=_('Invalid notification channel'),
    )
    topic = Validator('topic').to(int).bool(
        lambda value: value in range(1, 12), message=_('Invalid notification topic'),
    )
    audience = Validator('audience').to(int).bool(
        lambda value: value in (
            NotificationAudienceChoice.ANY,
            NotificationAudienceChoice.FRIEND,
            NotificationAudienceChoice.OTHER,
        ),
        message=_('Invalid notification audience'),
    )
    enabled = Validator('enabled').to(int).bool(
        lambda value: value in (0, 1), message=_('enabled should be 0 or 1'),
    )


class NotificationEventParams(metaclass=Params):
    statement_id = Validator('statement_id').to(int).null().default(None)


class UserWebReminderPreferenceParams(metaclass=Params):
    model_class = UserWebReminderPreference

    sound_enabled = Validator('sound_enabled') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1), message=_('sound_enabled should be 0 or 1'))
    title_enabled = Validator('title_enabled') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1), message=_('title_enabled should be 0 or 1'))


class UserGestureLockPreferenceParams(metaclass=Params):
    model_class = UserGestureLockPreference

    enabled = Validator('enabled') \
        .to(int) \
        .null().default(None) \
        .bool(lambda x: x is None or x in (0, 1), message=_('enabled should be 0 or 1'))
    pattern_hash = Validator('pattern_hash') \
        .to(str) \
        .null().default(None) \
        .to(lambda x: None if x is None else x.strip()) \
        .bool(lambda x: x is None or 0 < len(x) <= 128, message=_('Invalid gesture lock payload'))
    salt = Validator('salt') \
        .to(str) \
        .null().default(None) \
        .to(lambda x: None if x is None else x.strip()) \
        .bool(lambda x: x is None or 0 < len(x) <= 64, message=_('Invalid gesture lock payload'))
    lock_after_minutes = Validator('lock_after_minutes') \
        .to(int) \
        .null().default(None) \
        .bool(
            lambda x: x is None or User.validators.GESTURE_LOCK_MIN_MINUTES <= x <= User.validators.GESTURE_LOCK_MAX_MINUTES,
            message=_('lock_after_minutes should be between 1 and 30')
        )


class UserContactVerificationCodeParams(metaclass=Params):
    model_class = UserContactVerificationCode

    channel = NotificationPreferenceParams.channel.copy().bool(
        lambda x: x in (UserNotificationChoice.EMAIL, UserNotificationChoice.SMS),
        message=_('Invalid contact channel'),
    )
    target: Validator
    code: Validator


class UserContactUnbindParams(metaclass=Params):
    channel = NotificationPreferenceParams.channel.copy()
    code = UserContactVerificationCodeParams.code.copy().null().default(None)


class QQIdentityParams(metaclass=Params):
    qq = Validator('qq').to(str).to(normalize_qq)
    code = UserContactVerificationCodeParams.code.copy()


class WebPushSubscriptionParams(metaclass=Params):
    model_class = WebPushSubscription
    # Older clients cannot distinguish passive restoration from explicit consent.
    restore_only = Validator('restore_only').null().default(True).bool(lambda value: type(value) is bool)
    previous_endpoint = Validator('previous_endpoint').null().default('').to(str).bool(lambda value: len(value) <= 2048)

    endpoint = Validator('endpoint') \
        .to(str) \
        .to(lambda x: (x or '').strip()) \
        .bool(lambda x: 0 < len(x) <= 2048 and x.startswith('https://'), message=_('Invalid push endpoint'))
    p256dh = Validator('p256dh') \
        .to(str) \
        .to(lambda x: (x or '').strip()) \
        .bool(lambda x: 0 < len(x) <= 255, message=_('Invalid push key'))
    auth = Validator('auth') \
        .to(str) \
        .to(lambda x: (x or '').strip()) \
        .bool(lambda x: 0 < len(x) <= 255, message=_('Invalid push auth secret'))
    origin = Validator('origin') \
        .to(str) \
        .to(lambda x: (x or '').strip()) \
        .bool(lambda x: 0 < len(x) <= 255, message=_('Invalid push origin'))
