import datetime
import hashlib
import ipaddress
import logging
import math
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from urllib.parse import urlparse
from uuid import uuid4

from notificator import NotificatorAPIError
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import BigIntegerField, F, Max, OuterRef, Q, Subquery, TextChoices
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone, translation
from django.utils.crypto import get_random_string
from django.utils.translation import gettext as _
from pypinyin import lazy_pinyin
from smartdjango import models, Choice

from utils.global_settings import notificator
from utils.notificator_integration import notificator_locale, notificator_result_detail, send_reviewable_mail
from utils.email_layout import avatar_url as email_avatar_url, message_row as email_message_row, conversation_block, email_body, text as email_text
from utils.qiniu import (
    sign_private_download_url,
    delete_avatar_by_uri,
    build_avatar_display_uri,
    delete_chat_background_by_uri,
)
from User.validators import UserValidator, UserErrors
from User.growth import (
    ACTIVITY_PERSONALIZATION,
    DAILY_GROWTH_LIMIT,
    EVENT_RULES,
    FOUNDER_MEDAL_POINTS,
    FOUNDER_MEDAL_PREFIX,
    CAPABILITY_LEVEL_FALLBACKS,
    GROWTH_THRESHOLDS,
    LEVEL_REWARDS,
    MUSIC_PROFILE_UNLOCK_LEVELS,
    PERMANENT_VIP_RESOURCES,
    RESOURCE_REWARD_CATEGORIES,
    RETIRED_AVATAR_FRAMES,
    RETIRED_PROFILE_CARDS,
    WEEKLY_GROWTH_LIMIT,
    level_unlock_titles,
    resolve_event_rule,
)
from User.growth_notifications import record_growth_award
from utils import function


FRONTEND_BASE_URL = 'https://sermo.jyonn.space'
BARK_ENDPOINT_PATTERN = re.compile(r'^https://api\.day\.app/([^/?#\s]+)', re.IGNORECASE)
logger = logging.getLogger(__name__)

def _is_emoji_base(char):
    code = ord(char)
    return (
        0x1F000 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x1F1E6 <= code <= 0x1F1FF
        or code in (0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x3030, 0x303D, 0x3297, 0x3299)
    )


def extract_emojis(text):
    chars = list(text or '')
    result = []
    index = 0
    while index < len(chars):
        if not _is_emoji_base(chars[index]):
            index += 1
            continue
        token = chars[index]
        index += 1
        if 0x1F1E6 <= ord(token) <= 0x1F1FF and index < len(chars) and 0x1F1E6 <= ord(chars[index]) <= 0x1F1FF:
            token += chars[index]
            index += 1
        while index < len(chars):
            code = ord(chars[index])
            if code in (0xFE0E, 0xFE0F, 0x20E3) or 0x1F3FB <= code <= 0x1F3FF:
                token += chars[index]
                index += 1
                continue
            if code == 0x200D and index + 1 < len(chars) and _is_emoji_base(chars[index + 1]):
                token += chars[index] + chars[index + 1]
                index += 2
                continue
            break
        result.append(token)
    return result


def extract_emoji_counts(text):
    return Counter(extract_emojis(text))


def account_switch_phone_variants(value):
    phone = (value or '').strip()
    if not phone:
        return set()
    if phone.startswith('+86') and len(phone) > 3:
        return {phone, phone[3:]}
    if phone.startswith('86') and len(phone) > 2:
        return {phone, f'+{phone}', phone[2:]}
    if phone.startswith('+'):
        return {phone}
    return {phone, f'+86{phone}'}


def normalize_bark_endpoint(value):
    target = (value or '').strip()
    matched = BARK_ENDPOINT_PATTERN.match(target)
    if matched is None:
        return target
    return f'https://api.day.app/{matched.group(1)}'


class UserNotificationChoice(Choice):
    UNSET = 0
    EMAIL = 1
    SMS = 2
    BARK = 3


class InstantNotificationProviderChoice(Choice):
    BARK = 'bark'
    NTFY = 'ntfy'
    GOTIFY = 'gotify'
    PUSHDEER = 'pushdeer'


class UserAccountLevelChoice(Choice):
    BASIC = 0
    VERIFIED = 1


class UserAccountKindChoice(Choice):
    MEMBER = 'member'
    IMPORTED_PLACEHOLDER = 'imported_placeholder'


class UserRoleChoice(Choice):
    OFFICIAL = 0
    MEMBER = 1


class SquareCommentMode(TextChoices):
    PUBLIC = 'public', _('Public')
    FRIENDS = 'friends', _('Friends')


class UserAvatarTypeChoice(Choice):
    PRESET = 'preset'
    CUSTOM = 'custom'


class UserResourceTypeChoice(Choice):
    BACKGROUND = 'background'
    BUBBLE = 'bubble'
    FRAME = 'frame'
    STATEMENT = 'statement'
    IDENTITY = 'identity'
    VIP = 'vip'
    PROFILE = 'profile'


class UserResourceSourceChoice(Choice):
    GROWTH = 'growth'
    ACTIVITY = 'activity'
    VIP_CAMPAIGN = 'vip_campaign'
    SYSTEM = 'system'


class UserNormalizers:
    @staticmethod
    def name(value):
        return (value or '').strip()

    @staticmethod
    def lower_name(value):
        return UserNormalizers.name(value).lower()

    @staticmethod
    def language(value):
        return UserValidator.normalize_language(value)

class BirthdayLetter(models.Model):
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='birthday_letters')
    birthday_year = models.PositiveSmallIntegerField()
    occasion_date = models.DateField()
    source = models.CharField(max_length=16, choices=[('platform', 'platform'), ('space', 'space')])
    sender_name = models.CharField(max_length=100)
    written_by = models.CharField(max_length=254)
    title = models.CharField(max_length=80)
    body = models.TextField()
    opened_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'birthday_year', 'source'], name='unique_birthday_letter_source')]

    def envelope(self):
        return dict(letter_id=self.id, source=self.source, sender_name=self.sender_name, title=self.title, occasion=self.occasion_date.isoformat(),
                    opened_at=self.opened_at.timestamp() if self.opened_at else None,
                    updated_at=self.updated_at.timestamp())


