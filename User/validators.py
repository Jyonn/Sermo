import string

from django.utils.translation import gettext_lazy as _

from smartdjango import Error, Code
from User.growth import MUSIC_PROFILE_UNLOCK_LEVELS, RETIRED_AVATAR_FRAMES, RETIRED_PROFILE_CARDS
from User.home_city import WEATHER_BACKGROUND_STYLES, WEATHER_FRAME_STYLES
from utils.space_slug import is_reserved_space_slug


@Error.register
class UserErrors:
    ANONYMOUS_PERSONA_SCOPE_INVALID = Error(message=_('Choose a group chat or statement'), code=Code.BadRequest)
    ANONYMOUS_PERSONA_EXPIRED = Error(message=_('The anonymous identity has expired'), code=Code.Forbidden)
    ANONYMOUS_PERSONA_UNAVAILABLE = Error(message=_('All anonymous identities are currently in use'), code=Code.Forbidden)
    NOT_EXISTS = Error(message=_('User ({attr}={value}) does not exist'), code=Code.NotFound)
    EXISTS = Error(message=_('User already exists'), code=Code.BadRequest)
    EMPTY_NAME = Error(message=_('Name cannot be empty'), code=Code.BadRequest)
    NAME_TOO_LONG = Error(
        message=_('Nickname cannot exceed {max_length} characters'), code=Code.BadRequest,
    )
    INTERVAL_TOO_SMALL = Error(message=_('Interval should be greater than {offline_interval} minutes'), code=Code.BadRequest)
    PASSWORD_TOO_SHORT = Error(message=_('Password should be at least {password_length} characters long'), code=Code.BadRequest)
    PASSWORD_ERROR = Error(message=_('Password error'), code=Code.BadRequest)
    OLD_PASSWORD_REQUIRED = Error(message=_('old_password is required'), code=Code.BadRequest)
    PASSWORD_LENGTH_INVALID = Error(message=_('Password must contain 6 to 128 characters'), code=Code.BadRequest)
    OFFICIAL_PASSWORD_WEAK = Error(message=_('Use 10 to 32 characters and at least three of uppercase, lowercase, digits and symbols; avoid common passwords'), code=Code.BadRequest)
    PASSWORD_NOT_SET = Error(message=_('Password is not set'), code=Code.Forbidden)
    SPACE_IN_NAME = Error(message=_('Name cannot contain spaces'), code=Code.BadRequest)
    SPACE_SLUG_TOO_SHORT = Error(message=_('Space slug should be at least {min_length} characters long'), code=Code.BadRequest)
    SPACE_SLUG_INVALID = Error(message=_('Space slug can only contain lowercase letters, numbers and hyphens'), code=Code.BadRequest)
    PASSWORD_REQUIRED = Error(message=_('Nickname is already taken, password required'), code=Code.BadRequest)
    NEW_USER_CONFIRMATION_REQUIRED = Error(message=_('Confirm the nickname before creating a new account'), code=Code.BadRequest)
    NEW_USER_NAME_TAKEN = Error(message=_('This nickname is now taken; sign in or choose another'), code=Code.BadRequest)
    ACCOUNT_DELETE_PASSWORD_REQUIRED = Error(message=_('Password is required to delete account'), code=Code.BadRequest)
    ACCOUNT_DELETE_NAME_CONFIRMATION_REQUIRED = Error(message=_('Name confirmation is required to delete account'), code=Code.BadRequest)
    ACCOUNT_DELETE_NAME_CONFIRMATION_MISMATCH = Error(message=_('Name confirmation does not match'), code=Code.BadRequest)
    SPACE_SLUG_REQUIRED = Error(message=_('Space slug is required'), code=Code.BadRequest)
    SPACE_SLUG_TAKEN = Error(message=_('Space slug is already taken'), code=Code.BadRequest)
    SPACE_SLUG_RESERVED = Error(message=_('Space slug is reserved'), code=Code.BadRequest)
    USER_DELETED = Error(message=_('User has been deleted'), code=Code.BadRequest)
    USER_OFFICIAL_REMOVE_FORBIDDEN = Error(message=_('Official account cannot be removed'), code=Code.BadRequest)
    USER_FORBIDDEN = Error(message=_('User does not belong to this space'), code=Code.Forbidden)
    SPACE_FORBIDDEN = Error(message=_('Users are not in the same space'), code=Code.Forbidden)
    SPACE_MEMBER_LIMIT_REACHED = Error(message=_('This space has reached its member limit'), code=Code.BadRequest)
    LANGUAGE_INVALID = Error(message=_('Unsupported language'), code=Code.BadRequest)
    WECHAT_LOGIN_CODE_INVALID = Error(message=_('Invalid WeChat login code'), code=Code.BadRequest)
    WECHAT_LOGIN_FAILED = Error(message=_('WeChat login failed'), code=Code.InternalServerError)
    WECHAT_ONBOARDING_TICKET_INVALID = Error(message=_('Invalid WeChat onboarding ticket'), code=Code.BadRequest)
    WECHAT_ONBOARDING_TICKET_EXPIRED = Error(message=_('WeChat onboarding ticket expired'), code=Code.BadRequest)
    WECHAT_EXISTING_ACCOUNT_PASSWORD_REQUIRED = Error(message=_('Existing account must have a password before WeChat can be linked'), code=Code.Forbidden)
    WECHAT_ACCOUNT_ALREADY_LINKED = Error(message=_('This account is already linked to another WeChat account'), code=Code.BadRequest)
    WECHAT_MINIPROGRAM_NOT_CONFIGURED = Error(
        message=_('WeChat Mini Program login is not configured'), code=Code.InternalServerError,
    )
    WECHAT_WEB_LOGIN_PASSWORD_REQUIRED = Error(
        message=_('Set a password in the WeChat Mini Program before signing in on the web'),
        code=Code.Forbidden,
    )
    WELCOME_MESSAGE_EMPTY = Error(message=_('Welcome message cannot be empty'), code=Code.BadRequest)
    WELCOME_MESSAGE_TOO_LONG = Error(message=_('Welcome message is too long'), code=Code.BadRequest)
    WELCOME_MESSAGES_INVALID = Error(message=_('Invalid welcome message template'), code=Code.BadRequest)
    WELCOME_MESSAGES_LIMIT = Error(message=_('Welcome message limit reached'), code=Code.BadRequest)
    WELCOME_MESSAGES_DELETE_FIRST = Error(message=_('Delete welcome messages down to your current limit before adding new ones'), code=Code.BadRequest)
    CONTACT_CODE_INVALID = Error(message=_('Invalid contact verification code'), code=Code.BadRequest)
    CONTACT_CODE_EXPIRED = Error(message=_('Contact verification code expired'), code=Code.BadRequest)
    CONTACT_CODE_TOO_FREQUENT = Error(message=_('Please wait before requesting another contact verification code'), code=Code.BadRequest)
    CONTACT_CHANNEL_INVALID = Error(message=_('Invalid contact channel'), code=Code.BadRequest)
    CONTACT_SEND_FAILED = Error(message=_('Failed to send contact verification message'), code=Code.InternalServerError)
    INSTANT_ENDPOINT_INVALID = Error(message=_('Invalid instant notification endpoint'), code=Code.BadRequest)
    INSTANT_ENDPOINT_CODE_INVALID = Error(message=_('Invalid or expired instant notification verification code'), code=Code.BadRequest)
    CONTACT_ALREADY_BOUND = Error(message=_('Contact is already bound in this space'), code=Code.BadRequest)
    CONTACT_NOT_BOUND = Error(message=_('Contact is not bound'), code=Code.BadRequest)
    CONTACT_UNBIND_TARGET_MISMATCH = Error(message=_('Contact verification target does not match current binding'), code=Code.BadRequest)
    CONTACT_UNBIND_TOO_FREQUENT = Error(message=_('Contact cannot be unbound again until {available_at}'), code=Code.BadRequest)
    QQ_EMAIL_BINDING_UNAVAILABLE = Error(
        message=_('A verified numeric QQ email is required'), code=Code.BadRequest,
    )
    PRIVATE_ACCOUNT_CONTACTS_REQUIRED = Error(message=_('Verified phone is required for a private account'), code=Code.BadRequest)
    ACCOUNT_SWITCH_FORBIDDEN = Error(message=_('Account switch is not allowed'), code=Code.Forbidden)
    ACCOUNT_SWITCH_TICKET_INVALID = Error(message=_('Invalid account switch ticket'), code=Code.BadRequest)
    ACCOUNT_SWITCH_TICKET_EXPIRED = Error(message=_('Account switch ticket expired'), code=Code.BadRequest)
    OFFICIAL_LOGIN_TICKET_INVALID = Error(message=_('Invalid official login ticket'), code=Code.BadRequest)
    OFFICIAL_LOGIN_TICKET_EXPIRED = Error(message=_('Official login ticket expired'), code=Code.BadRequest)
    AVATAR_PRESET_INVALID = Error(message=_('Invalid avatar preset id'), code=Code.BadRequest)
    AVATAR_STORAGE_NOT_CONFIGURED = Error(message=_('Avatar storage is not configured'), code=Code.InternalServerError)
    AVATAR_FILE_TYPE_INVALID = Error(message=_('Invalid avatar image type'), code=Code.BadRequest)
    AVATAR_KEY_INVALID = Error(message=_('Invalid avatar key'), code=Code.BadRequest)
    AVATAR_DELETE_FAILED = Error(message=_('Failed to delete previous avatar'), code=Code.InternalServerError)
    CHAT_BACKGROUND_FILE_TYPE_INVALID = Error(message=_('Invalid chat background image type'), code=Code.BadRequest)
    CHAT_BACKGROUND_KEY_INVALID = Error(message=_('Invalid chat background key'), code=Code.BadRequest)
    CHAT_BACKGROUND_THEME_INVALID = Error(message=_('Invalid chat background theme'), code=Code.BadRequest)
    HOME_CITY_REQUIRED = Error(message=_('Set your city before saving weather appearances'), code=Code.BadRequest)
    PERSONALIZATION_INVALID = Error(message=_('Invalid personalization option'), code=Code.BadRequest)
    PERSONALIZATION_UNAVAILABLE = Error(message=_('This personalization option is no longer available'), code=Code.Forbidden)
    PERSONALIZATION_NOT_OWNED = Error(message=_('This personalization item has not been unlocked'), code=Code.Forbidden)
    CITY_BUBBLE_CHECKIN_REQUIRED = Error(message=_('Check in to {region} to unlock this city bubble'), code=Code.Forbidden)
    WEB_PUSH_SUBSCRIPTION_INVALID = Error(message=_('Invalid web push subscription'), code=Code.BadRequest)
    NOTIFICATION_THRESHOLD_INVALID = Error(
        message=_('Email notification threshold must be one of: {options} minutes'),
        code=Code.BadRequest,
    )
    EMAIL_NOT_VERIFIED = Error(message=_('Email is not verified'), code=Code.Forbidden)
    GESTURE_LOCK_PAYLOAD_INVALID = Error(message=_('Invalid gesture lock payload'), code=Code.BadRequest)
    GROWTH_LEVEL_REQUIRED = Error(message=_('Level {level} is required for this feature'), code=Code.Forbidden)
    GROWTH_ACKNOWLEDGEMENT_INVALID = Error(message=_('Growth level acknowledgement is out of sequence'), code=Code.BadRequest)
    GROWTH_REPORT_LOCKED = Error(message=_('Growth report unlocks at level 16'), code=Code.Forbidden)
    FEATURE_DISCOVERY_INVALID = Error(message=_('Invalid feature discovery'), code=Code.BadRequest)
    PERMANENT_VIP_NOT_ELIGIBLE = Error(message=_('Permanent VIP requirements are not met'), code=Code.Forbidden)
    PERMANENT_VIP_PHONE_LIMIT = Error(message=_('This phone number already has a permanent VIP account below LV9'), code=Code.Forbidden)
    PERMANENT_VIP_CAMPAIGN_FULL = Error(message=_('Permanent VIP campaign is full'), code=Code.BadRequest)
    NICKNAME_CHANGE_COOLDOWN = Error(message=_('Nickname can be changed again at {available_at}'), code=Code.BadRequest)
    PASSWORD_RECOVERY_UNAVAILABLE = Error(message=_('Password recovery is unavailable for this account'), code=Code.BadRequest)
    PASSWORD_RECOVERY_CHANNEL_INVALID = Error(message=_('Invalid password recovery channel'), code=Code.BadRequest)
    PASSWORD_RECOVERY_TOO_FREQUENT = Error(message=_('Please wait before requesting another recovery code'), code=Code.BadRequest)
    PASSWORD_RECOVERY_CODE_INVALID = Error(message=_('Invalid password recovery code'), code=Code.BadRequest)
    PASSWORD_RECOVERY_CODE_EXPIRED = Error(message=_('Password recovery code expired'), code=Code.BadRequest)
    PASSWORD_RECOVERY_ATTEMPTS_EXCEEDED = Error(message=_('Too many password recovery attempts'), code=Code.BadRequest)
    PASSWORD_RECOVERY_TOKEN_INVALID = Error(message=_('Invalid password reset token'), code=Code.BadRequest)
    PASSWORD_RECOVERY_TOKEN_EXPIRED = Error(message=_('Password reset token expired'), code=Code.BadRequest)