class User(models.Model):
    HEARTBEAT_INTERVAL = datetime.timedelta(seconds=5)
    normalizers = UserNormalizers
    validators = UserValidator
    vldt = UserValidator
    MEMBER_WELCOME_MESSAGE_ZH = '我已同意你的好友申请，快来和我聊天吧～'
    MEMBER_WELCOME_MESSAGE_EN = 'I accepted your friend request. Come chat with me!'
    OFFICIAL_WELCOME_MESSAGE_ZH = '欢迎加入{space}！'
    OFFICIAL_WELCOME_MESSAGE_EN = 'Welcome to {space}!'
    DEFAULT_PLAZA_GREETING_ZH = '嗨，认识一下？'
    DEFAULT_PLAZA_GREETING_EN = 'Hi, nice to meet you.'
    AVATAR_PRESET_BASE_URI = 'https://sermo.jyonn.space/assets/avatars/v2'
    HANZI_PATTERN = re.compile(r'[\u4e00-\u9fff]')

    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='users', db_index=True)

    name = models.CharField(max_length=vldt.NAME_MAX_LENGTH, validators=[vldt.name])
    lower_name = models.CharField(max_length=vldt.NAME_MAX_LENGTH, db_index=True)
    signature = models.CharField(max_length=80, blank=True, default='')
    name_pinyin = models.CharField(max_length=255, default='', db_index=True)

    password = models.CharField(
        max_length=vldt.PASSWORD_MAX_LENGTH,
        null=True,
        blank=True,
        validators=[vldt.password],
    )
    account_level = models.IntegerField(
        choices=UserAccountLevelChoice.to_choices(),
        default=UserAccountLevelChoice.BASIC,
    )
    account_kind = models.CharField(
        max_length=24,
        choices=UserAccountKindChoice.to_choices(),
        default=UserAccountKindChoice.MEMBER,
        db_index=True,
    )
    merged_into = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='merged_legacy_users',
    )
    role = models.IntegerField(
        choices=UserRoleChoice.to_choices(),
        default=UserRoleChoice.MEMBER,
        db_index=True,
    )
    language = models.CharField(
        max_length=vldt.LANGUAGE_MAX_LENGTH,
        default=vldt.DEFAULT_LANGUAGE,
        validators=[vldt.language],
    )
    language_preference = models.CharField(
        max_length=vldt.LANGUAGE_MAX_LENGTH,
        default='system',
        validators=[vldt.language_preference],
    )

    offline_notification_interval = models.PositiveIntegerField(
        default=vldt.OFFLINE_MIN_INTERVAL,
        validators=[vldt.offline_notification_interval],
    )
    notification_channel = models.IntegerField(
        choices=UserNotificationChoice.to_choices(),
        default=UserNotificationChoice.UNSET,
    )

    is_online = models.BooleanField(default=False)
    last_heartbeat = models.DateTimeField(default=timezone.now)
    chat_muted_until = models.DateTimeField(null=True, blank=True, db_index=True)
    chat_muted_permanently = models.BooleanField(default=False, db_index=True)

    email = models.EmailField(null=True, blank=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    phone = models.CharField(max_length=20, null=True, blank=True)
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    email_unbound_at = models.DateTimeField(null=True, blank=True)
    phone_unbound_at = models.DateTimeField(null=True, blank=True)
    is_private_account = models.BooleanField(default=False)
    square_comment_mode = models.CharField(
        max_length=7, choices=SquareCommentMode.choices, default=SquareCommentMode.PUBLIC,
    )
    # Archived pre-template value, retained for data recovery and old migrations.
    # Runtime welcome messages live exclusively in WelcomeMessageTemplate.
    welcome_message = models.CharField(
        max_length=vldt.WELCOME_MESSAGE_MAX_LENGTH,
        default='',
        validators=[vldt.welcome_message],
    )
    plaza_greeting = models.CharField(max_length=vldt.PLAZA_GREETING_MAX_LENGTH, default='')
    name_changed_at = models.DateTimeField(null=True, blank=True)
    birthday_month = models.PositiveSmallIntegerField(null=True, blank=True)
    birthday_day = models.PositiveSmallIntegerField(null=True, blank=True)
    birthday_set_at = models.DateTimeField(null=True, blank=True)
    birthday_welcomed_year = models.PositiveSmallIntegerField(null=True, blank=True)
    avatar_type = models.CharField(
        max_length=16,
        choices=UserAvatarTypeChoice.to_choices(),
        default=UserAvatarTypeChoice.PRESET,
    )
    avatar_uri = models.CharField(
        max_length=255,
        default='',
    )
    growth_score = models.PositiveIntegerField(default=0)
    growth_level = models.PositiveSmallIntegerField(default=1)
    growth_acknowledged_level = models.PositiveSmallIntegerField(default=0)
    is_permanent_vip = models.BooleanField(default=False, db_index=True)
    chat_background_theme = models.CharField(max_length=16, default='default')
    home_city_id = models.CharField(max_length=64, default='', db_default='', blank=True)
    chat_quick_actions = models.JSONField(default=dict, blank=True)
    interface_preferences = models.JSONField(null=True, blank=True)
    chat_background_uri = models.CharField(max_length=255, default='')
    chat_bubble_style = models.CharField(max_length=16, default='default')
    avatar_frame_style = models.CharField(max_length=16, default='none')
    profile_card_theme = models.CharField(max_length=16, default='default')
    # Archived display-only integration metadata; not OAuth binding evidence.
    chronelle_calendar_id = models.CharField(max_length=36, default='', blank=True)
    chronelle_authorization = models.JSONField(default=dict, blank=True)
    statement_card_style = models.CharField(max_length=16, default='default')
    show_self_avatar = models.BooleanField(default=True)
    pinned_square_statement_id = models.PositiveIntegerField(null=True, blank=True)
    square_outfit_style = models.CharField(max_length=16, default='sunset')
    square_prop_style = models.CharField(max_length=16, default='none')
    square_motion_style = models.CharField(max_length=16, default='walk')
    square_limb_style = models.CharField(max_length=16, default='line')

    created_at = models.DateTimeField(auto_now_add=True)
    salt = models.CharField(max_length=vldt.SALT_MAX_LENGTH)

    is_deleted = models.BooleanField(default=False)
    deletion_due_at = models.DateTimeField(null=True, blank=True, db_index=True)
    left_space_group_manually = models.BooleanField(default=False)

    class Meta:
        unique_together = ('space', 'lower_name')
        constraints = [
            models.CheckConstraint(
                condition=Q(account_kind=UserAccountKindChoice.MEMBER) | Q(is_deleted=True),
                name='imported_placeholder_is_not_active',
            ),
            models.CheckConstraint(
                condition=Q(merged_into__isnull=True) | Q(account_kind=UserAccountKindChoice.IMPORTED_PLACEHOLDER),
                name='merged_user_is_imported_placeholder',
            ),
        ]

    @classmethod
    def index(cls, user_id):
        try:
            return cls.objects.get(id=user_id, is_deleted=False)
        except cls.DoesNotExist:
            raise UserErrors.NOT_EXISTS(attr=_('user id'), value=user_id)

    @classmethod
    def index_any(cls, user_id):
        try:
            return cls.objects.get(id=user_id)
        except cls.DoesNotExist:
            raise UserErrors.NOT_EXISTS(attr=_('user id'), value=user_id)

    @classmethod
    def jwt_login(cls, user_id):
        user = cls.index(user_id)
        if user.deletion_due_at:
            raise UserErrors.USER_FORBIDDEN
        return user

    @classmethod
    def _assert_name_available(cls, space, name):
        lower_name = name.lower()
        if cls.objects.filter(space=space, lower_name=lower_name, is_deleted=False).exists():
            raise UserErrors.EXISTS

    @classmethod
    def _is_hanzi(cls, char: str):
        return bool(char and cls.HANZI_PATTERN.fullmatch(char))

    @staticmethod
    def _is_letter(char: str):
        if not char:
            return False
        lower = char.lower()
        return 'a' <= lower <= 'z'

    @classmethod
    def build_name_pinyin(cls, name: str):
        normalized = (name or '').strip()
        if not normalized:
            return ''

        first = normalized[0]
        if not (cls._is_hanzi(first) or cls._is_letter(first)):
            return ''

        filtered = [char for char in normalized if cls._is_hanzi(char) or cls._is_letter(char)]
        if not filtered:
            return ''

        result = []
        for char in filtered:
            if cls._is_letter(char):
                result.append(char.lower())
            else:
                result.extend(lazy_pinyin(char))
        return ''.join(result).lower()

    @classmethod
    def _normalize_email(cls, email: str):
        return (email or '').strip().lower()

    @classmethod
    def _deleted_lower_name(cls, user_id: int):
        value = f'd{int(user_id)}'
        return value[-cls.vldt.NAME_MAX_LENGTH:]

    @classmethod
    def build_preset_avatar_uri(cls, preset_id: int):
        validated = cls.vldt.avatar_preset_id(preset_id)
        return f'{cls.AVATAR_PRESET_BASE_URI}/{validated:02d}.png'

    @classmethod
    def _default_avatar_preset_id(cls, salt: str):
        span = cls.vldt.AVATAR_PRESET_MAX_ID - cls.vldt.AVATAR_PRESET_MIN_ID + 1
        return (sum(ord(c) for c in (salt or '')) % span) + cls.vldt.AVATAR_PRESET_MIN_ID

    @classmethod
    def create(
            cls,
            space,
            name,
            password=None,
            role: int = UserRoleChoice.MEMBER,
            email: str = None,
            verified: bool = False,
            language: str = None,
    ):
        name = name.strip()
        cls.vldt.name(name)
        cls._assert_name_available(space, name)

        salt = function.get_salt(length=cls.vldt.SALT_MAX_LENGTH)
        if role == UserRoleChoice.OFFICIAL:
            verified = True
        normalized_language = cls.vldt.language(language)
        default_avatar_preset_id = cls._default_avatar_preset_id(salt)
        normalized_email = cls._normalize_email(email) or None
        email_verified_at = timezone.now() if verified and normalized_email else None
        user = cls.objects.create(
            space=space,
            name=name,
            lower_name=name.lower(),
            name_pinyin=cls.build_name_pinyin(name),
            salt=salt,
            role=role,
            language=normalized_language,
            email=normalized_email,
            email_verified_at=email_verified_at,
            account_level=UserAccountLevelChoice.VERIFIED if verified else UserAccountLevelChoice.BASIC,
            avatar_type=UserAvatarTypeChoice.PRESET,
            avatar_uri=cls.build_preset_avatar_uri(default_avatar_preset_id),
            is_private_account=role == UserRoleChoice.OFFICIAL,
        )
        if password:
            user.set_password(password)
        user.ensure_welcome_messages()
        cls._ensure_official_friendship(user)
        if space.space_group_enabled:
            from Chat.models import Chat
            Chat.ensure_space_group_member(user)
        return user

    @classmethod
    def login(cls, space, name, password, language=None, new_user_intent=None, invite_code=None, join_receipt=None):
        name = (name or '').strip()
        lower_name = name.lower()
        normalized_language = cls.vldt.language(language)
        user = cls.objects.filter(
            space=space,
            lower_name=lower_name,
            is_deleted=False,
            account_kind=UserAccountKindChoice.MEMBER,
        ).first()
        if user is None:
            cls.vldt.nickname(name)
            if new_user_intent == 'check':
                space.ensure_member_limit_available()
                raise UserErrors.NEW_USER_CONFIRMATION_REQUIRED
            from Space.admission import mark_joined, require_admission

            with transaction.atomic():
                space = type(space).objects.select_for_update().get(pk=space.pk)
                if cls.objects.filter(
                    space=space, lower_name=lower_name, is_deleted=False,
                    account_kind=UserAccountKindChoice.MEMBER,
                ).exists():
                    raise UserErrors.NEW_USER_NAME_TAKEN
                space.ensure_member_limit_available()
                application = require_admission(space, name, invite_code, join_receipt, password)
                deleted_user = cls.objects.filter(
                    space=space, lower_name=lower_name, is_deleted=True,
                    account_kind=UserAccountKindChoice.MEMBER,
                ).first()
                if deleted_user is not None:
                    deleted_user.release_deleted_identity()
                user = cls.create(space=space, name=name, password=password, language=normalized_language)
                mark_joined(application)
                transaction.on_commit(space.notify_capacity_if_needed)
                return user

        if new_user_intent == 'create':
            raise UserErrors.NEW_USER_NAME_TAKEN
        if user.is_deleted:
            raise UserErrors.USER_DELETED
        if not user.password and user.wechat_miniprogram_identities.exists():
            raise UserErrors.WECHAT_WEB_LOGIN_PASSWORD_REQUIRED
        if user.password:
            if not password:
                raise UserErrors.PASSWORD_REQUIRED
            if not function.verify_password(password, user.salt, user.password):
                raise UserErrors.PASSWORD_ERROR
            user.set_language(normalized_language)
            user.ensure_welcome_messages()
            cls._ensure_official_friendship(user)
            return user

        if password:
            user.set_password(password)
        user.set_language(normalized_language)
        user.ensure_welcome_messages()
        cls._ensure_official_friendship(user)
        return user

    @classmethod
    def _ensure_official_friendship(cls, user):
        if user.role == UserRoleChoice.OFFICIAL:
            return
        official = user.space.official_user or user.space.ensure_official_user()
        from Friendship.models import Friendship, FriendshipStatusChoice

        relation = Friendship.between(user, official)
        should_send_welcome = relation is None or relation.status != FriendshipStatusChoice.ACCEPTED

        Friendship.ensure_locked_friendship(user, official)
        if should_send_welcome:
            Friendship.send_welcome_message(sender=official, receiver=user)

    def set_password(self, password, save=True):
        if not password:
            return self
        from User.password_policy import validate_new_password
        validate_new_password(self, password)
        had_password = self.has_password
        self.password = function.hash_password(password, self.salt)
        if save:
            self.save(update_fields=['password'])
            self.award_growth('security:password')
            if not had_password and self.space.space_group_enabled:
                from Chat.models import Chat
                Chat.ensure_space_group_member(self)
        return self

    def set_language(self, language, save=True):
        normalized = self.vldt.language(language)
        if self.language_preference != 'system':
            normalized = self.vldt.language(self.language_preference)
        if self.language == normalized:
            return self
        self.language = normalized
        if save:
            self.save(update_fields=['language'])
        return self

    def set_language_preference(self, preference, system_language=None, save=True):
        normalized_preference = self.vldt.language_preference(preference)
        effective_language = (
            self.vldt.language(system_language)
            if normalized_preference == 'system'
            else self.vldt.language(normalized_preference)
        )
        self.language_preference = normalized_preference
        self.language = effective_language
        if save:
            self.save(update_fields=['language_preference', 'language'])
        return self

    def set_name(self, name, save=True):
        self.require_capability('menu.profile.nickname')
        available_at = self.nickname_change_available_at()
        if available_at and timezone.now() < available_at:
            raise UserErrors.NICKNAME_CHANGE_COOLDOWN(available_at=available_at.isoformat())
        normalized = (name or '').strip()
        self.vldt.nickname(normalized)
        lower_name = normalized.lower()
        if lower_name != self.lower_name:
            if User.objects.filter(space=self.space, lower_name=lower_name, is_deleted=False).exclude(id=self.id).exists():
                raise UserErrors.EXISTS

        self.name = normalized
        self.lower_name = lower_name
        self.name_pinyin = self.build_name_pinyin(normalized)
        if save:
            self.name_changed_at = timezone.now()
            self.save(update_fields=['name', 'lower_name', 'name_pinyin', 'name_changed_at'])
        return self

    def effective_growth_level(self):
        score = GROWTH_THRESHOLDS[-1] if self.is_official else self.growth_score
        return min(self._growth_level_for_score(score), self.growth_level_cap()[0])

    def capability_required_level(self, capability, fallback=1):
        for candidate in range(1, 19):
            if self.has_capability(capability, context={'growth_level': candidate}):
                return candidate
        return fallback

    def capability_decision(self, capability, context=None):
        from AccessPolicy.engine import evaluate_capability

        return evaluate_capability(capability, user=self, context=context)

    def has_capability(self, capability, context=None):
        return self.capability_decision(capability, context=context).allowed

    def require_capability(self, capability, context=None):
        from AccessPolicy.engine import require_capability

        require_capability(capability, user=self, context=context)
        return self

    def set_chat_background(self, theme, uri=''):
        from User.home_city import WEATHER_BACKGROUND_STYLES

        normalized_theme = self.validators.chat_background_theme(theme)
        if normalized_theme in WEATHER_BACKGROUND_STYLES and not self.home_city_id:
            raise UserErrors.HOME_CITY_REQUIRED
        if normalized_theme != self.chat_background_theme:
            self.require_capability(f'menu.personalization.background.use.{normalized_theme}')
            if normalized_theme in ACTIVITY_PERSONALIZATION.get('chat_background_theme', set()) and not UserResourceInventory.owns(
                    self, 'background', normalized_theme):
                raise UserErrors.PERSONALIZATION_NOT_OWNED
        normalized_uri = (uri or '').strip() if normalized_theme == 'custom' else ''
        previous_uri = self.chat_background_uri
        self.chat_background_theme = normalized_theme
        self.chat_background_uri = normalized_uri
        self.save(update_fields=['chat_background_theme', 'chat_background_uri'])
        if normalized_theme == 'custom' and normalized_uri:
            self.award_growth('explore:custom_background')
        if previous_uri and previous_uri != normalized_uri:
            delete_chat_background_by_uri(previous_uri)
        return self

    def set_personalization(self, **values):
        from TravelMap.unlocks import CITY_BUBBLE_RULES, city_bubble_requirement, unlocked_city_bubble_styles

        fields = ['chat_bubble_style', 'avatar_frame_style']
        if values.get('profile_card_theme') is not None:
            fields.append('profile_card_theme')
        if values.get('statement_card_style') is not None:
            fields.append('statement_card_style')
        if values.get('show_self_avatar') is not None:
            fields.append('show_self_avatar')
        changed = any(values[field] != getattr(self, field) for field in fields)
        discontinued = {
            'chat_bubble_style': {'xiaobai'},
            'avatar_frame_style': {'xiaobai-run'},
        }
        for field, unavailable_values in discontinued.items():
            if values[field] in unavailable_values and values[field] != getattr(self, field):
                raise UserErrors.PERSONALIZATION_UNAVAILABLE
        requested_bubble = values['chat_bubble_style']
        if requested_bubble in CITY_BUBBLE_RULES and requested_bubble not in unlocked_city_bubble_styles(self):
            raise UserErrors.CITY_BUBBLE_CHECKIN_REQUIRED(region=city_bubble_requirement(requested_bubble))
        for field in fields:
            if field == 'show_self_avatar':
                setattr(self, field, bool(values[field]))
                continue
            normalized = self.validators.personalization(field, values[field])
            if normalized != getattr(self, field):
                capability_group = {
                    'chat_bubble_style': 'bubble',
                    'avatar_frame_style': 'frame',
                    'statement_card_style': 'statement',
                }.get(field)
                if field == 'profile_card_theme':
                    if (
                        normalized in MUSIC_PROFILE_UNLOCK_LEVELS
                        and self.effective_growth_level() < MUSIC_PROFILE_UNLOCK_LEVELS[normalized]
                        and not UserResourceInventory.owns(self, 'profile', normalized)
                    ):
                        raise UserErrors.PERSONALIZATION_NOT_OWNED
                    if normalized == 'level-12' and self.effective_growth_level() < 12:
                        raise UserErrors.PERSONALIZATION_NOT_OWNED
                    if normalized == 'vip' and not self.is_permanent_vip:
                        raise UserErrors.PERSONALIZATION_NOT_OWNED
                    if normalized in {'spider-city', 'explorer-romance'} and not UserResourceInventory.owns(self, 'profile', normalized):
                        raise UserErrors.PERSONALIZATION_NOT_OWNED
                if capability_group:
                    self.require_capability(f'menu.personalization.{capability_group}.use.{normalized}')
                if normalized in ACTIVITY_PERSONALIZATION.get(field, set()) and not UserResourceInventory.owns(
                        self, capability_group, normalized):
                    raise UserErrors.PERSONALIZATION_NOT_OWNED
            setattr(self, field, normalized)
        self.save(update_fields=fields)
        if changed:
            self.award_growth('explore:first_personalization')
        return self

    def nickname_change_interval_days(self):
        level = self.effective_growth_level()
        if level < 5:
            return None
        if level == 5:
            return 365
        if level < 8:
            return 365
        if level < 12:
            return 30
        return 7

    def nickname_change_available_at(self):
        days = self.nickname_change_interval_days()
        if days is None or self.name_changed_at is None:
            return None
        return self.name_changed_at + datetime.timedelta(days=days)

    @classmethod
    def default_welcome_message(cls, space, role, language):
        normalized_language = cls.vldt.normalize_language(language)
        if role == UserRoleChoice.OFFICIAL:
            template = (
                cls.OFFICIAL_WELCOME_MESSAGE_ZH
                if normalized_language in {'zh-CN', 'zh-TW'}
                else cls.OFFICIAL_WELCOME_MESSAGE_EN
            )
            return template.format(space=space.name)
        return (
            cls.MEMBER_WELCOME_MESSAGE_ZH
            if normalized_language in {'zh-CN', 'zh-TW'}
            else cls.MEMBER_WELCOME_MESSAGE_EN
        )

    def ensure_welcome_messages(self):
        from Message.models import WelcomeMessageTemplate

        WelcomeMessageTemplate.ensure_default_for(self)
        return self

    def display_plaza_greeting(self):
        greeting = (self.plaza_greeting or '').strip()
        if greeting:
            return greeting
        return (
            self.DEFAULT_PLAZA_GREETING_ZH
            if self.vldt.normalize_language(self.language) in {'zh-CN', 'zh-TW'}
            else self.DEFAULT_PLAZA_GREETING_EN
        )

    def ensure_contact_available(self, channel: int, target: str):
        target = (target or '').strip()
        if channel == UserNotificationChoice.EMAIL:
            normalized = self._normalize_email(target)
            field = 'email'
        elif channel == UserNotificationChoice.SMS:
            normalized = target
            field = 'phone'
        else:
            raise UserErrors.CONTACT_CHANNEL_INVALID

        if not self.is_official and User.objects.filter(
            space_id=self.space_id,
            role=UserRoleChoice.MEMBER,
            is_deleted=False,
            **{field: normalized},
        ).exclude(id=self.id).exists():
            raise UserErrors.CONTACT_ALREADY_BOUND
        return normalized

    def bind_contact(self, channel: int, target: str):
        target = (target or '').strip()
        now = timezone.now()

        if channel == UserNotificationChoice.EMAIL:
            with transaction.atomic():
                from Space.models import Space
                Space.objects.select_for_update().get(id=self.space_id)
                normalized = self.ensure_contact_available(channel, target)
                self.email = normalized
                self.email_verified_at = now
                self.account_level = UserAccountLevelChoice.VERIFIED
                self.save(update_fields=['email', 'email_verified_at', 'account_level'])
            self.award_growth('security:email')
            return self
        if channel == UserNotificationChoice.SMS:
            with transaction.atomic():
                from Space.models import Space
                Space.objects.select_for_update().get(id=self.space_id)
                normalized = self.ensure_contact_available(channel, target)
                self.phone = normalized
                self.phone_verified_at = now
                self.save(update_fields=['phone', 'phone_verified_at'])
            self.award_growth('security:phone')
            return self
        raise UserErrors.CONTACT_CHANNEL_INVALID

    def set_private_account(self, enabled: bool):
        if enabled:
            self.require_capability('menu.security.private_account')
        self.is_private_account = bool(enabled)
        self.save(update_fields=['is_private_account'])
        return self

    def unbind_contact(self, channel: int, verification=None):
        now = timezone.now()
        if channel == UserNotificationChoice.EMAIL:
            if not self.email or self.email_verified_at is None:
                raise UserErrors.CONTACT_NOT_BOUND
            if verification is None or verification.target != self.email:
                raise UserErrors.CONTACT_UNBIND_TARGET_MISMATCH
            available_at = self.email_unbound_at + datetime.timedelta(days=30) if self.email_unbound_at else None
            if available_at and available_at > now:
                raise UserErrors.CONTACT_UNBIND_TOO_FREQUENT(available_at=available_at.isoformat())
            self.email = None
            self.email_verified_at = None
            self.email_unbound_at = now
            if not self.is_official:
                self.account_level = UserAccountLevelChoice.BASIC
                self.is_private_account = False
            fields = ['email', 'email_verified_at', 'email_unbound_at', 'account_level', 'is_private_account']
        elif channel == UserNotificationChoice.SMS:
            if not self.phone or self.phone_verified_at is None:
                raise UserErrors.CONTACT_NOT_BOUND
            if verification is None or verification.target != self.phone:
                raise UserErrors.CONTACT_UNBIND_TARGET_MISMATCH
            available_at = self.phone_unbound_at + datetime.timedelta(days=365) if self.phone_unbound_at else None
            if available_at and available_at > now:
                raise UserErrors.CONTACT_UNBIND_TOO_FREQUENT(available_at=available_at.isoformat())
            self.phone = None
            self.phone_verified_at = None
            self.phone_unbound_at = now
            if not self.is_official:
                self.is_private_account = False
            fields = ['phone', 'phone_verified_at', 'phone_unbound_at', 'is_private_account']
        else:
            raise UserErrors.CONTACT_CHANNEL_INVALID

        self.save(update_fields=fields)
        NotificationPreference.set_preference(user=self, channel=channel, enabled=False)
        return self

    def set_preset_avatar(self, preset_id: int, save=True):
        self.require_capability('menu.profile.avatar.preset')
        previous_avatar_type = self.avatar_type
        previous_avatar_uri = self.avatar_uri
        self.avatar_type = UserAvatarTypeChoice.PRESET
        self.avatar_uri = self.build_preset_avatar_uri(preset_id)
        if save:
            self.save(update_fields=['avatar_type', 'avatar_uri'])
            self._delete_previous_custom_avatar(previous_avatar_type, previous_avatar_uri, self.avatar_uri)
            self.award_growth('explore:avatar')
        return self

    def set_custom_avatar(self, avatar_uri: str, save=True):
        self.require_capability('menu.profile.avatar.custom')
        previous_avatar_type = self.avatar_type
        previous_avatar_uri = self.avatar_uri
        self.avatar_type = UserAvatarTypeChoice.CUSTOM
        self.avatar_uri = (avatar_uri or '').strip()
        if save:
            self.save(update_fields=['avatar_type', 'avatar_uri'])
            self._delete_previous_custom_avatar(previous_avatar_type, previous_avatar_uri, self.avatar_uri)
            self.award_growth('explore:avatar')
        return self

    @staticmethod
    def _delete_previous_custom_avatar(previous_avatar_type, previous_avatar_uri, current_avatar_uri):
        old_uri = (previous_avatar_uri or '').strip()
        if previous_avatar_type != UserAvatarTypeChoice.CUSTOM or not old_uri:
            return None
        if old_uri == (current_avatar_uri or '').strip():
            return None
        return delete_avatar_by_uri(old_uri)

    @property
    def verified(self):
        return self.account_level == UserAccountLevelChoice.VERIFIED

    @property
    def deletion_grace_days(self):
        return 15 if self.verified and not self.is_official else 0

    @property
    def is_imported_placeholder(self):
        return self.account_kind == UserAccountKindChoice.IMPORTED_PLACEHOLDER

    @property
    def is_official(self):
        return self.role == UserRoleChoice.OFFICIAL

    def chat_mute_payload(self):
        from utils.chat_moderation import chat_mute_payload

        return chat_mute_payload(self.chat_muted_permanently, self.chat_muted_until)

    @property
    def is_space_operator(self):
        if self.is_official:
            return False
        if hasattr(self, '_is_space_operator_cache'):
            return self._is_space_operator_cache
        self._is_space_operator_cache = hasattr(self, 'space_operator')
        return self._is_space_operator_cache

    @property
    def can_operate_square(self):
        return self.is_official or self.is_space_operator

    def can_moderate_member(self, target):
        if self.space_id != target.space_id or self.id == target.id or target.is_official:
            return False
        if self.is_official:
            return True
        if self.is_space_operator:
            return not target.is_space_operator
        return False

    @property
    def has_password(self):
        return bool((self.password or '').strip())

    def heartbeat(self):
        with transaction.atomic():
            locked = User.objects.select_for_update().get(id=self.id)
            now = timezone.now()
            was_alive = locked.is_alive_at(now)
            User.objects.filter(id=self.id).update(last_heartbeat=now)
        self.last_heartbeat = now
        from User.presence import effective_presence_mode
        if not was_alive and effective_presence_mode(locked.interface_preferences or {}, now) != 'invisible':
            from Chat.models import ChatUserPreference
            ChatUserPreference.emit_peer_online_events(self)

    def release_deleted_identity(self, save=True):
        if not self.is_deleted:
            return self
        released_lower_name = self._deleted_lower_name(self.id)
        if self.lower_name == released_lower_name:
            return self
        self.lower_name = released_lower_name
        if save:
            self.save(update_fields=['lower_name'])
        return self

    def _cleanup_relations_for_removal(self):
        from Friendship.models import Friendship, FriendshipStatusChoice
        from Chat.models import ChatMember, ChatMemberStatusChoice
        from Square.models import Statement, StatementComment, StatementCommentLike, StatementLike

        current_time = timezone.now()

        Friendship.objects.filter(
            space=self.space,
        ).filter(
            Q(user_low=self) | Q(user_high=self),
        ).exclude(
            status=FriendshipStatusChoice.DELETED,
        ).update(
            status=FriendshipStatusChoice.DELETED,
            responded_at=current_time,
            updated_at=current_time,
        )

        ChatMember.objects.filter(
            user=self,
            status=ChatMemberStatusChoice.ACTIVE,
        ).update(
            status=ChatMemberStatusChoice.LEFT,
            left_at=current_time,
            updated_at=current_time,
        )

        ChatMember.objects.filter(
            user=self,
            status=ChatMemberStatusChoice.PENDING,
        ).update(
            status=ChatMemberStatusChoice.REJECTED,
            left_at=current_time,
            updated_at=current_time,
        )

        Statement.objects.filter(user=self, is_deleted=False).update(is_deleted=True)
        StatementComment.objects.filter(user=self, is_deleted=False).update(is_deleted=True)
        StatementLike.objects.filter(user=self).delete()
        StatementCommentLike.objects.filter(user=self).delete()

    def has_removal_residue(self):
        from Friendship.models import Friendship, FriendshipStatusChoice
        from Chat.models import ChatMember, ChatMemberStatusChoice
        from Square.models import Statement, StatementComment, StatementCommentLike, StatementLike

        if Friendship.objects.filter(
            space=self.space,
        ).filter(
            Q(user_low=self) | Q(user_high=self),
        ).exclude(
            status=FriendshipStatusChoice.DELETED,
        ).exists():
            return True

        if ChatMember.objects.filter(
            user=self,
            status__in=(ChatMemberStatusChoice.ACTIVE, ChatMemberStatusChoice.PENDING),
        ).exists():
            return True

        return (
            Statement.objects.filter(user=self, is_deleted=False).exists()
            or StatementComment.objects.filter(user=self, is_deleted=False).exists()
            or StatementLike.objects.filter(user=self).exists()
            or StatementCommentLike.objects.filter(user=self).exists()
        )

    def remove(self):
        if self.role == UserRoleChoice.OFFICIAL:
            raise UserErrors.USER_OFFICIAL_REMOVE_FORBIDDEN
        with transaction.atomic():
            self._cleanup_relations_for_removal()
            self.is_deleted = True
            self.deletion_due_at = None
            self.lower_name = self._deleted_lower_name(self.id)
            self.save(update_fields=['is_deleted', 'lower_name', 'deletion_due_at'])
        return self

    def log_login(self, ip: str = None):
        return UserLoginLog.create_for_user(self, ip=ip)

    @property
    def is_alive(self):
        return self.is_alive_at(timezone.now())

    def is_alive_at(self, current_time):
        return self.last_heartbeat > self.online_heartbeat_cutoff(current_time)

    @staticmethod
    def online_heartbeat_cutoff(current_time):
        return current_time - datetime.timedelta(minutes=2)

    def _dictify_user_id(self):
        return self.id

    def _dictify_welcome_message(self):
        # Compatibility for older clients; never read the archived column.
        from Message.models import WelcomeMessageTemplate

        return WelcomeMessageTemplate.first_text_for(self)

    def _dictify_last_heartbeat(self):
        return self.last_heartbeat.timestamp()

    def _dictify_email_verified_at(self):
        if self.email_verified_at is None:
            return None
        return self.email_verified_at.timestamp()

    def _dictify_phone_verified_at(self):
        if self.phone_verified_at is None:
            return None
        return self.phone_verified_at.timestamp()

    def _dictify_avatar_uri(self):
        avatar_uri = (self.avatar_uri or '').strip()
        if not avatar_uri:
            return avatar_uri
        if self.avatar_type == UserAvatarTypeChoice.CUSTOM:
            return build_avatar_display_uri(avatar_uri)
        return avatar_uri

    def _dictify_avatar_cache_key(self):
        """Expose a stable, opaque identity for client-side avatar caches."""
        avatar_uri = (self.avatar_uri or '').strip()
        if not avatar_uri:
            return ''
        version = 'alpha-v2:' if self.avatar_type == UserAvatarTypeChoice.CUSTOM else ''
        identity = f'{self.avatar_type}:{version}{avatar_uri}'
        return hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]

    def _dictify_official(self):
        return self.is_official

    def _dictify_operator(self):
        return self.is_space_operator

    def _dictify_has_password(self):
        return self.has_password

    def _dictify_growth_level_name(self):
        names = self.space.level_names or []
        index = max(0, min(len(names) - 1, self.growth_level - 1))
        return names[index] if names else ''

    def award_growth(self, key, points=None, category=None, title=None, daily_limit=None, notify=True):
        rule = resolve_event_rule(key)
        if self.is_official or rule is None:
            return 0
        event_key = key
        with transaction.atomic():
            locked = User.objects.select_for_update().get(id=self.id)
            event, created = GrowthEvent.objects.get_or_create(
                user=locked,
                event_key=event_key,
                defaults=dict(category=rule.category, title=rule.title, points=0),
            )
            if not created and event.points > 0:
                return 0
            awarded = rule.points
            if rule.period == 'daily':
                period_key = event_key.split(':')[2]
                earned = GrowthEvent.period_points(locked, 'daily', period_key)
                awarded = min(awarded, max(0, DAILY_GROWTH_LIMIT - earned))
            elif rule.period == 'weekly':
                period_key = next((part for part in event_key.split(':') if re.fullmatch(r'\d{4}-W\d{2}', part)), '')
                earned = GrowthEvent.period_points(locked, 'weekly', period_key)
                awarded = min(awarded, max(0, WEEKLY_GROWTH_LIMIT - earned))
            if awarded <= 0:
                return 0
            event.category = rule.category
            event.title = rule.title
            event.points = awarded
            event.save(update_fields=['category', 'title', 'points'])
            locked.growth_score += awarded
            locked.growth_level = min(
                locked._growth_level_for_score(locked.growth_score),
                locked.growth_level_cap()[0],
            )
            locked.save(update_fields=['growth_score', 'growth_level'])
            self.growth_score = locked.growth_score
            self.growth_level = locked.growth_level
            UserResourceInventory.grant_growth_rewards(locked, locked.growth_level)
        if notify:
            record_growth_award(awarded)
        return awarded

    def award_founder_medal_growth(self, year):
        # This runs in an admin request or during reconciliation, never toast the admin.
        return self.award_growth(f'{FOUNDER_MEDAL_PREFIX}{year}', notify=False)

    def reconcile_growth(self):
        if self.is_official:
            return GROWTH_THRESHOLDS[-1]
        with transaction.atomic():
            locked = User.objects.select_for_update().get(id=self.id)
            events = list(locked.growth_events.select_for_update().order_by('created_at', 'id'))
            # Backfill active medals issued before the bonus, including acknowledged ones.
            years = locked.founder_medal_years()
            if years:
                credited = {event.event_key for event in events}
                for year in years:
                    key = f'{FOUNDER_MEDAL_PREFIX}{year}'
                    if key not in credited and locked.award_founder_medal_growth(year):
                        events.append(locked.growth_events.get(event_key=key))
            total = 0
            daily_totals = {}
            weekly_totals = {}
            for event in events:
                rule = resolve_event_rule(event.event_key)
                if rule is None:
                    event.delete()
                    continue
                normalized_points = rule.points
                if rule.period == 'daily':
                    period_key = event.event_key.split(':')[2]
                    available = max(0, DAILY_GROWTH_LIMIT - daily_totals.get(period_key, 0))
                    normalized_points = min(normalized_points, available)
                    daily_totals[period_key] = daily_totals.get(period_key, 0) + normalized_points
                elif rule.period == 'weekly':
                    period_key = next((part for part in event.event_key.split(':') if re.fullmatch(r'\d{4}-W\d{2}', part)), '')
                    available = max(0, WEEKLY_GROWTH_LIMIT - weekly_totals.get(period_key, 0))
                    normalized_points = min(normalized_points, available)
                    weekly_totals[period_key] = weekly_totals.get(period_key, 0) + normalized_points
                changed_fields = []
                for field, value in (('category', rule.category), ('title', rule.title), ('points', normalized_points)):
                    if getattr(event, field) != value:
                        setattr(event, field, value)
                        changed_fields.append(field)
                if changed_fields:
                    event.save(update_fields=changed_fields)
                total += normalized_points
            total = max(0, total)
            level = min(locked._growth_level_for_score(total), locked.growth_level_cap()[0])
            if locked.growth_score != total or locked.growth_level != level:
                locked.growth_score = total
                locked.growth_level = level
                locked.save(update_fields=['growth_score', 'growth_level'])
            self.growth_score = total
            self.growth_level = level
            UserResourceInventory.grant_growth_rewards(locked, level)
        return total

    @staticmethod
    def _growth_level_for_score(score):
        return max(index + 1 for index, threshold in enumerate(GROWTH_THRESHOLDS) if score >= threshold)

    def growth_level_cap(self):
        if not self.has_password:
            return 3, '设置密码后继续升级'
        if self.email_verified_at is None:
            return 6, '认证邮箱后继续升级'
        if self.phone_verified_at is None:
            return 9, '绑定手机后继续升级'
        return 18, ''

    def calculate_growth(self, save=True):
        if self.is_official:
            score = GROWTH_THRESHOLDS[-1]
        else:
            score = self.reconcile_growth()
        level_cap, level_cap_reason = self.growth_level_cap()
        score_level = self._growth_level_for_score(score)
        level = min(score_level, level_cap)
        if save and (self.growth_score != score or self.growth_level != level):
            self.growth_score = score
            self.growth_level = level
            self.save(update_fields=['growth_score', 'growth_level'])
        if save:
            UserResourceInventory.grant_growth_rewards(self, level)
        names = self.space.level_names or []
        next_score = GROWTH_THRESHOLDS[level] if level < len(GROWTH_THRESHOLDS) else None
        current_threshold = GROWTH_THRESHOLDS[level - 1]
        progress = 1 if next_score is None else (score - current_threshold) / max(1, next_score - current_threshold)
        privileges = [title for unlock_level in range(1, level + 1) for title in level_unlock_titles(unlock_level)]
        recent_events = list(self.growth_events.order_by('-updated_at')[:8])
        earned_keys = set(self.growth_events.values_list('event_key', flat=True))
        square_rewards_enabled = self.space.verification_tier != 'email' and self.space.group_square_enabled

        def visible_rewards(index):
            rewards = LEVEL_REWARDS.get(index, [])
            if square_rewards_enabled:
                return rewards
            return [reward for reward in rewards if reward.get('category') != 'statement']

        from User.growth_report import can_view_growth_report
        return dict(
            report_available=can_view_growth_report(self, level),
            score=score,
            score_level=score_level,
            effective_level=level,
            level=level,
            acknowledged_level=min(self.growth_acknowledged_level, level),
            pending_level=(
                self.growth_acknowledged_level + 1
                if self.growth_acknowledged_level < level
                else None
            ),
            name=names[level - 1] if len(names) >= level else f'Lv.{level}',
            next_score=next_score,
            progress=round(max(0, min(1, progress)), 4),
            privileges=privileges,
            level_cap=level_cap,
            level_cap_reason=level_cap_reason,
            pending_founder_medal_years=self.founder_medal_years(pending_only=True),
            founder_medal_points=0 if self.is_official else FOUNDER_MEDAL_POINTS,
            recent_events=[event.jsonl() for event in recent_events],
            daily=dict(
                earned=GrowthEvent.period_points(self, 'daily', timezone.localdate().isoformat()),
                limit=DAILY_GROWTH_LIMIT,
            ),
            weekly=dict(
                earned=GrowthEvent.period_points(self, 'weekly', timezone.localdate().strftime('%G-W%V')),
                limit=WEEKLY_GROWTH_LIMIT,
            ),
            milestones=[
                dict(key=rule.key, category=rule.category, title=rule.title, points=rule.points, earned=self.is_official or rule.key in earned_keys)
                for rule in EVENT_RULES.values()
                if rule.category in {'explore', 'security'}
            ],
            levels=[
                dict(
                    level=index,
                    name=names[index - 1] if len(names) >= index else f'Lv.{index}',
                    score=threshold,
                    unlocks=level_unlock_titles(index),
                    rewards=visible_rewards(index),
                    unlocked=level >= index,
                )
                for index, threshold in enumerate(GROWTH_THRESHOLDS, start=1)
            ],
            capabilities={
                key: dict(
                    required_level=self.capability_required_level(key, fallback=fallback),
                    available=self.has_capability(key),
                )
                for key, fallback in CAPABILITY_LEVEL_FALLBACKS.items()
            },
        )

    def acknowledge_growth_level(self, level):
        self.calculate_growth()
        with transaction.atomic():
            locked = User.objects.select_for_update().get(id=self.id)
            expected_level = locked.growth_acknowledged_level + 1
            if level != expected_level or level > locked.growth_level:
                raise UserErrors.GROWTH_ACKNOWLEDGEMENT_INVALID
            locked.growth_acknowledged_level = level
            locked.save(update_fields=['growth_acknowledged_level'])
            self.growth_acknowledged_level = level
        return self.calculate_growth(save=False)

    def tiny_json(self):
        payload = self.dictify(
            'name', 'user_id', 'official', 'operator', 'avatar_type', 'avatar_uri', 'avatar_cache_key', 'is_permanent_vip',
            'chat_bubble_style', 'avatar_frame_style', 'statement_card_style', 'growth_level',
            'profile_card_theme',
        )
        from User.birthday import public_birthday_until
        payload['birthday_until'] = public_birthday_until(self)
        payload['permanent_vip_slot'] = self.permanent_vip_slot()
        payload['growth_level_name'] = self._dictify_growth_level_name()
        if self.is_imported_placeholder:
            try:
                qq = self.qq_identity.qq
            except QQIdentity.DoesNotExist:
                qq = ''
            if qq:
                payload['external_identity'] = {'provider': 'qq', 'identifier': qq}
        return payload

    def permanent_vip_slot(self):
        if not self.is_permanent_vip:
            return None
        if hasattr(self, '_permanent_vip_slot_cache'):
            return self._permanent_vip_slot_cache
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('resource_inventory')
        claim = next((item for item in prefetched if item.reward_id == 'vip.permanent'), None) if prefetched is not None else self.resource_inventory.filter(reward_id='vip.permanent').only('metadata').first()
        self._permanent_vip_slot_cache = (claim.metadata or {}).get('slot') if claim else None
        return self._permanent_vip_slot_cache

    def jsonl(self):
        from User.presence import public_presence

        payload = self.dictify(
            'name',
            'signature',
            'user_id',
            'official',
            'operator',
            'verified',
            'plaza_greeting',
            'growth_level',
            'is_permanent_vip',
            'chat_bubble_style',
            'avatar_frame_style',
            'statement_card_style',
            'profile_card_theme',
            'avatar_type',
            'avatar_uri',
            'avatar_cache_key',
        )
        payload.update(public_presence(self))
        from User.birthday import public_birthday_until
        payload['birthday_until'] = public_birthday_until(self)
        payload['growth_level_name'] = self._dictify_growth_level_name()
        payload['founder_medal_years'] = self.founder_medal_years()
        payload['explorer_badge_years'] = self.explorer_badge_years()
        payload['growth_honor'] = self.growth_honor()
        payload['plaza_greeting'] = self.display_plaza_greeting()
        payload['permanent_vip_slot'] = self.permanent_vip_slot()
        return payload

    def json_friend(self, viewer=None):
        from User.presence import friend_presence

        payload = self.dictify(
            'name',
            'signature',
            'name_pinyin',
            'user_id',
            'official',
            'operator',
            'verified',
            'is_permanent_vip',
            'avatar_frame_style',
            'avatar_type',
            'avatar_uri',
            'avatar_cache_key',
        )
        payload.update(friend_presence(self, viewer))
        from User.birthday import public_birthday_until
        payload['birthday_until'] = public_birthday_until(self)
        payload['growth_level'] = self.growth_level
        payload['growth_level_name'] = self._dictify_growth_level_name()
        payload['founder_medal_years'] = self.founder_medal_years()
        payload['explorer_badge_years'] = self.explorer_badge_years()
        payload['growth_honor'] = self.growth_honor()
        payload['permanent_vip_slot'] = self.permanent_vip_slot()
        return payload

    def founder_medal_years(self, pending_only=False):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('resource_inventory')
        inventory = prefetched if prefetched is not None else self.resource_inventory.filter(
            resource_type=UserResourceTypeChoice.IDENTITY, reward_id__startswith='identity.founder.'
        ).only('reward_id', 'resource_type', 'metadata')
        return sorted({int(item.reward_id.rsplit('.', 1)[-1]) for item in inventory
                       if item.resource_type == UserResourceTypeChoice.IDENTITY
                       and not (item.metadata or {}).get('revoked_at')
                       and (not pending_only or not (item.metadata or {}).get('acknowledged_at'))
                       and re.fullmatch(r'identity\.founder\.\d{4}', item.reward_id)}, reverse=True)

    def explorer_badge_years(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('resource_inventory')
        inventory = prefetched if prefetched is not None else self.resource_inventory.filter(
            resource_type=UserResourceTypeChoice.IDENTITY, reward_id__startswith='identity.explorer.'
        ).only('reward_id', 'resource_type', 'metadata')
        return sorted({int(item.reward_id.rsplit('.', 1)[-1]) for item in inventory
                       if item.resource_type == UserResourceTypeChoice.IDENTITY
                       and not (item.metadata or {}).get('revoked_at')
                       and re.fullmatch(r'identity\.explorer\.\d{4}', item.reward_id)}, reverse=True)

    def growth_honor(self):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('resource_inventory')
        reward = next((item for item in prefetched if item.reward_id == 'profile.final_slot'), None) if prefetched is not None else self.resource_inventory.filter(reward_id='profile.final_slot').first()
        if reward is None:
            return None
        names = self.space.level_names or []
        return {'level': 18, 'name': names[17] if len(names) >= 18 else 'LV 18', 'earned_at': reward.acquired_at.timestamp()}

    def acknowledge_founder_medal(self, year):
        if type(year) is not int:
            raise UserErrors.GROWTH_ACKNOWLEDGEMENT_INVALID
        with transaction.atomic():
            User.objects.select_for_update().get(id=self.id)
            medal = self.resource_inventory.filter(reward_id=f'identity.founder.{year}', resource_type=UserResourceTypeChoice.IDENTITY).first()
            if medal is None or (medal.metadata or {}).get('revoked_at'):
                raise UserErrors.GROWTH_ACKNOWLEDGEMENT_INVALID
            if not (medal.metadata or {}).get('acknowledged_at'):
                medal.metadata = {**(medal.metadata or {}), 'acknowledged_at': timezone.now().isoformat()}
                medal.save(update_fields=['metadata'])
        self._prefetched_objects_cache = {}
        return self.calculate_growth()

    def jwt_json(self):
        return self.dictify('name', 'user_id', 'space_id', 'language', 'verified', 'official', 'operator')

    def json(self):
        return self.jsonl()

    def json_admin(self):
        data = self.jsonl()
        data['is_alive'] = self.is_alive
        data['is_deleted'] = bool(self.is_deleted)
        data['has_removal_residue'] = self.has_removal_residue() if self.is_deleted else False
        data['chat_mute'] = self.chat_mute_payload()
        return data

    def json_me(self):
        from Activity.record_shop import bubble_preferences_payload
        from User.home_city import place_payload

        payload = self.dictify(
            'name',
            'signature',
            'user_id',
            'official',
            'operator',
            'has_password',
            'language',
            'language_preference',
            'welcome_message',
            'plaza_greeting',
            'is_alive',
            'verified',
            'avatar_type',
            'avatar_uri',
            'avatar_cache_key',
            'email',
            'phone',
            'last_heartbeat',
            'email_verified_at',
            'phone_verified_at',
            'email_unbound_at',
            'phone_unbound_at',
            'is_private_account',
            'square_comment_mode',
            'is_permanent_vip',
            'chat_background_theme',
            'chat_bubble_style',
            'avatar_frame_style',
            'statement_card_style',
            'profile_card_theme',
            'show_self_avatar',
        )
        payload['chat_background_uri'] = (
            sign_private_download_url(self.chat_background_uri)
            if self.chat_background_uri
            else ''
        )
        payload['home_city'] = place_payload(self.home_city_id, self.language) if self.home_city_id else None
        payload['deletion_grace_days'] = self.deletion_grace_days
        payload['growth'] = self.calculate_growth()
        payload['welcome_message_count'] = self.welcome_message_templates.count()
        payload['resource_inventory'] = UserResourceInventory.payload_for(self)
        payload['record_shop_bubbles'] = bubble_preferences_payload(self)
        payload['growth_honor'] = self.growth_honor()
        payload['founder_medal_years'] = self.founder_medal_years()
        payload['explorer_badge_years'] = self.explorer_badge_years()
        payload['growth_level_name'] = self._dictify_growth_level_name()
        from TravelMap.unlocks import unlocked_city_bubble_styles
        payload['city_bubble_styles'] = unlocked_city_bubble_styles(self)
        payload['permanent_vip_campaign'] = PermanentVipCampaign.status_for(self)
        payload['plaza_greeting'] = self.display_plaza_greeting()
        payload['name_changed_at'] = self.name_changed_at.timestamp() if self.name_changed_at else None
        available_at = self.nickname_change_available_at()
        payload['nickname_change'] = dict(
            interval_days=self.nickname_change_interval_days(),
            available_at=available_at.timestamp() if available_at else None,
        )
        payload['chat_mute'] = self.chat_mute_payload()
        return payload


class WeChatMiniProgramIdentity(models.Model):
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='wechat_miniprogram_identities',
    )
    space = models.ForeignKey(
        'Space.Space', on_delete=models.CASCADE, related_name='wechat_miniprogram_identities',
    )
    app_id = models.CharField(max_length=64, db_index=True)
    open_id = models.CharField(max_length=128)
    union_id = models.CharField(max_length=128, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['app_id', 'open_id', 'space'], name='unique_wechat_miniprogram_identity_space',
            ),
        ]


class QQIdentity(models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='qq_identity',
    )
    space = models.ForeignKey(
        'Space.Space',
        on_delete=models.CASCADE,
        related_name='qq_identities',
    )
    qq = models.CharField(max_length=20)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['space', 'qq'], name='unique_qq_identity_space'),
        ]

    def clean(self):
        if self.user_id and self.space_id and self.user.space_id != self.space_id:
            raise ValidationError('QQ identity and user must belong to the same space.')


class GrowthEvent(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='growth_events',
    )
    event_key = models.CharField(max_length=100)
    category = models.CharField(max_length=20)
    title = models.CharField(max_length=40)
    points = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'event_key'],
                name='user_growth_event_unique',
            ),
        ]

    @classmethod
    def period_points(cls, user, prefix, period_key):
        return sum(
            cls.objects.filter(user=user, event_key__startswith=f'{prefix}:', event_key__contains=period_key)
            .values_list('points', flat=True)
        )

    def jsonl(self):
        return dict(
            key=self.event_key if self.event_key.startswith(FOUNDER_MEDAL_PREFIX) else self.event_key.split(':20', 1)[0],
            category=self.category,
            title=self.title,
            points=self.points,
            created_at=self.updated_at.timestamp(),
        )


class UserFeatureDiscovery(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='feature_discoveries')
    reward_id = models.CharField(max_length=80)
    discovered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'reward_id'], name='user_feature_discovery_unique'),
        ]

    @classmethod
    def feature_rewards(cls, user):
        if user.is_official:
            return []
        level = user.effective_growth_level()
        return [
            reward
            for unlock_level, rewards in LEVEL_REWARDS.items()
            for reward in rewards
            if (
                unlock_level <= level
                or (reward['id'] == 'capability.notification' and user.is_permanent_vip)
            )
            and reward['category'] == 'capability'
            and reward['implementation_status'] == 'live'
            and reward.get('capability_key') != 'basic'
        ]

    @classmethod
    def appearance_rewards(cls, user):
        level = user.effective_growth_level()
        owned_music_profiles = set(user.resource_inventory.filter(
            resource_type='profile', resource_key__in=MUSIC_PROFILE_UNLOCK_LEVELS,
        ).values_list('resource_key', flat=True))
        return [
            reward for unlock_level, rewards in LEVEL_REWARDS.items() for reward in rewards
            if (reward['id'] == 'bubble.liquid-glass' and unlock_level <= level)
            or (reward['category'] == 'profile' and reward['asset_key'] in MUSIC_PROFILE_UNLOCK_LEVELS
                and (unlock_level <= level or reward['asset_key'] in owned_music_profiles))
        ]

    @classmethod
    def status_for(cls, user):
        discovered = set(cls.objects.filter(user=user).values_list('reward_id', flat=True))
        features = cls.feature_rewards(user) + cls.appearance_rewards(user)
        return dict(
            features=[dict(
                reward_id=reward['id'],
                capability_key=reward['capability_key'] or f"appearance.{reward['category']}",
                required_level=reward['level'],
                title=reward['title'],
                destination=reward['destination'],
                is_new=reward['id'] not in discovered,
            ) for reward in features],
            pending_count=sum(reward['id'] not in discovered for reward in features),
        )

    @classmethod
    def discover(cls, user, reward_id):
        available = {reward['id'] for reward in cls.feature_rewards(user) + cls.appearance_rewards(user)}
        if reward_id not in available:
            raise UserErrors.FEATURE_DISCOVERY_INVALID
        cls.objects.get_or_create(user=user, reward_id=reward_id)
        return cls.status_for(user)