class UserValidator:
    OFFLINE_MIN_INTERVAL = 5
    PASSWORD_MIN_LENGTH = 6
    PASSWORD_MAX_LENGTH = 64
    DESCRIPTION_MAX_LENGTH = 100
    SALT_MAX_LENGTH = 32
    NAME_MAX_LENGTH = 20
    NICKNAME_MAX_LENGTH = 8
    SPACE_SLUG_MAX_LENGTH = 15
    SPACE_SLUG_MIN_LENGTH = 3
    SPACE_SLUG_RANDOM_LENGTH = 5
    WELCOME_MESSAGE_MAX_LENGTH = 500
    PLAZA_GREETING_MAX_LENGTH = 30
    LANGUAGE_MAX_LENGTH = 16
    DEFAULT_LANGUAGE = 'en'
    SUPPORTED_LANGUAGES = {'en', 'zh-CN', 'zh-TW', 'ja', 'ko', 'es'}
    LANGUAGE_PREFERENCES = {'system', *SUPPORTED_LANGUAGES}
    LANGUAGE_ALIASES = {
        'en': 'en',
        'en-us': 'en',
        'en_us': 'en',
        'zh-cn': 'zh-CN',
        'zh_cn': 'zh-CN',
        'zh': 'zh-CN',
        'zh-sg': 'zh-CN',
        'zh-hans': 'zh-CN',
        'zh-tw': 'zh-TW',
        'zh-hk': 'zh-TW',
        'zh-mo': 'zh-TW',
        'zh-hant': 'zh-TW',
        'ja': 'ja',
        'ja-jp': 'ja',
        'ko': 'ko',
        'ko-kr': 'ko',
        'es': 'es',
    }
    AVATAR_PRESET_MIN_ID = 1
    AVATAR_PRESET_MAX_ID = 36
    CHAT_BACKGROUND_THEMES = {
        'default', 'paper', 'mint', 'comic', 'bauhaus', 'dragon', 'zen', 'mosaic', 'newsprint',
        'aurora-sky', 'hologram', 'frienden-night', 'frienden-garden', 'starry-night', 'noir-film', 'custom', 'explorer-duality',
    } | WEATHER_BACKGROUND_STYLES
    PERSONALIZATION_OPTIONS = {
        'chat_bubble_style': {
            'default', 'comic', 'vip', 'zen', 'hero', 'dragon', 'bauhaus', 'mosaic',
            'typewriter', 'newspaper', 'receipt', 'liquid-glass', 'niko', 'fufu', 'xiaobai',
            'baxian-lv', 'baxian-zhongli', 'baxian-he',
            'city-jdz', 'city-shanghai', 'city-nyc', 'city-beijing', 'explorer-ai',
        },
        'avatar_frame_style': {
            'none', 'orbit', 'aurora', 'polaroid', 'papercut', 'mechanical',
            'niko-run', 'fufu-wave', 'xiaobai-run', 'vip', 'spider-web', 'explorer-conan',
        } | WEATHER_FRAME_STYLES,
        'statement_card_style': {
            'default', 'editorial', 'mosaic', 'hero', 'comic', 'receipt', 'vip', 'niko', 'fufu',
        },
        'profile_card_theme': {'default', 'level-12', 'vip', 'spider-city', 'explorer-romance'} | MUSIC_PROFILE_UNLOCK_LEVELS.keys(),
    }
    GESTURE_LOCK_MIN_MINUTES = 1
    GESTURE_LOCK_MAX_MINUTES = 30

    @staticmethod
    def name(value):
        if value.strip() != value:
            raise UserErrors.SPACE_IN_NAME
        if not value:
            raise UserErrors.EMPTY_NAME

    @classmethod
    def nickname(cls, value):
        cls.name(value)
        if len(value) > cls.NICKNAME_MAX_LENGTH:
            raise UserErrors.NAME_TOO_LONG(max_length=cls.NICKNAME_MAX_LENGTH)
        return value

    @classmethod
    def offline_notification_interval(cls, value):
        if value < cls.OFFLINE_MIN_INTERVAL:
            raise UserErrors.INTERVAL_TOO_SMALL(offline_interval=cls.OFFLINE_MIN_INTERVAL)

    @classmethod
    def password(cls, value):
        if len(value) < cls.PASSWORD_MIN_LENGTH:
            raise UserErrors.PASSWORD_TOO_SHORT(password_length=cls.PASSWORD_MIN_LENGTH)

    @classmethod
    def space_slug(cls, value):
        if len(value) < cls.SPACE_SLUG_MIN_LENGTH:
            raise UserErrors.SPACE_SLUG_TOO_SHORT(min_length=cls.SPACE_SLUG_MIN_LENGTH)
        allow_string = string.ascii_lowercase + string.digits + '-'
        if not all(c in allow_string for c in value):
            raise UserErrors.SPACE_SLUG_INVALID

    @classmethod
    def normalize_language(cls, value):
        raw = (value or cls.DEFAULT_LANGUAGE).strip()
        if not raw:
            return cls.DEFAULT_LANGUAGE
        lower = raw.lower().replace('_', '-')
        if lower in cls.LANGUAGE_ALIASES:
            return cls.LANGUAGE_ALIASES[lower]
        if lower.startswith('zh-hant-'):
            return 'zh-TW'
        if lower.startswith('zh-hans-'):
            return 'zh-CN'
        for prefix in ('en', 'ja', 'ko', 'es'):
            if lower.startswith(f'{prefix}-'):
                return prefix
        return raw

    @classmethod
    def language(cls, value):
        normalized = cls.normalize_language(value)
        if normalized not in cls.SUPPORTED_LANGUAGES:
            raise UserErrors.LANGUAGE_INVALID
        return normalized

    @classmethod
    def language_preference(cls, value):
        raw = (value or 'system').strip()
        if raw == 'system':
            return raw
        normalized = cls.normalize_language(raw)
        if normalized not in cls.LANGUAGE_PREFERENCES:
            raise UserErrors.LANGUAGE_INVALID
        return normalized

    @classmethod
    def welcome_message(cls, value):
        # Kept for historical migration 0004 and validation of the archive only.
        message = (value or '').strip()
        if not message:
            raise UserErrors.WELCOME_MESSAGE_EMPTY
        if len(message) > cls.WELCOME_MESSAGE_MAX_LENGTH:
            raise UserErrors.WELCOME_MESSAGE_TOO_LONG
        return message

    @classmethod
    def avatar_preset_id(cls, value):
        preset_id = int(value)
        if not (cls.AVATAR_PRESET_MIN_ID <= preset_id <= cls.AVATAR_PRESET_MAX_ID):
            raise UserErrors.AVATAR_PRESET_INVALID
        return preset_id

    @classmethod
    def chat_background_theme(cls, value):
        theme = (value or '').strip().lower()
        if theme not in cls.CHAT_BACKGROUND_THEMES:
            raise UserErrors.CHAT_BACKGROUND_THEME_INVALID
        return theme

    @classmethod
    def personalization(cls, field, value):
        normalized = (value or '').strip().lower()
        if field == 'avatar_frame_style' and normalized in RETIRED_AVATAR_FRAMES:
            return 'none'
        if field == 'profile_card_theme' and normalized in RETIRED_PROFILE_CARDS:
            return 'default'
        if normalized not in cls.PERSONALIZATION_OPTIONS[field]:
            raise UserErrors.PERSONALIZATION_INVALID
        return normalized