class UserResourceInventory(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='resource_inventory')
    resource_type = models.CharField(max_length=24, choices=UserResourceTypeChoice.to_choices(), db_index=True)
    reward_id = models.CharField(max_length=80)
    resource_key = models.CharField(max_length=80, default='', blank=True)
    source = models.CharField(max_length=24, choices=UserResourceSourceChoice.to_choices(), db_index=True)
    source_reference = models.CharField(max_length=80, default='', blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    acquired_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'reward_id'], name='user_resource_inventory_unique'),
        ]
        indexes = [
            models.Index(fields=['user', 'resource_type', 'resource_key'], name='user_resource_lookup'),
        ]

    @classmethod
    def grant(cls, user, resource_type, reward_id, resource_key='', source=UserResourceSourceChoice.SYSTEM,
              source_reference='', metadata=None):
        item, created = cls.objects.get_or_create(
            user=user,
            reward_id=reward_id,
            defaults=dict(
                resource_type=resource_type,
                resource_key=resource_key or '',
                source=source,
                source_reference=source_reference or '',
                metadata=metadata or {},
            ),
        )
        return item, created

    @classmethod
    def grant_activity_resource(cls, user, resource_type, reward_id, resource_key, activity_key, metadata=None):
        return cls.grant(
            user=user,
            resource_type=resource_type,
            reward_id=reward_id,
            resource_key=resource_key,
            source=UserResourceSourceChoice.ACTIVITY,
            source_reference=activity_key,
            metadata=metadata,
        )

    @classmethod
    def grant_growth_rewards(cls, user, level):
        resources = [
            cls(
                user=user,
                resource_type=reward['category'],
                reward_id=reward['id'],
                resource_key=reward.get('asset_key') or '',
                source=UserResourceSourceChoice.GROWTH,
                source_reference=f'level:{reward["level"]}',
            )
            for rewards in LEVEL_REWARDS.values()
            for reward in rewards
            if reward['level'] <= level
            and reward['category'] in RESOURCE_REWARD_CATEGORIES
            and reward['implementation_status'] != 'planned'
        ]
        if resources:
            cls.objects.bulk_create(resources, ignore_conflicts=True, batch_size=100)

    @classmethod
    def grant_permanent_vip_resources(cls, user, slot):
        resources = [
            cls(
                user=user,
                resource_type=resource_type,
                reward_id=reward_id,
                resource_key=resource_key,
                source=UserResourceSourceChoice.VIP_CAMPAIGN,
                source_reference='founding-100',
                metadata={'slot': slot},
            )
            for resource_type, reward_id, resource_key in PERMANENT_VIP_RESOURCES
        ]
        cls.objects.bulk_create(resources, ignore_conflicts=True, batch_size=20)

    @classmethod
    def owns(cls, user, resource_type, resource_key):
        return cls.objects.filter(
            user=user,
            resource_type=resource_type,
            resource_key=resource_key,
        ).exists()

    @classmethod
    def payload_for(cls, user):
        active = cls.objects.filter(user=user).exclude(
            resource_type='frame', resource_key__in=RETIRED_AVATAR_FRAMES,
        ).exclude(resource_type='profile', resource_key__in=RETIRED_PROFILE_CARDS)
        return [item.dictify(
            'resource_type', 'reward_id', 'resource_key', 'source', 'source_reference', 'metadata', 'acquired_at',
        ) for item in active.order_by('acquired_at', 'id')]


class PermanentVipCampaign(models.Model):
    LIMIT = 100

    key = models.CharField(max_length=32, primary_key=True, default='founding-100')
    claimed_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def phone_claim_available(cls, user):
        """LV9+ accounts are exempt; lower-level VIPs share one global phone quota."""
        if user.effective_growth_level() >= 9:
            return True
        if not user.phone or not user.phone_verified_at:
            return False
        phone_variants = account_switch_phone_variants(user.phone)
        phone_variants.update(value[1:] for value in tuple(phone_variants) if value.startswith('+86'))
        peers = User.objects.filter(
            phone__in=phone_variants,
        ).exclude(pk=user.pk).filter(
            Q(is_permanent_vip=True)
            | Q(id__in=UserResourceInventory.objects.filter(
                reward_id='vip.permanent',
            ).values('user_id'))
        )
        return not any(peer.effective_growth_level() < 9 for peer in peers)

    @classmethod
    def requirements_for(cls, user):
        return dict(
            email=bool(user.email_verified_at),
            phone=bool(user.phone and user.phone_verified_at),
            # Kept for older clients; there is no minimum claim level.
            level=True,
            phone_claim_available=cls.phone_claim_available(user),
        )

    @classmethod
    def status_for(cls, user):
        from Activity.models import ActivityCampaign, ActivityService

        campaign, _ = cls.objects.get_or_create(key='founding-100')
        activity_campaign = ActivityCampaign.objects.filter(
            key='permanent-vip-founding-100',
            enabled=True,
        ).first()
        space_activity_active = False
        participation = None
        if activity_campaign is not None:
            ActivityService.ensure_automatic_for_space(user.space)
            run = ActivityService.space_activity_for(
                activity_campaign,
                user.space,
                active_only=True,
            )
            space_activity_active = run.is_active()
            from Activity.participation import activity_participation
            participation = activity_participation([run], user.space_id)[run.pk]
        claim = UserResourceInventory.objects.filter(user=user, reward_id='vip.permanent').first()
        requirements = cls.requirements_for(user)
        return dict(
            limit=cls.LIMIT,
            claimed=campaign.claimed_count,
            remaining=max(0, cls.LIMIT - campaign.claimed_count),
            eligible=all(requirements.values()),
            requirements=requirements,
            required_level=1,
            level_thresholds=[],
            claimed_by_user=claim is not None,
            slot=(claim.metadata or {}).get('slot') if claim else None,
            active=space_activity_active and claim is None and campaign.claimed_count < cls.LIMIT,
            space_activity_active=space_activity_active,
            participation=participation,
        )

    @classmethod
    def claim_for(cls, user):
        with transaction.atomic():
            campaign, _ = cls.objects.select_for_update().get_or_create(key='founding-100')
            existing = UserResourceInventory.objects.filter(user=user, reward_id='vip.permanent').first()
            if existing:
                slot = (existing.metadata or {}).get('slot')
                UserResourceInventory.grant_permanent_vip_resources(user, slot)
            else:
                if campaign.claimed_count >= cls.LIMIT:
                    raise UserErrors.PERMANENT_VIP_CAMPAIGN_FULL
                requirements = cls.requirements_for(user)
                if requirements['phone'] and not requirements['phone_claim_available']:
                    raise UserErrors.PERMANENT_VIP_PHONE_LIMIT
                if not all(requirements.values()):
                    raise UserErrors.PERMANENT_VIP_NOT_ELIGIBLE

                slot = campaign.claimed_count + 1
                UserResourceInventory.grant_permanent_vip_resources(user, slot)
                campaign.claimed_count = slot
                campaign.save(update_fields=['claimed_count'])
                User.objects.filter(id=user.id).update(is_permanent_vip=True)
                user.is_permanent_vip = True
        user.award_growth('vip:permanent')
        return cls.status_for(user)
class UserEmojiUsage(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='emoji_usages')
    emoji = models.CharField(max_length=64)
    use_count = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'emoji'], name='unique_user_emoji_usage'),
        ]

    @classmethod
    def record_text(cls, user, text):
        counts = extract_emoji_counts(text)
        now = timezone.now()
        for emoji, count in counts.items():
            updated = cls.objects.filter(user=user, emoji=emoji).update(
                use_count=F('use_count') + count,
                last_used_at=now,
            )
            if not updated:
                try:
                    cls.objects.create(user=user, emoji=emoji, use_count=count, last_used_at=now)
                except IntegrityError:
                    cls.objects.filter(user=user, emoji=emoji).update(
                        use_count=F('use_count') + count,
                        last_used_at=now,
                    )
        return counts

    @classmethod
    def top_for_user(cls, user, limit=5):
        now = timezone.now()
        rows = list(cls.objects.filter(user=user).order_by('-last_used_at')[:200])
        rows.sort(
            key=lambda row: math.log1p(row.use_count) * math.exp(
                -max(0, (now - row.last_used_at).total_seconds()) / (30 * 86400)
            ),
            reverse=True,
        )
        return [
            dict(emoji=row.emoji, use_count=row.use_count, last_used_at=row.last_used_at.timestamp())
            for row in rows[:limit]
        ]


class AccountRoutine(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True)
    aliases = models.JSONField(default=dict)
    quiet = models.JSONField(default=dict)


class RefreshToken(models.Model):
    # Stable for one login across rotations. Pre-upgrade credentials start unlabelled.
    login_id = models.UUIDField(null=True, db_index=True)
    login_at = models.DateTimeField(null=True)
    client_label = models.CharField(max_length=72, null=True)
    login_site = models.CharField(max_length=80, null=True)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='refresh_tokens',
    )
    jti = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    def revoke(self):
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=['revoked_at'])


class OfficialLoginTicket(models.Model):
    TOKEN_LENGTH = 48
    EXPIRE_SECONDS = 60

    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='official_login_tickets', db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='official_login_tickets', db_index=True)
    token = models.CharField(max_length=96, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, space):
        official_user = space.official_user or space.ensure_official_user()
        now = timezone.now()
        cls.objects.filter(
            space=space,
            user=official_user,
            used_at__isnull=True,
        ).update(used_at=now)
        return cls.objects.create(
            space=space,
            user=official_user,
            token=get_random_string(cls.TOKEN_LENGTH),
            expires_at=now + datetime.timedelta(seconds=cls.EXPIRE_SECONDS),
        )

    @classmethod
    def exchange(cls, token: str):
        token = (token or '').strip()
        item = cls.objects.filter(
            token=token,
            used_at__isnull=True,
        ).select_related('user', 'space').order_by('-created_at').first()
        if item is None:
            raise UserErrors.OFFICIAL_LOGIN_TICKET_INVALID
        if item.expires_at <= timezone.now():
            item.used_at = timezone.now()
            item.save(update_fields=['used_at'])
            raise UserErrors.OFFICIAL_LOGIN_TICKET_EXPIRED
        item.used_at = timezone.now()
        item.save(update_fields=['used_at'])
        return item.user


class AccountSwitchTicket(models.Model):
    TOKEN_LENGTH = 48
    EXPIRE_SECONDS = 60

    source_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='issued_account_switch_tickets')
    target_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='account_switch_tickets')
    token = models.CharField(max_length=96, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def available_targets(cls, user):
        contact_filter = Q()
        if user.email and user.email_verified_at is not None:
            contact_filter |= Q(email=user.email, email_verified_at__isnull=False)
        if user.phone and user.phone_verified_at is not None:
            contact_filter |= Q(
                phone__in=account_switch_phone_variants(user.phone),
                phone_verified_at__isnull=False,
            )

        targets = User.objects.none()
        if contact_filter:
            targets = User.objects.filter(
                contact_filter,
                is_deleted=False,
                is_private_account=False,
            ).exclude(id=user.id)

        return list(targets.select_related('space').order_by('space__name', 'name'))

    @classmethod
    def issue(cls, source_user, target_user_id):
        target = next((item for item in cls.available_targets(source_user) if item.id == target_user_id), None)
        if target is None:
            raise UserErrors.ACCOUNT_SWITCH_FORBIDDEN
        now = timezone.now()
        cls.objects.filter(source_user=source_user, used_at__isnull=True).update(used_at=now)
        return cls.objects.create(
            source_user=source_user,
            target_user=target,
            token=get_random_string(cls.TOKEN_LENGTH),
            expires_at=now + datetime.timedelta(seconds=cls.EXPIRE_SECONDS),
        )

    @classmethod
    def exchange(cls, token):
        now = timezone.now()
        with transaction.atomic():
            item = cls.objects.select_for_update().select_related('target_user__space').filter(
                token=(token or '').strip(),
                used_at__isnull=True,
            ).first()
            if item is None:
                raise UserErrors.ACCOUNT_SWITCH_TICKET_INVALID
            item.used_at = now
            item.save(update_fields=['used_at'])
            if item.expires_at <= now:
                raise UserErrors.ACCOUNT_SWITCH_TICKET_EXPIRED
            if item.target_user.is_deleted:
                raise UserErrors.ACCOUNT_SWITCH_FORBIDDEN
            return item.target_user


class UserLoginLog(models.Model):
    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='login_logs', db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='login_logs', db_index=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    logged_at = models.DateTimeField(auto_now_add=True, db_index=True)

    @classmethod
    def _normalize_ip(cls, ip):
        raw = (ip or '').strip()
        if not raw:
            return None
        try:
            return str(ipaddress.ip_address(raw))
        except ValueError:
            return None

    @classmethod
    def create_for_user(cls, user: User, ip: str = None):
        return cls.objects.create(
            space_id=user.space_id,
            user=user,
            ip=cls._normalize_ip(ip),
        )


class UserContactVerificationCode(models.Model):
    CODE_LENGTH = 6
    EXPIRE_SECONDS = 10 * 60
    SEND_COOLDOWN_SECONDS = 60

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='contact_verification_codes')
    channel = models.IntegerField(choices=UserNotificationChoice.to_choices(), db_index=True)
    target = models.CharField(max_length=255, db_index=True)
    code = models.CharField(max_length=CODE_LENGTH, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def _normalize_target(cls, channel: int, target: str):
        target = (target or '').strip()
        if channel == UserNotificationChoice.EMAIL:
            return target.lower()
        return target

    @classmethod
    def issue(cls, user: User, channel: int, target: str):
        normalized_target = user.ensure_contact_available(channel, target)
        normalized_target = cls._normalize_target(channel, normalized_target)
        now = timezone.now()
        with transaction.atomic():
            User.objects.select_for_update().only('id').get(id=user.id)
            query = cls.objects.select_for_update().filter(
                user=user,
                channel=channel,
                target=normalized_target,
                used_at__isnull=True,
            )
            latest = query.order_by('-created_at').first()
            if latest and latest.created_at > now - datetime.timedelta(seconds=cls.SEND_COOLDOWN_SECONDS):
                raise UserErrors.CONTACT_CODE_TOO_FREQUENT
            query.update(used_at=now)

            code = get_random_string(cls.CODE_LENGTH, allowed_chars='0123456789')
            return cls.objects.create(
                user=user,
                channel=channel,
                target=normalized_target,
                code=code,
                expires_at=now + datetime.timedelta(seconds=cls.EXPIRE_SECONDS),
            )

    @classmethod
    def verify(cls, user: User, channel: int, target: str, code: str):
        normalized_target = cls._normalize_target(channel, target)
        code = (code or '').strip()
        item = cls.objects.filter(
            user=user,
            channel=channel,
            target=normalized_target,
            code=code,
            used_at__isnull=True,
        ).order_by('-created_at').first()
        if item is None:
            raise UserErrors.CONTACT_CODE_INVALID
        if item.expires_at <= timezone.now():
            raise UserErrors.CONTACT_CODE_EXPIRED
        item.used_at = timezone.now()
        item.save(update_fields=['used_at'])
        return item


class InstantNotificationEndpoint(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='instant_notification_endpoints')
    provider = models.CharField(max_length=16, choices=InstantNotificationProviderChoice.to_choices())
    target = models.CharField(max_length=500)
    secret = models.CharField(max_length=500, null=True, blank=True)
    enabled = models.BooleanField(default=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['user', 'provider'],
            name='unique_user_instant_provider',
        )]

    @classmethod
    def normalize(cls, provider, target, secret=None):
        provider = (provider or '').strip().lower()
        target = (target or '').strip().rstrip('/')
        secret = (secret or '').strip() or None
        if provider not in (
            InstantNotificationProviderChoice.BARK,
            InstantNotificationProviderChoice.NTFY,
            InstantNotificationProviderChoice.GOTIFY,
            InstantNotificationProviderChoice.PUSHDEER,
        ):
            raise ValueError('invalid instant notification provider')
        if provider == InstantNotificationProviderChoice.PUSHDEER:
            if not target or any(character.isspace() for character in target):
                raise ValueError('invalid pushdeer pushkey')
            if secret:
                parsed_server = urlparse(secret)
                if parsed_server.scheme not in ('http', 'https') or not parsed_server.netloc:
                    raise ValueError('invalid pushdeer server')
            return provider, target, secret
        if provider == InstantNotificationProviderChoice.BARK:
            target = normalize_bark_endpoint(target)
        parsed = urlparse(target)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError('invalid instant notification endpoint')
        if provider == InstantNotificationProviderChoice.NTFY and not parsed.path.strip('/'):
            raise ValueError('ntfy topic is required')
        if provider == InstantNotificationProviderChoice.GOTIFY and not secret:
            raise ValueError('gotify token is required')
        return provider, target, secret

    @classmethod
    def active_for_user(cls, user):
        return cls.objects.filter(user=user, enabled=True, verified_at__isnull=False).order_by('provider')

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self.save(update_fields=['enabled', 'updated_at'])
        NotificationPreference.set_preference(
            self.user,
            UserNotificationChoice.BARK,
            enabled=self.enabled or self.active_for_user(self.user).exists(),
        )
        return self

    @staticmethod
    def mask_target(target):
        if (target or '').startswith('PDU'):
            return f'{target[:6]}••••{target[-4:]}' if len(target) > 10 else 'PDU••••'
        parsed = urlparse(target or '')
        if not parsed.netloc:
            return '***'
        path = parsed.path.strip('/')
        suffix = f'/{path[:3]}•••' if path else ''
        return f'{parsed.scheme}://{parsed.netloc}{suffix}'

    def json(self):
        return dict(
            endpoint_id=self.id,
            provider=self.provider,
            target=self.target,
            masked_target=self.mask_target(self.target),
            enabled=self.enabled,
            verified_at=self.verified_at,
        )


class InstantNotificationVerification(models.Model):
    CODE_LENGTH = 6
    EXPIRE_SECONDS = 10 * 60

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='instant_notification_verifications')
    provider = models.CharField(max_length=16, choices=InstantNotificationProviderChoice.to_choices())
    target = models.CharField(max_length=500)
    secret = models.CharField(max_length=500, null=True, blank=True)
    code = models.CharField(max_length=CODE_LENGTH)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, user, provider, target, secret=None):
        provider, target, secret = InstantNotificationEndpoint.normalize(provider, target, secret)
        now = timezone.now()
        cls.objects.filter(user=user, provider=provider, used_at__isnull=True).update(used_at=now)
        return cls.objects.create(
            user=user,
            provider=provider,
            target=target,
            secret=secret,
            code=get_random_string(cls.CODE_LENGTH, allowed_chars='0123456789'),
            expires_at=now + datetime.timedelta(seconds=cls.EXPIRE_SECONDS),
        )

    @classmethod
    def verify(cls, user, verification_id, code):
        item = cls.objects.filter(
            id=verification_id,
            user=user,
            code=(code or '').strip(),
            used_at__isnull=True,
        ).first()
        if item is None or item.expires_at <= timezone.now():
            raise ValueError('invalid or expired instant notification verification')
        item.used_at = timezone.now()
        item.save(update_fields=['used_at'])
        return item


class UserPasswordRecoveryChallenge(models.Model):
    CODE_LENGTH = 6
    CODE_EXPIRE_SECONDS = 10 * 60
    RESET_EXPIRE_SECONDS = 10 * 60
    SEND_COOLDOWN_SECONDS = 60
    MAX_ATTEMPTS = 5

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_recovery_challenges')
    channel = models.IntegerField(choices=UserNotificationChoice.to_choices(), db_index=True)
    target = models.CharField(max_length=255)
    code = models.CharField(max_length=CODE_LENGTH)
    attempts = models.PositiveSmallIntegerField(default=0)
    reset_token = models.CharField(max_length=96, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    code_expires_at = models.DateTimeField(db_index=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    reset_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @staticmethod
    def recovery_channels(user):
        channels = []
        if user.email and user.email_verified_at:
            channels.append(dict(
                channel=UserNotificationChoice.EMAIL,
                type='email',
                masked=UserPasswordRecoveryChallenge.mask_email(user.email),
            ))
        if user.phone and user.phone_verified_at:
            channels.append(dict(
                channel=UserNotificationChoice.SMS,
                type='sms',
                masked=UserPasswordRecoveryChallenge.mask_phone(user.phone),
            ))
        return channels

    @staticmethod
    def mask_email(value):
        local, separator, domain = (value or '').partition('@')
        if not separator:
            return '***'
        visible = local[:2] if len(local) > 2 else local[:1]
        return f'{visible}***@{domain}'

    @staticmethod
    def mask_phone(value):
        raw = (value or '').strip()
        if len(raw) <= 7:
            return f'{raw[:2]}***{raw[-2:]}'
        return f'{raw[:3]}****{raw[-4:]}'

    @classmethod
    def find_user(cls, space, name):
        user = User.objects.filter(
            space=space,
            lower_name=(name or '').strip().lower(),
            role=UserRoleChoice.MEMBER,
            is_deleted=False,
        ).first()
        if user is None or not user.has_password or not cls.recovery_channels(user):
            raise UserErrors.PASSWORD_RECOVERY_UNAVAILABLE
        return user

    @classmethod
    def issue(cls, user, channel):
        if channel == UserNotificationChoice.EMAIL:
            target = user.email if user.email_verified_at else None
        elif channel == UserNotificationChoice.SMS:
            target = user.phone if user.phone_verified_at else None
        else:
            target = None
        if not target:
            raise UserErrors.PASSWORD_RECOVERY_CHANNEL_INVALID

        now = timezone.now()
        with transaction.atomic():
            User.objects.select_for_update().only('id').get(id=user.id)
            latest = cls.objects.filter(user=user).order_by('-created_at').first()
            if latest and latest.created_at > now - datetime.timedelta(seconds=cls.SEND_COOLDOWN_SECONDS):
                raise UserErrors.PASSWORD_RECOVERY_TOO_FREQUENT
            cls.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
            return cls.objects.create(
                user=user,
                channel=channel,
                target=target,
                code=get_random_string(cls.CODE_LENGTH, allowed_chars='0123456789'),
                code_expires_at=now + datetime.timedelta(seconds=cls.CODE_EXPIRE_SECONDS),
            )

    @classmethod
    def verify_code(cls, challenge_id, code, user_id=None, channel=None):
        now = timezone.now()
        error = None
        with transaction.atomic():
            query = cls.objects.select_for_update().filter(id=challenge_id, used_at__isnull=True)
            if user_id is not None:
                query = query.filter(user_id=user_id)
            if channel is not None:
                query = query.filter(channel=channel)
            challenge = query.first()
            if challenge is None:
                error = UserErrors.PASSWORD_RECOVERY_CODE_INVALID
            elif challenge.code_expires_at <= now:
                challenge.used_at = now
                challenge.save(update_fields=['used_at'])
                error = UserErrors.PASSWORD_RECOVERY_CODE_EXPIRED
            elif challenge.attempts >= cls.MAX_ATTEMPTS:
                error = UserErrors.PASSWORD_RECOVERY_ATTEMPTS_EXCEEDED
            elif challenge.code != (code or '').strip():
                challenge.attempts += 1
                challenge.save(update_fields=['attempts'])
                error = UserErrors.PASSWORD_RECOVERY_ATTEMPTS_EXCEEDED if challenge.attempts >= cls.MAX_ATTEMPTS else UserErrors.PASSWORD_RECOVERY_CODE_INVALID
            else:
                challenge.verified_at = now
                challenge.reset_token = get_random_string(64)
                challenge.reset_expires_at = now + datetime.timedelta(seconds=cls.RESET_EXPIRE_SECONDS)
                challenge.save(update_fields=['verified_at', 'reset_token', 'reset_expires_at'])
        if error is not None:
            raise error
        return challenge

    @classmethod
    def reset_password(cls, reset_token, new_password, user_id=None):
        now = timezone.now()
        token_query = cls.objects.filter(reset_token=(reset_token or '').strip(), used_at__isnull=True, verified_at__isnull=False)
        if user_id is not None:
            token_query = token_query.filter(user_id=user_id)
        target_user_id = token_query.values_list('user_id', flat=True).first()
        if target_user_id is None:
            raise UserErrors.PASSWORD_RECOVERY_TOKEN_INVALID
        with transaction.atomic():
            current = User.objects.select_for_update().get(pk=target_user_id)
            challenge = cls.objects.select_for_update().filter(
                reset_token=(reset_token or '').strip(),
                used_at__isnull=True,
                verified_at__isnull=False,
                user_id=current.id,
            ).first()
            if challenge is None:
                raise UserErrors.PASSWORD_RECOVERY_TOKEN_INVALID
            if not challenge.reset_expires_at or challenge.reset_expires_at <= now:
                challenge.used_at = now
                challenge.save(update_fields=['used_at'])
                raise UserErrors.PASSWORD_RECOVERY_TOKEN_EXPIRED
            target = current.email if challenge.channel == UserNotificationChoice.EMAIL and current.email_verified_at else current.phone if challenge.channel == UserNotificationChoice.SMS and current.phone_verified_at else None
            if not target or target != challenge.target or current.is_deleted:
                raise UserErrors.PASSWORD_RECOVERY_TOKEN_INVALID
            current.set_password(new_password)
            RefreshToken.objects.filter(user=current, revoked_at__isnull=True).update(revoked_at=now)
            cls.objects.filter(user=current, used_at__isnull=True).update(used_at=now)
            return current


class NotificationEventTypeChoice(Choice):
    VOICE_CALL = 11
    DIRECT_MESSAGE = 1
    GROUP_MESSAGE = 2
    GROUP_INVITE = 3
    SYSTEM = 4
    SQUARE_STATEMENT_LIKE = 5
    SQUARE_STATEMENT_COMMENT = 6
    SQUARE_COMMENT_LIKE = 7
    SQUARE_COMMENT_REPLY = 8
    SQUARE_STATEMENT_REMOVED = 9
    SQUARE_COMMENT_MENTION = 10


class NotificationRouteChannelChoice(Choice):
    WEB = 0
    EMAIL = 1
    SMS = 2
    BARK = 3


class NotificationTopicChoice(Choice):
    CHAT = 1
    SQUARE_STATEMENT_LIKE = 2
    SQUARE_STATEMENT_COMMENT = 3
    SQUARE_COMMENT_LIKE = 4
    SQUARE_COMMENT_REPLY = 5
    ONLINE = 6
    SUBMISSION = 7
    RESEARCH_TASK = 8
    RESEARCH_PROGRESS = 9
    RESEARCH_UPDATE = 10
    SQUARE_POST = 11


class NotificationAudienceChoice(Choice):
    ANY = 0
    FRIEND = 1
    OTHER = 2


class NotificationDeliveryStatusChoice(Choice):
    PENDING = 0
    SENT = 1
    FAILED = 2
    SKIPPED = 3
    PROCESSING = 4


class WebPushSubscription(models.Model):
    login_id = models.UUIDField(null=True)
    ACTIVE_LEASE_DAYS = 45
    CANONICAL_WEB_ORIGIN = 'https://sermo.jyonn.space'
    SUPPORTED_WEB_ORIGINS = frozenset({CANONICAL_WEB_ORIGIN, 'https://sermo.6-79.cn', 'https://frienden.jyonn.space', 'https://frienden.6-79.cn'})

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='web_push_subscriptions', db_index=True)
    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='web_push_subscriptions', db_index=True)
    endpoint = models.TextField()
    endpoint_digest = models.CharField(max_length=64, db_index=True)
    opted_in = models.BooleanField(default=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    origin = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, blank=True, default='')
    enabled = models.BooleanField(default=True, db_index=True)
    invalidated_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = 'objects'
        constraints = [models.UniqueConstraint(
            fields=['user', 'endpoint_digest'],
            name='unique_user_web_push_endpoint',
        )]

    @classmethod
    def register(
        cls,
        user: User,
        endpoint: str,
        p256dh: str,
        auth: str,
        origin: str,
        user_agent: str = '',
        restore_only: bool = False,
        previous_endpoint: str = '',
        login_id=None,
    ):
        normalized_endpoint = (endpoint or '').strip()
        if not normalized_endpoint or not p256dh or not auth or not origin:
            raise UserErrors.WEB_PUSH_SUBSCRIPTION_INVALID
        endpoint_digest = hashlib.sha256(normalized_endpoint.encode('utf-8')).hexdigest()
        normalized_origin = origin.strip().rstrip('/')
        origin_host = (urlparse(normalized_origin).hostname or '').lower()
        is_supported_origin = (
            normalized_origin.lower() in cls.SUPPORTED_WEB_ORIGINS
            or origin_host in {'localhost', '127.0.0.1'}
        )
        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            if login_id and not RefreshToken.objects.filter(
                user=user, login_id=login_id, revoked_at__isnull=True, expires_at__gt=timezone.now(),
            ).exists():
                return None
            current = cls.objects.filter(user=user, endpoint_digest=endpoint_digest).first()
            previous = cls.objects.filter(user=user, endpoint=previous_endpoint).first() if previous_endpoint else None
            if current and current.invalidated_at:
                return current
            if restore_only and ((current and not current.opted_in) or not (current or (previous and previous.opted_in))):
                return current
            invalidated_at = cls.objects.filter(endpoint_digest=endpoint_digest, invalidated_at__isnull=False).values_list('invalidated_at', flat=True).first()
            subscription, _created = cls.objects.update_or_create(
                user=user,
                endpoint_digest=endpoint_digest,
                defaults=dict(
                    space_id=user.space_id,
                    endpoint=normalized_endpoint,
                    p256dh=p256dh.strip(),
                    auth=auth.strip(),
                    origin=normalized_origin,
                    user_agent=(user_agent or '')[:255],
                    login_id=login_id,
                    enabled=is_supported_origin and invalidated_at is None,
                    invalidated_at=invalidated_at,
                    opted_in=True,
                ),
            )
            if previous and previous.pk != subscription.pk and subscription.enabled:
                cls.objects.filter(pk=previous.pk).update(enabled=False, opted_in=False)
        return subscription

    @classmethod
    def disable_for_user(cls, user, endpoint, previous_endpoint=''):
        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            cls.objects.filter(user=user, endpoint__in=[endpoint, previous_endpoint]).update(enabled=False, opted_in=False)

    @classmethod
    def active_for_user(cls, user: User):
        stale_before = timezone.now() - datetime.timedelta(days=cls.ACTIVE_LEASE_DAYS)
        cls.objects.filter(
            user=user,
            space_id=user.space_id,
            enabled=True,
            last_seen_at__lt=stale_before,
        ).update(enabled=False)
        return cls.objects.filter(
            user=user,
            space_id=user.space_id,
            enabled=True,
            opted_in=True,
            invalidated_at__isnull=True,
            last_seen_at__gte=stale_before,
        )

    @classmethod
    def invalidate_endpoint(cls, endpoint_digest):
        # One browser endpoint may serve several accounts; a terminal transport
        # response invalidates the endpoint for all of them, without losing consent.
        cls.objects.filter(endpoint_digest=endpoint_digest).update(enabled=False, invalidated_at=timezone.now())

    def _dictify_invalidated_at(self):
        return self.invalidated_at.timestamp() if self.invalidated_at else None

    def json(self):
        return self.dictify(
            'endpoint',
            'origin',
            'enabled',
            'opted_in',
            'last_seen_at',
            'invalidated_at',
        )


class NotificationPreference(models.Model):
    BARK_ICON_NONE = 0
    BARK_ICON_SPACE = 1
    BARK_ICON_ACTOR = 2

    CHANNEL_DEFAULT_THRESHOLDS = {
        UserNotificationChoice.EMAIL: 30,
        UserNotificationChoice.SMS: 15,
        UserNotificationChoice.BARK: 5,
    }
    EMAIL_OFFLINE_THRESHOLD_OPTIONS = (10, 20, 30, 60, 120, 180, 360, 720, 1440)

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_preferences')
    channel = models.IntegerField(choices=UserNotificationChoice.to_choices())
    enabled = models.BooleanField(default=False)
    offline_threshold_minutes = models.PositiveIntegerField(default=30)
    hide_message_content = models.BooleanField(default=False)
    open_chat_on_tap = models.BooleanField(default=True)
    bark_icon_mode = models.PositiveSmallIntegerField(default=BARK_ICON_SPACE)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'channel')

    @classmethod
    def supported_channels(cls):
        return (
            UserNotificationChoice.EMAIL,
            UserNotificationChoice.SMS,
            UserNotificationChoice.BARK,
        )


    @classmethod
    def _default_enabled(cls, user: User, channel: int):
        if channel == UserNotificationChoice.EMAIL:
            return bool(user.email) and user.email_verified_at is not None
        return False

    @classmethod
    def _default_threshold(cls, channel: int):
        return cls.CHANNEL_DEFAULT_THRESHOLDS.get(channel, 30)

    @classmethod
    def offline_threshold_options(cls, channel: int):
        if channel == UserNotificationChoice.EMAIL:
            return cls.EMAIL_OFFLINE_THRESHOLD_OPTIONS
        return ()

    @classmethod
    def validate_offline_threshold(cls, channel: int, value: int):
        options = cls.offline_threshold_options(channel)
        if options and value not in options:
            raise UserErrors.NOTIFICATION_THRESHOLD_INVALID(
                options=', '.join(str(option) for option in options),
            )
        return value

    @classmethod
    def ensure_defaults(cls, user: User):
        prefs = []
        for channel in cls.supported_channels():
            pref, _created = cls.objects.get_or_create(
                user=user,
                channel=channel,
                defaults=dict(
                    enabled=cls._default_enabled(user, channel),
                    offline_threshold_minutes=cls._default_threshold(channel),
                    bark_icon_mode=cls.BARK_ICON_SPACE,
                ),
            )
            prefs.append(pref)
        return sorted(prefs, key=lambda x: x.channel)

    @classmethod
    def set_preference(
        cls,
        user: User,
        channel: int,
        enabled=None,
        offline_threshold_minutes=None,
        hide_message_content=None,
        open_chat_on_tap=None,
        bark_icon_mode=None,
    ):
        if offline_threshold_minutes is not None:
            cls.validate_offline_threshold(channel, offline_threshold_minutes)
        pref, _created = cls.objects.get_or_create(
            user=user,
            channel=channel,
            defaults=dict(
                enabled=cls._default_enabled(user, channel),
                offline_threshold_minutes=cls._default_threshold(channel),
                hide_message_content=False,
                open_chat_on_tap=True,
                bark_icon_mode=cls.BARK_ICON_SPACE,
            ),
        )
        updates = []
        was_enabled = pref.enabled
        if enabled is not None:
            pref.enabled = bool(enabled)
            updates.append('enabled')
        if offline_threshold_minutes is not None and channel != UserNotificationChoice.BARK:
            pref.offline_threshold_minutes = offline_threshold_minutes
            updates.append('offline_threshold_minutes')
        if hide_message_content is not None:
            pref.hide_message_content = bool(hide_message_content)
            updates.append('hide_message_content')
        if open_chat_on_tap is not None:
            pref.open_chat_on_tap = bool(open_chat_on_tap)
            updates.append('open_chat_on_tap')
        if bark_icon_mode is not None:
            pref.bark_icon_mode = bark_icon_mode
            updates.append('bark_icon_mode')
        if updates:
            pref.save(update_fields=updates)
        if (
            enabled is not None
            and bool(enabled)
            and not was_enabled
            and channel != UserNotificationChoice.BARK
        ):
            from Message.models import Message
            NotificationChannelCursor.objects.update_or_create(
                user=user,
                channel=channel,
                defaults={'last_message_id': Message.objects.aggregate(value=Max('id'))['value'] or 0},
            )
        return pref

    def json(self):
        payload = self.dictify(
            'channel',
            'enabled',
            'offline_threshold_minutes',
            'hide_message_content',
            'open_chat_on_tap',
            'bark_icon_mode',
        )
        if self.channel == UserNotificationChoice.BARK:
            payload['offline_threshold_minutes'] = None
        payload['offline_threshold_options'] = list(self.offline_threshold_options(self.channel))
        return payload


class NotificationTopicPreference(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_topic_preferences')
    channel = models.IntegerField(choices=NotificationRouteChannelChoice.to_choices())
    topic = models.IntegerField(choices=NotificationTopicChoice.to_choices())
    audience = models.IntegerField(choices=NotificationAudienceChoice.to_choices(), default=NotificationAudienceChoice.ANY)
    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['user', 'channel', 'topic', 'audience'],
            name='unique_notification_topic_pref',
        )]

    @classmethod
    def supports_channel(cls, topic, channel):
        if topic == NotificationTopicChoice.ONLINE:
            return channel == NotificationRouteChannelChoice.BARK
        return True

    @classmethod
    def default_enabled(cls, channel, topic):
        return channel != NotificationRouteChannelChoice.SMS and cls.supports_channel(topic, channel)

    @classmethod
    def is_enabled_for_event(cls, event, channel):
        if (event.payload or {}).get('kind') == 'voice_call':
            from Chat.models import ChatUserPreference
            if ChatUserPreference.silenced().filter(user=event.user, chat_id=event.payload.get('chat_id')).exists():
                return False
        topic = event.topic()
        if topic is None:
            return True
        if not cls.supports_channel(topic, channel):
            return False
        return cls.effective_enabled(event.user,channel,topic)

    @classmethod
    def effective_enabled(cls,user,channel,topic,existing=None):
        if existing is None:
            existing={(p.channel,p.topic,p.audience):p.enabled for p in cls.objects.filter(user=user,channel=channel,topic=topic)}
        if (channel,topic,0) in existing:
            return existing[channel,topic,0]
        if topic in (2,3,4,5) and (channel,topic,1) in existing:
            return existing[channel,topic,1]
        return cls.default_enabled(channel,topic)

    @classmethod
    def matrix(cls, user):
        existing = {(item.channel, item.topic, item.audience): item.enabled for item in cls.objects.filter(user=user)}
        rows = []
        for channel in range(4):
            for topic in range(1, 12):
                audiences = (NotificationAudienceChoice.ANY,)
                for audience in audiences:
                    supported = cls.supports_channel(topic, channel)
                    rows.append(dict(
                        channel=channel,
                        topic=topic,
                        audience=audience,
                        supported=supported,
                        enabled=supported and cls.effective_enabled(user,channel,topic,existing),
                    ))
        return rows

    @classmethod
    def set_enabled(cls, user, channel, topic, audience, enabled):
        audience = NotificationAudienceChoice.ANY
        enabled = bool(enabled) and cls.supports_channel(topic, channel)
        pref, _ = cls.objects.update_or_create(
            user=user, channel=channel, topic=topic, audience=audience, defaults=dict(enabled=enabled),
        )
        return pref


class UserWebReminderPreference(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='web_reminder_preference')
    sound_enabled = models.BooleanField(default=True)
    title_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def ensure(cls, user: User):
        pref, _created = cls.objects.get_or_create(
            user=user,
            defaults=dict(
                sound_enabled=True,
                title_enabled=True,
            ),
        )
        return pref

    @classmethod
    def set_preference(cls, user: User, sound_enabled=None, title_enabled=None):
        pref = cls.ensure(user)
        updates = []
        if sound_enabled is not None:
            pref.sound_enabled = bool(sound_enabled)
            updates.append('sound_enabled')
        if title_enabled is not None:
            pref.title_enabled = bool(title_enabled)
            updates.append('title_enabled')
        if updates:
            pref.save(update_fields=updates)
        return pref

    def json(self):
        return self.dictify(
            'sound_enabled',
            'title_enabled',
        )


class UserGestureLockPreference(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='gesture_lock_preference')
    enabled = models.BooleanField(default=False)
    pattern_hash = models.CharField(max_length=128, blank=True, default='')
    salt = models.CharField(max_length=64, blank=True, default='')
    lock_after_minutes = models.PositiveSmallIntegerField(default=User.vldt.GESTURE_LOCK_MIN_MINUTES)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def ensure(cls, user: User):
        pref, _created = cls.objects.get_or_create(user=user)
        return pref

    @classmethod
    def normalize_lock_after_minutes(cls, value):
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            minutes = User.vldt.GESTURE_LOCK_MIN_MINUTES
        return min(
            User.vldt.GESTURE_LOCK_MAX_MINUTES,
            max(User.vldt.GESTURE_LOCK_MIN_MINUTES, minutes),
        )

    @classmethod
    def set_preference(
            cls,
            user: User,
            enabled=None,
            pattern_hash=None,
            salt=None,
            lock_after_minutes=None,
    ):
        pref = cls.ensure(user)
        updates = []
        if enabled is not None:
            pref.enabled = bool(enabled)
            updates.append('enabled')
        if pattern_hash is not None:
            pref.pattern_hash = pattern_hash.strip()
            updates.append('pattern_hash')
        if salt is not None:
            pref.salt = salt.strip()
            updates.append('salt')
        if lock_after_minutes is not None:
            pref.lock_after_minutes = cls.normalize_lock_after_minutes(lock_after_minutes)
            updates.append('lock_after_minutes')
        if updates:
            pref.save(update_fields=updates)
        return pref

    def json(self):
        return self.dictify(
            'enabled',
            'pattern_hash',
            'salt',
            'lock_after_minutes',
        )


class UserStateEventKindChoice(Choice):
    SCHEDULED_CHANGED = 'scheduled.changed'
    CHAT_READ = 'chat.read'
    CHAT_SHORTCUTS_CHANGED = 'chat_shortcuts.changed'
    CHATS_CHANGED = 'chats.changed'
    FRIENDS_CHANGED = 'friends.changed'
    FRIEND_REQUESTS_CHANGED = 'friend_requests.changed'


class UserStateEvent(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='state_events', db_index=True)
    kind = models.CharField(max_length=32, choices=UserStateEventKindChoice.to_choices(), db_index=True)
    resource_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', 'id'], name='user_state_user_id_idx'),
        ]

    @classmethod
    def emit(cls, user, kind, resource_id=None):
        if user is None or user.is_deleted:
            return None
        return cls.objects.create(user=user, kind=kind, resource_id=resource_id)

    @classmethod
    def emit_many(cls, users, kind, resource_id=None):
        user_ids = {
            int(user.id if isinstance(user, User) else user)
            for user in users
            if user is not None
        }
        if not user_ids:
            return []
        valid_user_ids = User.objects.filter(id__in=user_ids, is_deleted=False).values_list('id', flat=True)
        return cls.objects.bulk_create([
            cls(user_id=user_id, kind=kind, resource_id=resource_id)
            for user_id in valid_user_ids
        ])

    @classmethod
    def baseline(cls, user):
        return cls.objects.filter(user=user).aggregate(latest=Max('id'))['latest'] or 0

    def json(self):
        return dict(
            event_id=self.id,
            kind=self.kind,
            resource_id=self.resource_id,
            created_at=self.created_at.timestamp(),
        )


class NotificationEvent(models.Model):
    SQUARE_COMMENT_TYPES = (
        NotificationEventTypeChoice.SQUARE_STATEMENT_COMMENT,
        NotificationEventTypeChoice.SQUARE_COMMENT_LIKE,
        NotificationEventTypeChoice.SQUARE_COMMENT_REPLY,
        NotificationEventTypeChoice.SQUARE_COMMENT_MENTION,
    )
    SQUARE_TYPES = (*SQUARE_COMMENT_TYPES, NotificationEventTypeChoice.SQUARE_STATEMENT_LIKE,
                    NotificationEventTypeChoice.SQUARE_STATEMENT_REMOVED)

    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='notification_events', db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_events', db_index=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='notification_actors',
        null=True,
        blank=True,
    )
    event_type = models.IntegerField(choices=NotificationEventTypeChoice.to_choices(), db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_read = models.BooleanField(default=False, db_index=True)

    def _dictify_created_at(self):
        return self.created_at.timestamp()

    @cached_property
    def instant_push_created_at(self):
        message_id = (self.payload or {}).get('message_id')
        if message_id and self.event_type in (
            NotificationEventTypeChoice.DIRECT_MESSAGE,
            NotificationEventTypeChoice.GROUP_MESSAGE,
        ):
            from Message.models import Message
            created_at = Message.objects.filter(pk=message_id).values_list('created_at', flat=True).first()
            if created_at is not None:
                return created_at
        return self.created_at

    def topic(self):
        payload = self.payload or {}
        category=payload.get('notification_category')
        if category is None and self.event_type in (1,2) and payload.get('message_id'):
            from Message.models import Message
            from User.notification_routing import message_category
            message=Message.objects.select_related('chat').filter(pk=payload['message_id']).first()
            if message:category=message_category(message)
        if category == 'submission':
            return NotificationTopicChoice.SUBMISSION
        if payload.get('kind') == 'research_task':
            return NotificationTopicChoice.RESEARCH_TASK
        if payload.get('kind') == 'research_progress':
            return NotificationTopicChoice.RESEARCH_PROGRESS
        if category == 'research' or payload.get('kind') == 'research_update':
            return NotificationTopicChoice.RESEARCH_UPDATE
        if payload.get('kind') == 'friend_statement':
            return NotificationTopicChoice.SQUARE_POST
        if payload.get('kind') in ('friend_request','friend_request_accepted','group_invite','group_invite_response'):
            return NotificationTopicChoice.CHAT
        return {
            NotificationEventTypeChoice.VOICE_CALL: NotificationTopicChoice.CHAT,
            NotificationEventTypeChoice.DIRECT_MESSAGE: NotificationTopicChoice.CHAT,
            NotificationEventTypeChoice.GROUP_MESSAGE: NotificationTopicChoice.CHAT,
            NotificationEventTypeChoice.SQUARE_STATEMENT_LIKE: NotificationTopicChoice.SQUARE_STATEMENT_LIKE,
            NotificationEventTypeChoice.SQUARE_STATEMENT_COMMENT: NotificationTopicChoice.SQUARE_STATEMENT_COMMENT,
            NotificationEventTypeChoice.SQUARE_COMMENT_LIKE: NotificationTopicChoice.SQUARE_COMMENT_LIKE,
            NotificationEventTypeChoice.SQUARE_COMMENT_REPLY: NotificationTopicChoice.SQUARE_COMMENT_REPLY,
            NotificationEventTypeChoice.SQUARE_COMMENT_MENTION: NotificationTopicChoice.SQUARE_COMMENT_REPLY,
        }.get(self.event_type, NotificationTopicChoice.ONLINE if (self.payload or {}).get('kind') == 'peer_online' else None)

    def audience(self):
        return NotificationAudienceChoice.ANY

    def json(self):
        anonymous_actor = bool((self.payload or {}).get('anonymous_actor'))
        actor = self.actor.tiny_json() if self.actor_id and not anonymous_actor else None
        if anonymous_actor:
            actor = dict(user_id=0, name='', anonymous=True)
        return dict(
            notification_event_id=self.id,
            event_type=self.event_type,
            topic=self.topic(),
            audience=self.audience(),
            actor=actor,
            payload=self.payload or {},
            is_read=self.is_read,
            created_at=self.created_at.timestamp(),
        )

    @classmethod
    def visible_for(cls, user):
        from Square.models import StatementComment

        # Older events without a comment ID have no linked comment to open.
        visible_ids = StatementComment.visible_for(user).order_by().values('pk')
        from Chat.research_inbox import active_projects
        # The general event feed must respect the same project membership as the inbox.
        projects = active_projects(user).order_by().values('pk')
        return cls.objects.filter(user=user).alias(
            research_project_id=Cast(KeyTextTransform('project_id', 'payload'), BigIntegerField()),
            linked_comment_id=Cast(KeyTextTransform('comment_id', 'payload'), BigIntegerField()),
        ).filter(
            ~Q(event_type__in=cls.SQUARE_COMMENT_TYPES)
            | ~Q(payload__has_key='comment_id')
            | Q(linked_comment_id__in=visible_ids)
        ).filter(
            ~Q(payload__has_key='notification_category') | ~Q(payload__notification_category='research')
            | (Q(research_project_id__in=projects) if user.space.research_enabled else Q(pk__in=[]))
        )

    @classmethod
    def square_comment_available(cls, user, event_type, comment_id):
        if event_type not in cls.SQUARE_COMMENT_TYPES or comment_id is None:
            return True
        from Square.models import StatementComment
        return StatementComment.visible_for(user).filter(pk=comment_id).exists()

    @classmethod
    def mark_square_events_read(cls, user, statement_id=None):
        unread = cls.visible_for(user).filter(is_read=False, event_type__in=cls.SQUARE_TYPES)
        target = unread.filter(payload__statement_id=statement_id) if statement_id is not None else unread
        updated = target.update(is_read=True)
        return updated, unread.count()

    def render_delivery_message(
        self,
        hide_message_content=False,
    ):
        language = self.user.language if self.user_id else translation.get_language()
        with translation.override(language):
            return self._render_delivery_message(
                hide_message_content=hide_message_content,
            )

    def _render_delivery_message(
        self,
        hide_message_content=False,
    ):
        payload = self.payload or {}
        actor_name = str(_('Anonymous user')) if payload.get('anonymous_actor') else self.actor.name if self.actor_id else None

        if payload.get('kind') == 'voice_call':
            return str(_('Call')), str(_('Incoming call.')) if hide_message_content else str(_('{name} is calling you.').format(name=actor_name or _('Someone')))

        if self.event_type == NotificationEventTypeChoice.DIRECT_MESSAGE:
            if hide_message_content:
                return str(_('New message')), str(_('You received a message.'))
            title = _('New direct message')
            body = payload.get('content') or _('You have received a new direct message.')
            if actor_name:
                title = _('New message from {name}').format(name=actor_name)
            return str(title), str(body)

        if self.event_type == NotificationEventTypeChoice.GROUP_MESSAGE:
            if hide_message_content:
                return str(_('New message')), str(_('You received a message.'))
            title = _('New group message')
            body = payload.get('content') or _('You have received a new group message.')
            if actor_name:
                title = _('New group message from {name}').format(name=actor_name)
            return str(title), str(body)

        kind = payload.get('kind')
        if kind in ('research_task','research_progress','research_update'):
            from Chat.research_notifications import notification_text
            return notification_text(payload, actor_name, hide_message_content)
        if kind == 'friend_request':
            title = _('New friend request')
            body = _('You have received a new friend request.')
            if actor_name:
                body = _('{name} sent you a friend request.').format(name=actor_name)
            return str(title), str(body)
        if kind == 'friend_request_accepted':
            title = _('Friend request accepted')
            body = _('Your friend request has been accepted.')
            if actor_name:
                body = _('{name} accepted your friend request.').format(name=actor_name)
            return str(title), str(body)
        if kind == 'group_invite':
            title = _('Group invite')
            group_name = payload.get('chat_name') or _('a group')
            body = _('You are invited to join {group}.').format(group=group_name)
            return str(title), str(body)
        if kind == 'group_invite_response':
            title = _('Group invite response')
            accepted = payload.get('accepted')
            body = _('A user responded to your invite.')
            if accepted is True:
                body = _('A user accepted your group invite.')
            elif accepted is False:
                body = _('A user rejected your group invite.')
            return str(title), str(body)
        if kind == 'friend_statement':
            title = _('{name} posted a statement').format(name=actor_name or _('A friend'))
            return str(title), str(_('Open FRIENDEN to view it.'))
        if kind == 'peer_online':
            title = _('Friend online')
            body = _('{name} is online now.').format(name=actor_name or _('Your friend'))
            return str(title), str(body)

        square_messages = {
            NotificationEventTypeChoice.SQUARE_STATEMENT_LIKE: (_('New like'), _('{name} liked your statement.')),
            NotificationEventTypeChoice.SQUARE_STATEMENT_COMMENT: (_('New comment'), _('{name} commented on your statement.')),
            NotificationEventTypeChoice.SQUARE_COMMENT_LIKE: (_('Comment liked'), _('{name} liked your comment.')),
            NotificationEventTypeChoice.SQUARE_COMMENT_REPLY: (_('New reply'), _('{name} replied to your comment.')),
            NotificationEventTypeChoice.SQUARE_COMMENT_MENTION: (_('New mention'), _('{name} mentioned you in a comment.')),
        }
        if self.event_type in square_messages:
            title, template = square_messages[self.event_type]
            return str(title), str(template.format(name=actor_name or _('Someone')))

        return str(_('System notification')), str(_('You have a new notification.'))

    @classmethod
    def _message_recipients(cls, chat, actor: User):
        from Chat.models import ChatMember, ChatMemberStatusChoice, ChatUserPreference

        users = [
            item.user for item in ChatMember.objects.filter(
                chat=chat,
                status=ChatMemberStatusChoice.ACTIVE,
            ).select_related('user')
        ]
        muted_user_ids = set(ChatUserPreference.silenced().filter(chat=chat).values_list('user_id', flat=True))
        return [
            user for user in users
            if user.id != actor.id and not user.is_deleted and user.id not in muted_user_ids
        ]

    @classmethod
    def _message_event_type(cls, chat):
        if chat.group:
            return NotificationEventTypeChoice.GROUP_MESSAGE
        return NotificationEventTypeChoice.DIRECT_MESSAGE

    @classmethod
    def emit_message_notifications(cls, message, actor: User, enqueue=True, *, include_system=False):
        from Message.models import MessageTypeChoice

        if message.type == MessageTypeChoice.SYSTEM and not include_system:
            return []
        event_type = cls._message_event_type(message.chat)
        payload = dict(
            chat_id=message.chat_id,
            chat_name=message.chat.title or '',
            message_id=message.id,
            message_type=message.type,
            content=message.preview_text(),
        )
        if message.is_anonymous:
            payload['anonymous_actor'] = True
        from User.notification_routing import message_category
        payload['notification_category']=message_category(message)
        created_events = []
        for user in cls._message_recipients(message.chat, actor):
            for pref in NotificationPreference.ensure_defaults(user):
                if pref.channel == UserNotificationChoice.BARK:
                    continue
                NotificationChannelCursor.objects.get_or_create(
                    user=user,
                    channel=pref.channel,
                    defaults={'last_message_id': max(0, message.id - 1)},
                )
            event = cls.objects.create(
                space_id=user.space_id,
                user=user,
                actor=None if message.is_anonymous else actor,
                event_type=event_type,
                payload=payload,
            )
            created_events.append(event)
        if enqueue:
            cls._enqueue_deliveries_after_commit([event.id for event in created_events])
        return created_events

    @classmethod
    def _enqueue_deliveries_after_commit(cls, event_ids):
        event_ids = tuple(event_ids)
        if not event_ids:
            return

        def start():
            threading.Thread(
                target=cls._enqueue_deliveries,
                args=(event_ids,),
                daemon=True,
                name='notification-delivery',
            ).start()

        transaction.on_commit(start)

    @classmethod
    def _enqueue_deliveries(cls, event_ids):
        close_old_connections()
        try:
            events = cls.objects.filter(id__in=event_ids).select_related('user', 'actor', 'space')
            events_by_id = {event.id: event for event in events}
            for event_id in event_ids:
                event = events_by_id.get(event_id)
                if event is not None:
                    if event.event_type in (
                        NotificationEventTypeChoice.DIRECT_MESSAGE,
                        NotificationEventTypeChoice.GROUP_MESSAGE,
                    ):
                        NotificationDelivery.enqueue_web_for_event(event)
                        NotificationDelivery.enqueue_instant_for_event(event)
                    else:
                        NotificationDelivery.enqueue_for_event(event)
        except Exception:
            logger.exception('Failed to enqueue notification deliveries for events %s', event_ids)
        finally:
            close_old_connections()

    @classmethod
    def emit_system_event(cls, user: User, actor: User, payload: dict):
        event = cls.objects.create(
            space_id=user.space_id,
            user=user,
            actor=actor,
            event_type=NotificationEventTypeChoice.SYSTEM,
            payload=payload or {},
        )
        cls._enqueue_deliveries_after_commit([event.id])
        return event

    @classmethod
    def emit_square_event(cls, user, actor, event_type, statement_id, comment_id=None, anonymous_actor=False):
        if user.id == actor.id or not cls.square_comment_available(user, event_type, comment_id):
            return None
        event = cls.objects.create(
            space_id=user.space_id,
            user=user,
            actor=None if anonymous_actor else actor,
            event_type=event_type,
            payload=dict(statement_id=statement_id, comment_id=comment_id, anonymous_actor=bool(anonymous_actor)),
        )
        cls._enqueue_deliveries_after_commit([event.id])
        return event


class NotificationChannelCursor(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_channel_cursors')
    channel = models.IntegerField(choices=UserNotificationChoice.to_choices())
    last_message_id = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'channel')

    @classmethod
    def process_due(cls, limit_users=200):
        from Chat.models import ChatReadState, ChatUserPreference
        from Message.models import Message, MessageTypeChoice

        NotificationDelivery._recover_abandoned_dispatches()
        snapshot_max_id = Message.objects.aggregate(value=Max('id'))['value'] or 0
        if snapshot_max_id <= 0:
            return dict(
                users=0,
                dispatches=0,
                sent=0,
                failed=0,
                advanced=0,
                deferred=0,
                snapshot_message_id=0,
            )

        cursor_rows = cls.objects.filter(
            user_id=OuterRef('user_id'),
            channel=OuterRef('channel'),
        )
        preferences = (
            NotificationPreference.objects.filter(enabled=True).exclude(channel=UserNotificationChoice.BARK)
            .annotate(
                cursor_message_id=Subquery(cursor_rows.values('last_message_id')[:1]),
                cursor_updated_at=Subquery(cursor_rows.values('updated_at')[:1]),
            )
            .filter(cursor_message_id__lt=snapshot_max_id)
            .select_related('user')
            .order_by('cursor_updated_at', 'user_id', 'channel')
            .iterator(chunk_size=max(100, limit_users))
        )
        summary = dict(
            users=0,
            dispatches=0,
            sent=0,
            failed=0,
            advanced=0,
            deferred=0,
            snapshot_message_id=snapshot_max_id,
        )
        seen_users = set()
        for pref in preferences:
            if len(seen_users) >= limit_users:
                break
            user = pref.user
            cursor, _created = cls.objects.get_or_create(
                user=user,
                channel=pref.channel,
                defaults={'last_message_id': snapshot_max_id},
            )
            if cursor.last_message_id >= snapshot_max_id:
                continue
            if not NotificationDelivery._channel_available(user, pref.channel):
                cursor.last_message_id = snapshot_max_id
                cursor.save(update_fields=['last_message_id', 'updated_at'])
                summary['advanced'] += 1
                seen_users.add(user.id)
                continue
            if not NotificationDelivery._offline_threshold_reached(user, pref.offline_threshold_minutes):
                cursor.save(update_fields=['updated_at'])
                summary['deferred'] += 1
                seen_users.add(user.id)
                continue
            if NotificationDelivery._email_cooldown_active(user, pref):
                cursor.save(update_fields=['updated_at'])
                summary['deferred'] += 1
                seen_users.add(user.id)
                continue

            events = list(
                NotificationEvent.objects.filter(
                    user=user,
                    event_type__in=NotificationDelivery.MESSAGE_EVENT_TYPES,
                    payload__message_id__gt=cursor.last_message_id,
                    payload__message_id__lte=snapshot_max_id,
                ).select_related('actor', 'space').order_by('id')
            )
            message_ids = [int((event.payload or {}).get('message_id') or 0) for event in events]
            messages = {
                message.id: message for message in Message.objects.filter(
                    id__in=message_ids,
                    is_deleted=False,
                ).exclude(type=MessageTypeChoice.SYSTEM).select_related('chat', 'user')
            }
            chat_ids = {message.chat_id for message in messages.values()}
            read_at = {
                state.chat_id: state
                for state in ChatReadState.objects.filter(user=user, chat_id__in=chat_ids)
            }
            muted_chat_ids = set(ChatUserPreference.silenced().filter(
                user=user,
                chat_id__in=chat_ids,
            ).values_list('chat_id', flat=True))

            deliverable_events = []
            for event in events:
                message_id = int((event.payload or {}).get('message_id') or 0)
                message = messages.get(message_id)
                if message is None or message.user_id == user.id or message.chat_id in muted_chat_ids:
                    continue
                if not NotificationTopicPreference.is_enabled_for_event(event, pref.channel):
                    continue
                state = read_at.get(message.chat_id)
                if state and state.covers(message.submission_visible_at or message.created_at, message.pk):
                    continue
                if not Message.visible_for_user(message.chat, user).filter(id=message.id).exists():
                    continue
                deliverable_events.append(event)

            if not deliverable_events:
                cursor.last_message_id = snapshot_max_id
                cursor.save(update_fields=['last_message_id', 'updated_at'])
                summary['advanced'] += 1
                seen_users.add(user.id)
                continue

            deliveries = []
            dispatch_in_progress = False
            for event in deliverable_events:
                delivery, _created = NotificationDelivery.get_or_create_for_route(
                    event,
                    pref.channel,
                )
                if delivery.status == NotificationDeliveryStatusChoice.PROCESSING:
                    dispatch_in_progress = True
                    continue
                if delivery.status in (
                    NotificationDeliveryStatusChoice.SENT,
                    NotificationDeliveryStatusChoice.FAILED,
                    NotificationDeliveryStatusChoice.SKIPPED,
                ):
                    continue
                deliveries.append(delivery)

            if dispatch_in_progress:
                continue
            if deliveries:
                NotificationDelivery._attempt_send_message_digest(deliveries, pref)
                summary['dispatches'] += 1
            if all(delivery.status in (
                NotificationDeliveryStatusChoice.SENT,
                NotificationDeliveryStatusChoice.FAILED,
                NotificationDeliveryStatusChoice.SKIPPED,
            ) for delivery in deliveries):
                cursor.last_message_id = snapshot_max_id
                cursor.save(update_fields=['last_message_id', 'updated_at'])
                summary['sent'] += sum(
                    delivery.status == NotificationDeliveryStatusChoice.SENT for delivery in deliveries
                )
                summary['failed'] += sum(
                    delivery.status == NotificationDeliveryStatusChoice.FAILED for delivery in deliveries
                )
                summary['advanced'] += 1
            else:
                summary['failed'] += sum(
                    delivery.status == NotificationDeliveryStatusChoice.FAILED for delivery in deliveries
                )
            seen_users.add(user.id)
        summary['users'] = len(seen_users)
        return summary


class NotificationDelivery(models.Model):
    DIGEST_CHAT_LIMIT = 3
    DIGEST_MESSAGE_LIMIT_PER_CHAT = 5
    PROCESSING_LEASE_MINUTES = 15
    MIN_EMAIL_INTERVAL_MINUTES = 5
    MESSAGE_EVENT_TYPES = (
        NotificationEventTypeChoice.DIRECT_MESSAGE,
        NotificationEventTypeChoice.GROUP_MESSAGE,
    )

    event = models.ForeignKey(NotificationEvent, on_delete=models.CASCADE, related_name='deliveries', db_index=True)
    channel = models.IntegerField(choices=UserNotificationChoice.to_choices())
    route_key = models.CharField(max_length=80, default='channel', db_index=True)
    instant_endpoint = models.ForeignKey(
        InstantNotificationEndpoint,
        on_delete=models.SET_NULL,
        related_name='deliveries',
        null=True,
        blank=True,
    )
    web_subscription = models.ForeignKey(
        WebPushSubscription,
        on_delete=models.SET_NULL,
        related_name='deliveries',
        null=True,
        blank=True,
    )
    status = models.IntegerField(
        choices=NotificationDeliveryStatusChoice.to_choices(),
        default=NotificationDeliveryStatusChoice.PENDING,
        db_index=True,
    )
    detail = models.CharField(max_length=255, null=True, blank=True)
    client_received_at = models.DateTimeField(null=True, blank=True)
    notification_submitted_at = models.DateTimeField(null=True, blank=True)
    client_error = models.CharField(max_length=64, null=True, blank=True, default='')
    attempted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['event', 'route_key'],
            name='unique_notification_delivery_route',
        )]

    @classmethod
    def _route_key(cls, channel, instant_endpoint=None, web_subscription=None):
        if web_subscription is not None:
            return f'web:{web_subscription.id}'
        if instant_endpoint is not None:
            return f'instant:{instant_endpoint.id}'
        return f'channel:{channel}'

    @classmethod
    def get_or_create_for_route(
        cls,
        event,
        channel,
        instant_endpoint=None,
        web_subscription=None,
        defaults=None,
    ):
        values = dict(defaults or {})
        values.update(
            channel=channel,
            instant_endpoint=instant_endpoint,
            web_subscription=web_subscription,
        )
        return cls.objects.get_or_create(
            event=event,
            route_key=cls._route_key(channel, instant_endpoint, web_subscription),
            defaults=values,
        )

    @classmethod
    def _recover_abandoned_dispatches(cls):
        stale_before = timezone.now() - datetime.timedelta(minutes=cls.PROCESSING_LEASE_MINUTES)
        return cls.objects.filter(
            status=NotificationDeliveryStatusChoice.PROCESSING,
            attempted_at__lt=stale_before,
        ).update(
            status=NotificationDeliveryStatusChoice.SKIPPED,
            detail='dispatch_outcome_unknown',
        )

    @classmethod
    def _claim_pending(cls, deliveries):
        ids = [delivery.id for delivery in deliveries if delivery.id]
        if not ids:
            return []
        token = f'dispatching:{get_random_string(24)}'
        attempted_at = timezone.now()
        cls.objects.filter(
            id__in=ids,
            status=NotificationDeliveryStatusChoice.PENDING,
        ).update(
            status=NotificationDeliveryStatusChoice.PROCESSING,
            detail=token,
            attempted_at=attempted_at,
        )
        claimed_ids = set(cls.objects.filter(
            id__in=ids,
            status=NotificationDeliveryStatusChoice.PROCESSING,
            detail=token,
        ).values_list('id', flat=True))
        claimed = [delivery for delivery in deliveries if delivery.id in claimed_ids]
        for delivery in claimed:
            delivery.status = NotificationDeliveryStatusChoice.PROCESSING
            delivery.detail = token
            delivery.attempted_at = attempted_at
        return claimed

    @classmethod
    def _email_cooldown_active(cls, user, pref):
        if pref.channel != UserNotificationChoice.EMAIL:
            return False
        interval_minutes = min(60, max(
            cls.MIN_EMAIL_INTERVAL_MINUTES,
            int(pref.offline_threshold_minutes or 0),
        ))
        last_attempt = cls.objects.filter(
            event__user=user,
            channel=UserNotificationChoice.EMAIL,
            attempted_at__isnull=False,
        ).exclude(
            # A research reminder discarded before dispatch must not delay a newer request.
            status=NotificationDeliveryStatusChoice.SKIPPED, detail='research_read_or_unavailable',
        ).aggregate(value=Max('attempted_at'))['value']
        return bool(last_attempt and last_attempt > timezone.now() - datetime.timedelta(minutes=interval_minutes))

    @classmethod
    def _channel_available(cls, user: User, channel: int):
        if channel == UserNotificationChoice.EMAIL:
            return bool(user.email) and user.email_verified_at is not None
        if channel == UserNotificationChoice.SMS:
            return bool(user.phone) and user.phone_verified_at is not None
        if channel == UserNotificationChoice.BARK:
            return InstantNotificationEndpoint.active_for_user(user).exists()
        return False

    @classmethod
    def enqueue_web_for_event(cls, event: NotificationEvent):
        if not NotificationTopicPreference.is_enabled_for_event(event, NotificationRouteChannelChoice.WEB):
            return []
        subscriptions = list(WebPushSubscription.active_for_user(event.user))
        deliveries = []
        for subscription in subscriptions:
            delivery, created = cls.get_or_create_for_route(
                event,
                UserNotificationChoice.UNSET,
                web_subscription=subscription,
            )
            if created:
                deliveries.append(delivery)
        if deliveries:
            with ThreadPoolExecutor(
                max_workers=min(4, len(deliveries)),
                thread_name_prefix='web-push',
            ) as executor:
                list(executor.map(cls._attempt_send_web_isolated, deliveries))
        return deliveries

    @staticmethod
    def _attempt_send_web_isolated(delivery):
        close_old_connections()
        try:
            return delivery._attempt_send_web()
        finally:
            close_old_connections()

    def _web_payload(self):
        from User.web_push_receipts import receipt_token
        payload = dict(self.event.payload or {})
        if payload.get('project_id') and payload.get('notification_category') == 'research':
            from Chat.research_notifications import destination
            payload['research_query'] = destination(payload, self.event_id)
        official_user = self.event.space.official_user
        payload.update(
            notification_event_id=self.event_id,
            receipt_token=receipt_token(self),
            event_type=self.event.event_type,
            space_slug=self.event.space.slug,
            icon=official_user.tiny_json().get('avatar_uri') if official_user else '',
        )
        return payload

    def _web_notification_text(self):
        from Message.models import MessageTypeChoice

        event = self.event
        payload = event.payload or {}
        language = event.user.language if event.user_id else translation.get_language()
        with translation.override(language):
            actor_name = str(_('Anonymous user')) if payload.get('anonymous_actor') else event.actor.name if event.actor_id else ''
            message_type = payload.get('message_type')
            natural_bodies = {
                MessageTypeChoice.IMAGE: _('Sent a photo.'),
                MessageTypeChoice.VIDEO: _('Sent a video.'),
                MessageTypeChoice.AUDIO: _('Sent a voice message.'),
                MessageTypeChoice.FILE: _('Sent a file.'),
                MessageTypeChoice.LOCATION: _('Shared a location.'),
                MessageTypeChoice.MAP_ACCESS: _('Shared a footprint map.'),
                MessageTypeChoice.STATEMENT: _('Shared a statement.'),
                MessageTypeChoice.STICKER: _('Sent a sticker.'),
                MessageTypeChoice.ACTIVITY: _('Shared an activity.'),
            }
            body = natural_bodies.get(message_type) or payload.get('content') or _('Sent a message.')
            if event.event_type == NotificationEventTypeChoice.DIRECT_MESSAGE:
                return str(actor_name or _('New direct message')), str(body)
            if event.event_type == NotificationEventTypeChoice.GROUP_MESSAGE:
                title = payload.get('chat_name') or _('Group chat')
                if actor_name:
                    body = _('{name}: {message}').format(name=actor_name, message=body)
                return str(title), str(body)
            return event.render_delivery_message()

    def _skip_stale_research(self):
        data = self.event.payload or {}
        if not data.get('project_id') or data.get('notification_category') != 'research':
            return False
        from Chat.research_notifications import deliverable
        if deliverable(self.event):
            return False
        self.status = NotificationDeliveryStatusChoice.SKIPPED
        self.detail = 'research_read_or_unavailable'
        self.attempted_at = timezone.now()
        self.save(update_fields=['status', 'detail', 'attempted_at'])
        return True

    def _skip_hidden_square_comment(self):
        event = self.event
        if NotificationEvent.square_comment_available(
            event.user, event.event_type, (event.payload or {}).get('comment_id'),
        ):
            return False
        self.status = NotificationDeliveryStatusChoice.SKIPPED
        self.detail = 'square_comment_unavailable'
        self.save(update_fields=['status', 'detail'])
        return True

    @staticmethod
    def _recipient_active_at_message_time(event):
        # Live incoming calls use a separate, expiring signaling flow.
        if (event.payload or {}).get('kind') == 'voice_call':
            return False
        cutoff = event.instant_push_created_at - User.HEARTBEAT_INTERVAL
        # Read the latest heartbeat even if the event was queued with an older user snapshot.
        return User.objects.filter(
            pk=event.user_id,
            last_heartbeat__gte=cutoff,
        ).exists()

    def _skip_quiet(self):
        from User.login_devices import is_quiet
        if not is_quiet(self.event.user_id):
            return False
        self.status = NotificationDeliveryStatusChoice.SKIPPED
        self.detail = 'quiet_hours'
        self.save(update_fields=['status', 'detail'])
        return True

    def _skip_online_push(self):
        if not self._recipient_active_at_message_time(self.event):
            return False
        self.status = NotificationDeliveryStatusChoice.SKIPPED
        self.detail = 'recipient_online'
        self.save(update_fields=['status', 'detail'])
        return True

    def _attempt_send_web(self):
        from Chat.voice_notifications import invitation_expired
        if invitation_expired(self.event):
            self.status = NotificationDeliveryStatusChoice.SKIPPED
            self.detail = 'call_expired'
            self.save(update_fields=['status', 'detail'])
            return self
        if self._skip_stale_research() or self._skip_hidden_square_comment() or self._skip_online_push() or self._skip_quiet():
            return self
        from utils.webpush import WebPushNotConfigured, is_expired_subscription_error, send_web_push

        subscription = self.web_subscription
        if subscription is None:
            self.status = NotificationDeliveryStatusChoice.SKIPPED
            self.detail = 'subscription_missing'
        else:
            title, body = self._web_notification_text()
            try:
                send_web_push(
                    subscription=subscription,
                    title=title,
                    body=body,
                    payload=self._web_payload(),
                )
                self.status = NotificationDeliveryStatusChoice.SENT
                self.detail = None
            except WebPushNotConfigured as err:
                self.status = NotificationDeliveryStatusChoice.SKIPPED
                self.detail = str(err)[:255]
            except Exception as err:
                self.status = NotificationDeliveryStatusChoice.FAILED
                self.detail = str(err)[:255]
                if is_expired_subscription_error(err):
                    WebPushSubscription.invalidate_endpoint(subscription.endpoint_digest)
        self.attempted_at = timezone.now()
        self.save(update_fields=['status', 'detail', 'attempted_at'])
        return self

    @classmethod
    def _channel_target(cls, user: User, channel: int):
        if channel == UserNotificationChoice.EMAIL:
            return user.email
        if channel == UserNotificationChoice.SMS:
            return user.phone
        return None

    @classmethod
    def _offline_threshold_reached(cls, user: User, threshold_minutes: int):
        threshold_seconds = max(1, int(threshold_minutes)) * 60
        offline_seconds = (timezone.now() - user.last_heartbeat).total_seconds()
        return offline_seconds >= threshold_seconds

    @classmethod
    def enqueue_instant_for_event(cls, event: NotificationEvent, preferences=None):
        preferences = preferences if preferences is not None else NotificationPreference.ensure_defaults(event.user)
        pref = next((
            item for item in preferences
            if item.channel == UserNotificationChoice.BARK
        ), None)
        if (
            pref is None
            or not pref.enabled
            or not cls._channel_available(event.user, UserNotificationChoice.BARK)
            or not NotificationTopicPreference.is_enabled_for_event(event, UserNotificationChoice.BARK)
            or cls._recipient_active_at_message_time(event)
        ):
            return []
        deliveries = []
        for endpoint in InstantNotificationEndpoint.active_for_user(event.user):
            delivery, created = cls.get_or_create_for_route(
                event,
                UserNotificationChoice.BARK,
                instant_endpoint=endpoint,
            )
            if created:
                deliveries.append(delivery)
        for delivery in deliveries:
            delivery._attempt_send(pref)
        return deliveries

    def _instant_chat_url(self, pref: NotificationPreference):
        if not pref.open_chat_on_tap:
            return None
        if (self.event.payload or {}).get('project_id'):
            return self._email_event_action_url()
        if self.event.event_type not in (
            NotificationEventTypeChoice.VOICE_CALL,
            NotificationEventTypeChoice.DIRECT_MESSAGE,
            NotificationEventTypeChoice.GROUP_MESSAGE,
        ):
            return None
        chat_id = (self.event.payload or {}).get('chat_id')
        if not chat_id:
            return None
        space_slug = getattr(self.event.space, 'slug', None)
        if not space_slug:
            return None
        return f'{FRONTEND_BASE_URL}/{space_slug}/app/chats/{chat_id}'

    def _instant_icon_url(self, pref: NotificationPreference):
        if (self.event.payload or {}).get('anonymous_actor'):
            return None
        if pref.bark_icon_mode == NotificationPreference.BARK_ICON_SPACE:
            official_user = self.event.space.official_user
            return official_user.tiny_json().get('avatar_uri') if official_user else None
        if pref.bark_icon_mode == NotificationPreference.BARK_ICON_ACTOR:
            actor = self.event.actor
            return actor.tiny_json().get('avatar_uri') if actor else None
        return None

    @classmethod
    def _is_message_email_delivery(cls, delivery):
        return (
            delivery.channel == UserNotificationChoice.EMAIL
            and delivery.event.event_type in cls.MESSAGE_EVENT_TYPES
        )

    @classmethod
    def _truncate_email_line(cls, value, limit=86):
        normalized = ' '.join(str(value or '').split())
        if len(normalized) <= limit:
            return normalized
        return normalized[:limit - 1].rstrip() + '…'

    @classmethod
    def _email_action_url(cls, deliveries):
        if not deliveries:
            return None
        first = deliveries[0].event
        space_slug = getattr(first.space, 'slug', None)
        if not space_slug:
            return None
        chat_ids = {
            (delivery.event.payload or {}).get('chat_id')
            for delivery in deliveries
            if delivery.event.event_type in cls.MESSAGE_EVENT_TYPES
        }
        chat_ids.discard(None)
        if len(chat_ids) == 1:
            return f'{FRONTEND_BASE_URL}/{space_slug}/app/chats/{next(iter(chat_ids))}'
        return f'{FRONTEND_BASE_URL}/{space_slug}/app/chats'

    def _email_event_action_url(self):
        space_slug = getattr(self.event.space, 'slug', None)
        if not space_slug:
            return None
        payload = self.event.payload or {}
        if payload.get('project_id'):
            from Chat.research_notifications import destination
            return f'{FRONTEND_BASE_URL}/{space_slug}/app/research?{destination(payload, self.event_id)}'
        if self.event.event_type in self.MESSAGE_EVENT_TYPES and payload.get('chat_id'):
            return f'{FRONTEND_BASE_URL}/{space_slug}/app/chats/{payload["chat_id"]}'
        if payload.get('statement_id'):
            return f'{FRONTEND_BASE_URL}/{space_slug}/app/square/statements/{payload["statement_id"]}'
        return f'{FRONTEND_BASE_URL}/{space_slug}/app/menu'

    @classmethod
    def _render_email_batch_title(cls, deliveries, hide_message_content=False):
        if hide_message_content:
            return str(_('New messages'))
        groups, _omitted = cls._message_digest_groups(deliveries)
        names = [group['name'] for group in groups]
        if not names:
            return str(_('New messages'))
        if len(names) == 1:
            return str(_('New messages from {name}').format(name=names[0]))
        if len(names) == 2:
            return str(_('New messages from {first} and {second}').format(first=names[0], second=names[1]))
        return str(_('New messages from {name} and {count} chats').format(name=names[0], count=len(names) - 1))

    @classmethod
    def _message_digest_groups(cls, deliveries):
        from Chat.models import Chat, ChatTypeChoice, ChatUserPreference

        if not deliveries:
            return [], 0
        user = deliveries[0].event.user
        grouped = {}
        for delivery in deliveries:
            payload = delivery.event.payload or {}
            chat_id = int(payload.get('chat_id') or 0)
            if chat_id <= 0:
                continue
            message_id = int(payload.get('message_id') or 0)
            group = grouped.setdefault(chat_id, dict(
                chat_id=chat_id,
                deliveries=[],
                first_message_id=message_id or delivery.event_id,
            ))
            group['deliveries'].append(delivery)
            group['first_message_id'] = min(group['first_message_id'], message_id or delivery.event_id)

        chat_ids = list(grouped)
        chats = Chat.objects.in_bulk(chat_ids)
        pinned_chat_ids = set(ChatUserPreference.objects.filter(
            user=user,
            chat_id__in=chat_ids,
            pinned=True,
        ).values_list('chat_id', flat=True))
        valid_groups = []
        for chat_id, group in grouped.items():
            chat = chats.get(chat_id)
            if chat is None:
                continue
            group['chat'] = chat
            group['pinned'] = chat_id in pinned_chat_ids
            group['deliveries'].sort(key=lambda item: (
                int((item.event.payload or {}).get('message_id') or 0),
                item.event_id,
            ))
            if chat.chat_type == ChatTypeChoice.GROUP:
                group['name'] = chat.title or str(_('Group chat'))
            else:
                actor = next((item.event.actor for item in group['deliveries'] if item.event.actor_id), None)
                group['name'] = actor.name if actor else str(_('Direct chat'))
            valid_groups.append(group)

        valid_groups.sort(key=lambda group: (
            0 if group['pinned'] else 1,
            0 if group['chat'].chat_type == ChatTypeChoice.DIRECT else 1,
            group['first_message_id'],
        ))
        selected_groups = valid_groups[:cls.DIGEST_CHAT_LIMIT]
        selected_count = 0
        for group in selected_groups:
            group['total_count'] = len(group['deliveries'])
            group['selected'] = group['deliveries'][:cls.DIGEST_MESSAGE_LIMIT_PER_CHAT]
            selected_count += len(group['selected'])
        omitted = max(0, len(deliveries) - selected_count)
        return selected_groups, omitted

    @classmethod
    def _render_email_batch_body(cls, deliveries, pref: NotificationPreference):
        grouped, omitted = cls._message_digest_groups(deliveries)
        hide_message_content = bool(pref.hide_message_content)
        total = len(deliveries)
        if hide_message_content:
            chat_count = len({
                int((delivery.event.payload or {}).get('chat_id') or 0)
                for delivery in deliveries
                if int((delivery.event.payload or {}).get('chat_id') or 0) > 0
            })
            return str(_('You received {message_count} messages from {chat_count} conversations.')).format(
                message_count=total,
                chat_count=chat_count,
            )
        blocks = []
        for group in grouped:
            rows = []
            for delivery in group['selected']:
                _title, body = delivery.event.render_delivery_message(hide_message_content=False)
                anonymous = (delivery.event.payload or {}).get('anonymous_actor')
                actor = None if anonymous else delivery.event.actor
                sender = _('Anonymous user') if anonymous else actor.name if actor else _('System notification')
                rows.append(email_message_row(str(sender),
                                              cls._truncate_email_line(body, limit=240), email_avatar_url(actor)))
            blocks.append(conversation_block(group['name'], _('{count} messages').format(count=group['total_count']), rows))
        if omitted > 0:
            blocks.append(f'<p>{email_text(_("And {count} more messages.").format(count=omitted))}</p>')
        return email_body(_('{count} unread messages').format(count=total), ''.join(blocks),
                          _('Return to FRIENDEN when you are ready to reply.'))

    @classmethod
    def _render_message_digest_body(cls, deliveries, pref: NotificationPreference):
        grouped, omitted = cls._message_digest_groups(deliveries)
        if pref.hide_message_content:
            chat_count = len({
                int((delivery.event.payload or {}).get('chat_id') or 0)
                for delivery in deliveries
                if int((delivery.event.payload or {}).get('chat_id') or 0) > 0
            })
            return str(_('You received {message_count} messages from {chat_count} conversations.')).format(
                message_count=len(deliveries),
                chat_count=chat_count,
            )
        lines = []
        for group in grouped:
            lines.append(f'{group["name"]} · {group["total_count"]}')
            if not pref.hide_message_content:
                for delivery in group['selected']:
                    _title, body = delivery.event.render_delivery_message(
                        hide_message_content=False,
                    )
                    anonymous = (delivery.event.payload or {}).get('anonymous_actor')
                    actor = None if anonymous else delivery.event.actor
                    sender = _('Anonymous user') if anonymous else actor.name if actor else ''
                    prefix = f'{sender}: ' if sender and group['chat'].group else ''
                    lines.append(cls._truncate_email_line(f'{prefix}{body}', limit=72))
        if omitted > 0:
            lines.append(str(_('And {count} more messages.')).format(count=omitted))
        return '\n'.join(lines)

    @classmethod
    def _attempt_send_message_digest(cls, deliveries, pref: NotificationPreference):
        deliveries = cls._claim_pending(deliveries)
        if not deliveries:
            return []
        user = deliveries[0].event.user
        from User.login_devices import is_quiet
        if is_quiet(user.pk):
            for delivery in deliveries:
                delivery.status = NotificationDeliveryStatusChoice.SKIPPED
                delivery.detail = 'quiet_hours'
            cls.objects.bulk_update(deliveries, ['status','detail'])
            return deliveries
        target = cls._channel_target(user, pref.channel)
        attempted_at = timezone.now()
        try:
            with translation.override(user.language):
                title = cls._render_email_batch_title(deliveries, hide_message_content=pref.hide_message_content)
                if pref.channel == UserNotificationChoice.EMAIL:
                    body = cls._render_email_batch_body(deliveries, pref)
                    result = send_reviewable_mail(
                        target,
                        format='text' if pref.hide_message_content else 'html',
                        title=title,
                        body=body,
                        locale=notificator_locale(user.language),
                        recipient_name=user.name,
                        action_url=cls._email_action_url(deliveries),
                        footer_note=str(_('You can adjust email reminders in Notification settings.')),
                    )
                    detail = notificator_result_detail(result)
                elif pref.channel == UserNotificationChoice.SMS:
                    notificator.sms(target, title=title, body=cls._render_message_digest_body(deliveries, pref))
                    detail = None
                elif pref.channel == UserNotificationChoice.BARK:
                    first = deliveries[0]
                    notificator.bark(
                        target,
                        title=title,
                        body=cls._render_message_digest_body(deliveries, pref),
                        icon=first._bark_icon_url(pref),
                        url=cls._email_action_url(deliveries) if pref.open_chat_on_tap else None,
                    )
                    detail = None
                else:
                    raise ValueError('unsupported_channel')
            status = NotificationDeliveryStatusChoice.SENT
        except Exception as err:
            status = NotificationDeliveryStatusChoice.FAILED
            detail = str(err)
        detail = str(detail)[:255] if detail else None
        ids = [delivery.id for delivery in deliveries]
        cls.objects.filter(id__in=ids).update(status=status, detail=detail, attempted_at=attempted_at)
        for delivery in deliveries:
            delivery.status = status
            delivery.detail = detail
            delivery.attempted_at = attempted_at
        return deliveries

    @classmethod
    def _attempt_send_email_batch(cls, user: User, pref: NotificationPreference, limit=50):
        target = cls._channel_target(user, UserNotificationChoice.EMAIL)
        if not target:
            return []

        deliveries = list(
            cls.objects.filter(
                status=NotificationDeliveryStatusChoice.PENDING,
                channel=UserNotificationChoice.EMAIL,
                event__user=user,
                event__event_type__in=cls.MESSAGE_EVENT_TYPES,
            )
            .select_related('event', 'event__user', 'event__actor', 'event__space')
            .order_by('event__created_at', 'id')[:limit]
        )
        if not deliveries:
            return []

        return cls._attempt_send_message_digest(deliveries, pref)

    def _attempt_send(self, pref: NotificationPreference):
        if not self._claim_pending([self]):
            self.refresh_from_db(fields=['status', 'detail', 'attempted_at'])
            return self
        from Chat.voice_notifications import invitation_expired
        if invitation_expired(self.event):
            self.status = NotificationDeliveryStatusChoice.SKIPPED
            self.detail = 'call_expired'
            self.save(update_fields=['status', 'detail'])
            return self
        if self._skip_stale_research() or self._skip_hidden_square_comment() or self._skip_quiet():
            return self
        if self.channel == UserNotificationChoice.BARK and self._skip_online_push():
            return self
        target = self.instant_endpoint.target if self.instant_endpoint_id else self._channel_target(self.event.user, self.channel)
        if not target:
            self.status = NotificationDeliveryStatusChoice.SKIPPED
            self.detail = 'channel_unavailable'
            self.attempted_at = timezone.now()
            self.save(update_fields=['status', 'detail', 'attempted_at'])
            return self

        hide_message_content = bool(pref.hide_message_content)
        title, body = self.event.render_delivery_message(
            hide_message_content=hide_message_content,
        )
        with translation.override(self.event.user.language):
            email_footer_note = str(_('You can adjust email reminders in Notification settings.'))
        try:
            if self.channel == UserNotificationChoice.EMAIL:
                actor = None if hide_message_content or (self.event.payload or {}).get('anonymous_actor') else self.event.actor
                safe_body = email_body(title, '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tbody>' +
                                       email_message_row(actor.name if actor else '', body, email_avatar_url(actor)) + '</tbody></table>')
                result = send_reviewable_mail(
                    target,
                    format='html',
                    title=title,
                    body=safe_body,
                    locale=notificator_locale(self.event.user.language),
                    recipient_name=self.event.user.name,
                    action_url=self._email_event_action_url(),
                    footer_note=email_footer_note,
                )
            elif self.channel == UserNotificationChoice.SMS:
                notificator.sms(
                    target,
                    title=title,
                    body=body,
                )
            elif self.channel == UserNotificationChoice.BARK:
                endpoint = self.instant_endpoint
                if endpoint is None or not endpoint.enabled or endpoint.verified_at is None:
                    raise ValueError('instant endpoint unavailable')
                action_url = self._instant_chat_url(pref)
                icon_url = self._instant_icon_url(pref)
                if endpoint.provider == InstantNotificationProviderChoice.BARK:
                    notificator.bark(target, title=title, body=body, icon=icon_url, url=action_url)
                elif endpoint.provider == InstantNotificationProviderChoice.NTFY:
                    notificator.ntfy(
                        target,
                        title=title,
                        body=body,
                        token=endpoint.secret,
                        click=action_url,
                        icon=icon_url,
                    )
                elif endpoint.provider == InstantNotificationProviderChoice.GOTIFY:
                    notificator.gotify(
                        target,
                        endpoint.secret,
                        title=title,
                        body=body,
                        click=action_url,
                    )
                elif endpoint.provider == InstantNotificationProviderChoice.PUSHDEER:
                    notificator.pushdeer(
                        target,
                        title=title,
                        body=body,
                        server=endpoint.secret,
                    )
                else:
                    raise ValueError('unsupported instant provider')
            else:
                self.status = NotificationDeliveryStatusChoice.FAILED
                self.detail = 'unsupported_channel'
                self.attempted_at = timezone.now()
                self.save(update_fields=['status', 'detail', 'attempted_at'])
                return self
            ok = True
            detail = notificator_result_detail(result) if self.channel == UserNotificationChoice.EMAIL else None
        except NotificatorAPIError as err:
            ok, detail = False, str(err)
        except Exception as err:
            ok, detail = False, str(err)

        self.status = NotificationDeliveryStatusChoice.SENT if ok else NotificationDeliveryStatusChoice.FAILED
        self.detail = str(detail)[:255] if detail else None
        self.attempted_at = timezone.now()
        self.save(update_fields=['status', 'detail', 'attempted_at'])
        return self

    @classmethod
    def enqueue_for_event(cls, event: NotificationEvent):
        if (event.payload or {}).get('kind') == 'voice_call':
            return cls.enqueue_voice_call(event)
        deliveries = []
        # Push routes send per event while offline, never via digest.
        prefs = NotificationPreference.ensure_defaults(event.user)
        deliveries.extend(cls.enqueue_web_for_event(event))
        deliveries.extend(cls.enqueue_instant_for_event(event, preferences=prefs))
        for pref in prefs:
            if pref.channel == UserNotificationChoice.BARK:
                continue
            if not NotificationTopicPreference.is_enabled_for_event(event, pref.channel):
                continue
            if not pref.enabled:
                continue
            if not cls._channel_available(event.user, pref.channel):
                continue

            detail = None
            if not cls._offline_threshold_reached(event.user, pref.offline_threshold_minutes):
                detail = 'waiting_offline_threshold'

            delivery, created = cls.get_or_create_for_route(
                event,
                pref.channel,
                defaults=dict(
                    status=NotificationDeliveryStatusChoice.PENDING,
                    detail=detail,
                ),
            )
            if not created:
                deliveries.append(delivery)
                continue
            if detail is None and pref.channel != UserNotificationChoice.EMAIL:
                if cls._is_message_email_delivery(delivery):
                    cls._attempt_send_email_batch(event.user, pref)
                else:
                    delivery._attempt_send(pref)
            deliveries.append(delivery)
        return deliveries

    @classmethod
    def enqueue_voice_call(cls, event):
        from Chat.voice_models import VoiceCall
        if not VoiceCall.objects.filter(pk=(event.payload or {}).get('call_id'), state='ringing', expires_at__gt=timezone.now()).exists():
            return []
        prefs = NotificationPreference.ensure_defaults(event.user)
        deliveries = cls.enqueue_web_for_event(event)
        deliveries.extend(cls.enqueue_instant_for_event(event, preferences=prefs))
        for pref in prefs:
            if pref.channel == UserNotificationChoice.BARK or not pref.enabled or not cls._channel_available(event.user, pref.channel):
                continue
            if not NotificationTopicPreference.is_enabled_for_event(event, pref.channel) or cls._email_cooldown_active(event.user, pref):
                continue
            delivery, created = cls.get_or_create_for_route(event, pref.channel)
            if created:
                delivery._attempt_send(pref)
            deliveries.append(delivery)
        return deliveries

    @classmethod
    def process_pending(cls, user: User = None, limit: int = 200):
        cls._recover_abandoned_dispatches()
        query = cls.objects.filter(status=NotificationDeliveryStatusChoice.PENDING).select_related('event', 'event__user')
        if user is not None:
            query = query.filter(event__user=user)
        oldest_email_for_user = cls.objects.filter(
            status=NotificationDeliveryStatusChoice.PENDING,
            channel=UserNotificationChoice.EMAIL,
            event__user_id=OuterRef('event__user_id'),
        )
        if user is not None:
            oldest_email_for_user = oldest_email_for_user.filter(event__user=user)
        oldest_email_for_user = oldest_email_for_user.order_by('created_at', 'id').values('id')[:1]
        deliveries = list(
            query.filter(
                ~Q(channel=UserNotificationChoice.EMAIL)
                | Q(id=Subquery(oldest_email_for_user)),
            ).order_by('created_at', 'id')[:limit]
        )
        processed_delivery_ids = set()
        processed_email_user_ids = set()
        for delivery in deliveries:
            if delivery.id in processed_delivery_ids:
                continue
            pref = NotificationPreference.objects.filter(
                user=delivery.event.user,
                channel=delivery.channel,
            ).first()
            if pref is None:
                delivery.status = NotificationDeliveryStatusChoice.SKIPPED
                delivery.detail = 'preference_missing'
                delivery.attempted_at = timezone.now()
                delivery.save(update_fields=['status', 'detail', 'attempted_at'])
                continue
            if not NotificationTopicPreference.is_enabled_for_event(delivery.event, delivery.channel):
                delivery.status = NotificationDeliveryStatusChoice.SKIPPED
                delivery.detail = 'topic_disabled'
                delivery.attempted_at = timezone.now()
                delivery.save(update_fields=['status', 'detail', 'attempted_at'])
                continue
            if not pref.enabled:
                delivery.status = NotificationDeliveryStatusChoice.SKIPPED
                delivery.detail = 'channel_disabled'
                delivery.attempted_at = timezone.now()
                delivery.save(update_fields=['status', 'detail', 'attempted_at'])
                continue
            if not cls._channel_available(delivery.event.user, delivery.channel):
                delivery.status = NotificationDeliveryStatusChoice.SKIPPED
                delivery.detail = 'channel_unavailable'
                delivery.attempted_at = timezone.now()
                delivery.save(update_fields=['status', 'detail', 'attempted_at'])
                continue
            if delivery.channel == UserNotificationChoice.BARK:
                delivery.status = NotificationDeliveryStatusChoice.SKIPPED
                delivery.detail = 'instant_not_deferred'
                delivery.attempted_at = timezone.now()
                delivery.save(update_fields=['status', 'detail', 'attempted_at'])
                continue
            if not cls._offline_threshold_reached(delivery.event.user, pref.offline_threshold_minutes):
                delivery.detail = 'waiting_offline_threshold'
                delivery.save(update_fields=['detail'])
                continue
            if delivery.channel == UserNotificationChoice.EMAIL:
                if delivery.event.user_id in processed_email_user_ids or cls._email_cooldown_active(delivery.event.user, pref):
                    continue
                processed_email_user_ids.add(delivery.event.user_id)
            if cls._is_message_email_delivery(delivery):
                batch = cls._attempt_send_email_batch(delivery.event.user, pref)
                processed_delivery_ids.update(item.id for item in batch)
                continue
            delivery.detail = None
            delivery.save(update_fields=['detail'])
            delivery._attempt_send(pref)
        return deliveries


class OAuthApplication(models.Model):
    space_admin_proof_enabled = models.BooleanField(default=False)
    client_id = models.CharField(max_length=80, unique=True)
    owner = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name='oauth_applications')
    enabled = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    approved_revision = models.ForeignKey('OAuthApplicationRevision', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)


class OAuthApplicationRevision(models.Model):
    application = models.ForeignKey(OAuthApplication, on_delete=models.CASCADE, related_name='revisions')
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=1000, blank=True, default='')
    icon_url = models.URLField(max_length=512, blank=True, default='')
    redirect_uris = models.JSONField(default=list)
    scopes = models.JSONField(default=list)
    loopback_uris = models.JSONField(default=list)
    status = models.CharField(max_length=16, default='draft', choices=[(s, s) for s in ('draft', 'pending', 'approved', 'rejected')])
    review_note = models.CharField(max_length=1000, blank=True, default='')
    reviewed_by = models.EmailField(blank=True, default='')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class OAuthApplicationAudit(models.Model):
    application = models.ForeignKey(OAuthApplication, on_delete=models.PROTECT, related_name='audit')
    revision = models.ForeignKey(OAuthApplicationRevision, null=True, on_delete=models.PROTECT)
    actor = models.CharField(max_length=254)
    action = models.CharField(max_length=32)
    version = models.PositiveIntegerField()
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class OAuthGrant(models.Model):
    target_space = models.ForeignKey('Space.Space', null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    authorization_request = models.OneToOneField('OAuthAuthorizationRequest', null=True, blank=True, on_delete=models.PROTECT, related_name='grant')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='oauth_grants')
    client_id = models.CharField(max_length=80)
    redirect_uri = models.URLField(max_length=512)
    scopes = models.JSONField(default=list)
    code_challenge = models.CharField(max_length=128)
    code_hash = models.CharField(max_length=64, unique=True)
    code_expires_at = models.DateTimeField(db_index=True)
    code_used_at = models.DateTimeField(null=True, blank=True)
    access_token_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    access_expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class OAuthFriendBinding(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    client_id = models.CharField(max_length=80)
    grant = models.OneToOneField(OAuthGrant, on_delete=models.CASCADE, related_name='+')
    disconnect_key = models.UUIDField(default=uuid4, unique=True, editable=False)
    disconnected_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['client_id', 'user'], name='uq_oauth_friend_binding_client_user')]


class OAuthAuthorizationRequest(models.Model):
    token_hash = models.CharField(max_length=64, unique=True)
    parameters = models.JSONField()
    space = models.ForeignKey('Space.Space', null=True, blank=True, on_delete=models.CASCADE, related_name='+')
    purpose = models.CharField(max_length=24, default='join')
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)


class ListeningPresence(models.Model):
    """One expiring current track per account, independent of worker process."""
    user = models.OneToOneField(User, primary_key=True, on_delete=models.CASCADE)
    playback_id = models.UUIDField()
    track = models.JSONField()
    expires_at = models.DateTimeField(db_index=True)


class ChronelleAccount(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='chronelle_account')
    # Tokens and PKCE material are encrypted; never included in user serializers.
    sealed = models.TextField(blank=True)


class ChronelleCredential(models.Model):
    # One rotating credential pair per application/Chronelle subject, not per space.
    id = models.CharField(max_length=64, primary_key=True)
    sealed = models.TextField(blank=True)


class PockloCredential(models.Model):
    phone_digest = models.CharField(max_length=64, primary_key=True)
    sealed = models.TextField()


class PockloConnection(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    credential = models.ForeignKey(PockloCredential, on_delete=models.SET_NULL, null=True)
    phone_digest = models.CharField(max_length=64, blank=True)
    pending = models.TextField(blank=True)


class StillfolioCredential(models.Model):
    phone_digest = models.CharField(max_length=64, primary_key=True)
    sealed = models.TextField()


class StillfolioConnection(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    credential = models.ForeignKey(StillfolioCredential, on_delete=models.SET_NULL, null=True)
    phone_digest = models.CharField(max_length=64, blank=True)
    pending = models.TextField(blank=True)


class DropConnection(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    sealed = models.TextField(blank=True)
    pending = models.TextField(blank=True)


class AnonymousPersona(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    scope = models.CharField(max_length=8)
    target_id = models.PositiveBigIntegerField()
    slot = models.PositiveSmallIntegerField()
    token = models.CharField(max_length=40, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'scope', 'target_id'], name='unique_anonymous_persona_owner'),
        ]
        indexes = [models.Index(fields=['scope', 'target_id', 'expires_at'], name='anonymous_persona_active')]
