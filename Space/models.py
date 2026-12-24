import datetime
import threading
import uuid

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string

import smartdjango.models as models
from smartdjango import Choice

from Space.validators import SpaceValidator, SpaceErrors


class AnnualLetterPage(models.Model):
    """One deliberately shared page. Never persist a full report here."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    author = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='+')
    recipient = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='+')
    snapshot = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


def default_level_names():
    return [
        '初见', '起言', '同频', '渐熟', '热聊', '成群',
        '入浪', '逐潮', '回响', '共鸣', '风生', '云起',
        '浪涌', '潮生', '星聚', '盛放', '无界', '尽兴',
    ]


class SpaceNormalizers:
    @staticmethod
    def name(value):
        return (value or '').strip()

    @staticmethod
    def slug(value):
        return (value or '').strip().lower()

    @staticmethod
    def email(value):
        return (value or '').strip().lower()


class SpaceFeatureKeyChoice(Choice):
    QQ_IDENTITY_BINDING = 'qq_identity_binding'
    OAUTH_DEVELOPER = 'oauth_developer'
    QIXI_THEME = 'qixi_theme'
    ANNUAL_RECAP = 'annual_recap'
    CHRISTMAS_THEME = 'christmas_theme'


class Space(models.Model):
    normalizers = SpaceNormalizers
    validators = SpaceValidator
    vldt = SpaceValidator

    OFFICIAL_NAME = 'Official'

    name = models.CharField(max_length=vldt.NAME_MAX_LENGTH)
    slug = models.CharField(
        max_length=vldt.SLUG_MAX_LENGTH,
        unique=True,
        db_index=True,
        validators=[vldt.slug],
    )
    email = models.EmailField(db_index=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    admin_phone = models.CharField(max_length=32, blank=True, default='')
    admin_phone_verified_at = models.DateTimeField(null=True, blank=True)
    identity_document_key = models.CharField(max_length=255, blank=True, default='')
    identity_submitted_at = models.DateTimeField(null=True, blank=True)
    identity_verified_at = models.DateTimeField(null=True, blank=True)
    capacity_notice_tier = models.PositiveSmallIntegerField(default=0)
    official_user = models.OneToOneField(
        'User.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='official_space',
    )
    group_square_enabled = models.BooleanField(default=False)
    chat_enabled = models.BooleanField(default=True)
    space_group_enabled = models.BooleanField(default=False)
    square_free_post_enabled = models.BooleanField(default=True)
    submission_enabled = models.BooleanField(default=False)
    research_enabled = models.BooleanField(default=False)
    qixi_theme_enabled = models.BooleanField(default=False)
    annual_recap_enabled = models.BooleanField(default=False)
    christmas_theme_enabled = models.BooleanField(default=False)
    square_explore_enabled = models.BooleanField(default=True)
    qq_binding_enabled = models.BooleanField(default=False)
    oauth_developer_enabled = models.BooleanField(default=False)
    unverified_group_policy = models.PositiveSmallIntegerField(default=2)
    member_limit = models.PositiveIntegerField(null=True, blank=True, default=None)
    join_mode = models.CharField(max_length=8, default='open', db_default='open', choices=[
        ('open', 'Open'), ('invite', 'Invitation code'), ('approval', 'Application review'),
    ])
    join_invite_code = models.CharField(max_length=19, blank=True, default='', db_default='')
    level_names = models.JSONField(default=default_level_names)
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def get_by_slug(cls, slug):
        slug = (slug or '').strip().lower()
        try:
            return cls.objects.get(slug=slug)
        except cls.DoesNotExist:
            raise SpaceErrors.NOT_EXISTS(attr='slug', value=slug)

    @classmethod
    def index(cls, space_id):
        try:
            return cls.objects.get(id=space_id)
        except cls.DoesNotExist:
            raise SpaceErrors.NOT_EXISTS(attr='space_id', value=space_id)

    @classmethod
    def create(cls, name, slug, email, code, language):
        slug = (slug or '').strip().lower()
        email = (email or '').strip().lower()
        name = cls.vldt.name(name)
        cls.vldt.slug(slug)
        if cls.vldt.reserved_slug(slug):
            raise SpaceErrors.SLUG_RESERVED
        if cls.objects.filter(slug=slug).exists():
            raise SpaceErrors.SLUG_TAKEN
        cls.require_email_creation_available(email)

        SpaceEmailVerificationCode.verify(
            email=email,
            code=code,
            purpose=SpaceEmailCodePurposeChoice.REGISTER,
            space=None,
        )
        space = cls.objects.create(
            name=name,
            slug=slug,
            email=email,
            email_verified_at=timezone.now(),
        )
        space.ensure_official_user(language=language)
        return space

    @classmethod
    def require_email_creation_available(cls, email):
        normalized = (email or '').strip().lower()
        if cls.objects.filter(email=normalized, admin_phone_verified_at__isnull=True).exists():
            raise SpaceErrors.EMAIL_TRIAL_SPACE_EXISTS
        return normalized

    @classmethod
    def login_by_email_code(cls, slug, email, code):
        space = cls.get_by_slug(slug)
        email = (email or space.email or '').strip().lower()
        if space.email != email:
            raise SpaceErrors.EMAIL_MISMATCH
        SpaceEmailVerificationCode.verify(
            email=email,
            code=code,
            purpose=SpaceEmailCodePurposeChoice.LOGIN,
            space=space,
        )
        return space

    def _dictify_created_at(self):
        return self.created_at.timestamp()

    def _dictify_email_verified_at(self):
        if self.email_verified_at is None:
            return None
        return self.email_verified_at.timestamp()

    def _dictify_admin_phone_verified_at(self):
        return self.admin_phone_verified_at.timestamp() if self.admin_phone_verified_at else None

    def _dictify_identity_submitted_at(self):
        return self.identity_submitted_at.timestamp() if self.identity_submitted_at else None

    def _dictify_identity_verified_at(self):
        return self.identity_verified_at.timestamp() if self.identity_verified_at else None

    def _dictify_official_user(self):
        if self.official_user_id is None:
            return None
        return self.official_user.tiny_json()

    def _dictify_group_square_enabled(self):
        return self.verification_tier != 'email' and self.group_square_enabled

    @classmethod
    def _build_official_name(cls, space):
        from User.models import User

        base = cls.OFFICIAL_NAME
        if not User.objects.filter(space=space, lower_name=base.lower()).exists():
            return base

        suffix = 2
        while True:
            suffix_str = str(suffix)
            room = max(1, User.vldt.NAME_MAX_LENGTH - len(suffix_str))
            candidate = f'{base[:room]}{suffix_str}'
            if not User.objects.filter(space=space, lower_name=candidate.lower()).exists():
                return candidate
            suffix += 1

    def ensure_official_user(self, language='zh-CN'):
        from User.models import User, UserRoleChoice

        if self.official_user:
            return self.official_user

        official_user = User.create(
            space=self,
            name=self._build_official_name(self),
            password='Aa1!' + get_random_string(28),
            role=UserRoleChoice.OFFICIAL,
            language=language,
            email=self.email,
            verified=True,
        )

        self.official_user = official_user
        self.save(update_fields=['official_user'])
        return official_user

    def active_member_count(self):
        from User.models import User, UserAccountKindChoice, UserRoleChoice

        return User.objects.filter(
            space=self,
            is_deleted=False,
            role=UserRoleChoice.MEMBER,
            account_kind=UserAccountKindChoice.MEMBER,
        ).count()

    @property
    def verification_tier(self):
        if self.identity_verified_at is not None:
            return 'identity'
        if self.admin_phone_verified_at is not None:
            return 'phone'
        return 'email'

    @property
    def tier_member_limit(self):
        return {'email': 5, 'phone': 100, 'identity': 500}[self.verification_tier]

    @property
    def effective_member_limit(self):
        return min(self.member_limit or self.tier_member_limit, self.tier_member_limit)

    def ensure_member_limit_available(self):
        if self.active_member_count() >= self.effective_member_limit:
            raise SpaceErrors.MEMBER_LIMIT_REACHED
        return self


    def notify_capacity_if_needed(self):
        count = self.active_member_count()
        limit = self.tier_member_limit
        tier_number = {'email': 1, 'phone': 2, 'identity': 3}[self.verification_tier]
        if count < int(limit * .8) or self.capacity_notice_tier >= tier_number:
            return
        claimed = type(self).objects.filter(
            id=self.id,
            capacity_notice_tier__lt=tier_number,
        ).update(capacity_notice_tier=tier_number)
        if not claimed:
            return
        self.capacity_notice_tier = tier_number
        threading.Thread(target=self._send_capacity_email, args=(count, limit), daemon=True).start()

    def _send_capacity_email(self, count, limit):
        from utils.notificator_integration import send_space_capacity_mail
        try:
            send_space_capacity_mail(self, count, limit)
        except Exception:
            # Capacity notifications must never interrupt member creation.
            pass

    @transaction.atomic
    def set_admin_settings(
            self, name, group_square_enabled, chat_enabled, square_explore_enabled,
            unverified_group_policy, member_limit, level_names=None, submission_enabled=None,
            square_free_post_enabled=None, qq_binding_enabled=None, space_group_enabled=None, oauth_developer_enabled=None, research_enabled=None, qixi_theme_enabled=None, annual_recap_enabled=None, christmas_theme_enabled=None):
        # Serialize theme changes with platform grants/revocations.
        locked = Space.objects.select_for_update().get(pk=self.pk)
        self.qixi_theme_enabled = locked.qixi_theme_enabled
        self.annual_recap_enabled = locked.annual_recap_enabled
        self.christmas_theme_enabled = locked.christmas_theme_enabled
        getattr(self, '_prefetched_objects_cache', {}).pop('feature_grants', None)
        if qixi_theme_enabled is not None:
            if qixi_theme_enabled and not self.qixi_theme_granted:
                raise SpaceErrors.THEME_NOT_GRANTED
            self.qixi_theme_enabled = bool(qixi_theme_enabled)
            if self.qixi_theme_enabled:
                self.christmas_theme_enabled = False
        if christmas_theme_enabled is not None:
            if christmas_theme_enabled and not self.christmas_theme_granted:
                raise SpaceErrors.THEME_NOT_GRANTED
            self.christmas_theme_enabled = bool(christmas_theme_enabled)
            if self.christmas_theme_enabled:
                self.qixi_theme_enabled = False
        if annual_recap_enabled is not None:
            if annual_recap_enabled and not self.annual_recap_granted:
                raise SpaceErrors.ANNUAL_RECAP_NOT_GRANTED
            self.annual_recap_enabled = bool(annual_recap_enabled)
        was_space_group_enabled = self.space_group_enabled
        normalized_name = self.vldt.name(name)
        normalized_member_limit = self.vldt.member_limit(member_limit)
        normalized_level_names = self.vldt.level_names(level_names or self.level_names)
        current_member_count = self.active_member_count()
        if normalized_member_limit is not None and normalized_member_limit < current_member_count:
            raise SpaceErrors.MEMBER_LIMIT_TOO_LOW
        if normalized_member_limit is not None and normalized_member_limit > self.tier_member_limit:
            raise SpaceErrors.MEMBER_LIMIT_TIER_EXCEEDED
        normalized_chat_enabled = bool(chat_enabled)
        normalized_square_enabled = bool(group_square_enabled)
        if self.verification_tier == 'email' and normalized_square_enabled:
            raise SpaceErrors.TIER_FEATURE_RESTRICTED
        if not normalized_chat_enabled and not normalized_square_enabled:
            raise SpaceErrors.MODULES_REQUIRED
        normalized_submission_enabled = (
            self.submission_enabled if submission_enabled is None else bool(submission_enabled)
        ) and normalized_square_enabled
        normalized_free_post_enabled = (
            self.square_free_post_enabled
            if square_free_post_enabled is None
            else bool(square_free_post_enabled)
        )
        if normalized_square_enabled and not (normalized_free_post_enabled or normalized_submission_enabled):
            raise SpaceErrors.SQUARE_MODES_REQUIRED

        self.name = normalized_name
        if research_enabled is not None:
            self.research_enabled = bool(research_enabled)
        if oauth_developer_enabled is not None:
            if oauth_developer_enabled and not self.oauth_developer_eligible:
                raise SpaceErrors.OAUTH_DEVELOPER_UNAVAILABLE
            self.oauth_developer_enabled = bool(oauth_developer_enabled)
        self.group_square_enabled = normalized_square_enabled
        self.chat_enabled = normalized_chat_enabled
        self.space_group_enabled = (
            self.space_group_enabled if space_group_enabled is None else bool(space_group_enabled)
        ) and normalized_chat_enabled
        self.square_free_post_enabled = normalized_free_post_enabled
        self.submission_enabled = normalized_submission_enabled
        if qq_binding_enabled is not None:
            requested_qq_binding = bool(qq_binding_enabled)
            if requested_qq_binding and not self.is_feature_granted(SpaceFeatureKeyChoice.QQ_IDENTITY_BINDING):
                raise SpaceErrors.QQ_BINDING_NOT_GRANTED
            self.qq_binding_enabled = requested_qq_binding
        self.square_explore_enabled = bool(square_explore_enabled) and normalized_square_enabled
        self.unverified_group_policy = (locked.unverified_group_policy if unverified_group_policy is None
                                        else self.vldt.unverified_group_policy(unverified_group_policy))
        self.member_limit = normalized_member_limit
        self.level_names = normalized_level_names
        self.save(update_fields=[
            'name', 'group_square_enabled', 'chat_enabled', 'square_free_post_enabled',
            'submission_enabled', 'research_enabled', 'qixi_theme_enabled', 'christmas_theme_enabled', 'annual_recap_enabled', 'square_explore_enabled', 'space_group_enabled',
            'unverified_group_policy', 'member_limit', 'level_names', 'qq_binding_enabled', 'oauth_developer_enabled',
        ])
        from Chat.models import Chat
        if self.space_group_enabled:
            Chat.sync_space_group(self)
        elif was_space_group_enabled:
            Chat.dissolve_space_group(self)
        return self

    @property
    def oauth_developer_eligible(self):
        # Compatibility name for older clients; eligibility now means a grant.
        return self.oauth_developer_granted

    @property
    def oauth_developer_granted(self):
        return self.is_feature_granted(SpaceFeatureKeyChoice.OAUTH_DEVELOPER)

    @property
    def oauth_developer_available(self):
        return self.oauth_developer_granted and self.oauth_developer_enabled

    def require_oauth_developer(self):
        if not self.oauth_developer_available:
            raise SpaceErrors.OAUTH_DEVELOPER_UNAVAILABLE

    def is_feature_granted(self, feature_key):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('feature_grants')
        if prefetched is not None:
            return any(item.feature_key == feature_key and item.revoked_at is None for item in prefetched)
        return self.feature_grants.filter(feature_key=feature_key, revoked_at__isnull=True).exists()

    @property
    def qixi_theme_granted(self):
        return self.is_feature_granted(SpaceFeatureKeyChoice.QIXI_THEME)

    @property
    def annual_recap_granted(self):
        return self.is_feature_granted(SpaceFeatureKeyChoice.ANNUAL_RECAP)

    @property
    def annual_recap_available(self):
        return self.annual_recap_enabled and self.annual_recap_granted

    @property
    def christmas_theme_granted(self):
        return self.is_feature_granted(SpaceFeatureKeyChoice.CHRISTMAS_THEME)

    @property
    def site_theme(self):
        if self.christmas_theme_enabled and self.christmas_theme_granted:
            return 'christmas-2026'
        return 'qixi-2026' if self.qixi_theme_enabled and self.qixi_theme_granted else 'default'

    @property
    def qq_binding_granted(self):
        return self.is_feature_granted(SpaceFeatureKeyChoice.QQ_IDENTITY_BINDING)

    @property
    def qq_binding_available(self):
        return self.qq_binding_granted and self.qq_binding_enabled

    def require_qq_binding_granted(self):
        if not self.qq_binding_granted:
            raise SpaceErrors.QQ_BINDING_NOT_GRANTED

    def require_qq_binding_enabled(self):
        self.require_qq_binding_granted()
        if not self.qq_binding_enabled:
            raise SpaceErrors.QQ_BINDING_DISABLED

    def require_chat_enabled(self):
        if not self.chat_enabled:
            raise SpaceErrors.CHAT_DISABLED

    def require_submission_enabled(self):
        self.require_square_enabled()
        if not self.submission_enabled:
            raise SpaceErrors.SUBMISSION_DISABLED

    def require_message_composer_enabled(self):
        if self.chat_enabled:
            return
        self.require_submission_enabled()

    def require_square_enabled(self, scope=None):
        if self.verification_tier == 'email' or not self.group_square_enabled:
            raise SpaceErrors.SQUARE_DISABLED
        if scope == 'all' and not self.square_explore_enabled:
            raise SpaceErrors.SQUARE_EXPLORE_DISABLED

    def require_square_free_post_enabled(self):
        self.require_square_enabled()
        if not self.square_free_post_enabled:
            raise SpaceErrors.SQUARE_FREE_POST_DISABLED

    def require_group_join_allowed(self, user):
        user.require_capability('chat.group.join')

    def require_group_send_allowed(self, user):
        user.require_capability('chat.group.send')

    def json(self):
        return self.jsonl()

    def jsonl(self):
        return self.dictify(
            'site_theme',
            'annual_recap_available',
            'id->space_id',
            'name',
            'slug',
            'official_user',
            'group_square_enabled',
            'chat_enabled',
            'space_group_enabled',
            'square_free_post_enabled',
            'submission_enabled',
            'research_enabled',
            'square_explore_enabled',
            'qq_binding_available',
            'oauth_developer_available',
            'unverified_group_policy',
            'member_limit',
            'join_mode',
            'verification_tier',
            'tier_member_limit',
            'level_names',
            'created_at',
        )

    def json_private(self):
        return self.dictify(
            'site_theme',
            'qixi_theme_granted',
            'qixi_theme_enabled',
            'christmas_theme_granted',
            'christmas_theme_enabled',
            'annual_recap_granted',
            'annual_recap_enabled',
            'id->space_id',
            'name',
            'slug',
            'email',
            'email_verified_at',
            'official_user',
            'group_square_enabled',
            'chat_enabled',
            'space_group_enabled',
            'square_free_post_enabled',
            'submission_enabled',
            'research_enabled',
            'square_explore_enabled',
            'qq_binding_enabled',
            'qq_binding_granted',
            'oauth_developer_eligible',
            'oauth_developer_granted',
            'oauth_developer_enabled',
            'unverified_group_policy',
            'member_limit',
            'join_mode',
            'verification_tier',
            'tier_member_limit',
            'admin_phone',
            'admin_phone_verified_at',
            'identity_submitted_at',
            'identity_verified_at',
            'level_names',
            'created_at',
        )


class SpaceJoinApplication(models.Model):
    space = models.ForeignKey(Space, on_delete=models.CASCADE, related_name='join_applications')
    name = models.CharField(max_length=8)
    note = models.CharField(max_length=240, blank=True, default='')
    receipt_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=8, default='pending', choices=[
        ('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected'), ('joined', 'Joined'),
    ])
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['space', 'status', 'id'], name='space_join_applications_idx')]
        constraints = [models.UniqueConstraint(fields=['space', 'receipt_hash'], name='space_unique_join_receipt')]

    def receipt_json(self):
        return dict(name=self.name, status=self.status, created_at=self.created_at.timestamp())

    def admin_json(self):
        return dict(id=self.id, note=self.note,
                    reviewed_at=self.reviewed_at.timestamp() if self.reviewed_at else None,
                    **self.receipt_json())


class SpaceFeatureGrant(models.Model):
    space = models.ForeignKey(Space, on_delete=models.CASCADE, related_name='feature_grants')
    feature_key = models.CharField(max_length=64, choices=SpaceFeatureKeyChoice.to_choices())
    granted_by = models.EmailField(blank=True, default='')
    granted_at = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['space', 'feature_key'], name='unique_space_feature_grant'),
        ]

    @classmethod
    def set_granted(cls, space, feature_key, granted, granted_by=''):
        if feature_key not in dict(SpaceFeatureKeyChoice.to_choices()):
            raise ValueError('Unsupported space feature.')
        with transaction.atomic():
            Space.objects.select_for_update().get(pk=space.pk)
            item, _created = cls.objects.select_for_update().get_or_create(
                space=space,
                feature_key=feature_key,
                defaults={'granted_by': granted_by if granted else ''},
            )
            was_granted = not _created and item.revoked_at is None
            if granted:
                item.granted_by = str(granted_by or '')[:254]
                item.granted_at = timezone.now()
                item.revoked_at = None
            else:
                item.revoked_at = timezone.now()
            item.save(update_fields=['granted_by', 'granted_at', 'revoked_at'])
            setting = {
                SpaceFeatureKeyChoice.QQ_IDENTITY_BINDING: 'qq_binding_enabled',
                SpaceFeatureKeyChoice.OAUTH_DEVELOPER: 'oauth_developer_enabled',
                SpaceFeatureKeyChoice.QIXI_THEME: 'qixi_theme_enabled',
                SpaceFeatureKeyChoice.ANNUAL_RECAP: 'annual_recap_enabled',
                SpaceFeatureKeyChoice.CHRISTMAS_THEME: 'christmas_theme_enabled',
            }[feature_key]
            # A new grant never activates a legacy or stale space setting.
            if not granted or not was_granted:
                Space.objects.filter(id=space.id).update(**{setting: False})
                setattr(space, setting, False)
            getattr(space, '_prefetched_objects_cache', {}).pop('feature_grants', None)
        return item


class SpaceOperator(models.Model):
    MAX_PER_SPACE = 5

    space = models.ForeignKey(Space, on_delete=models.CASCADE, related_name='operators')
    user = models.OneToOneField('User.User', on_delete=models.CASCADE, related_name='space_operator')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('created_at', 'id')

    def json(self):
        return dict(
            operator_id=self.id,
            user=self.user.jsonl(),
            created_at=self.created_at.timestamp(),
        )


class SpaceEmailCodePurposeChoice(Choice):
    REGISTER = 1
    LOGIN = 2


class SpacePhoneVerificationCode(models.Model):
    CODE_LENGTH = 6
    EXPIRE_SECONDS = 10 * 60

    space = models.ForeignKey(Space, on_delete=models.CASCADE, related_name='phone_codes')
    phone = models.CharField(max_length=32, db_index=True)
    code = models.CharField(max_length=CODE_LENGTH, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, space, phone):
        normalized = str(phone or '').strip()
        if not normalized:
            raise SpaceErrors.PHONE_REQUIRED
        if space.admin_phone_verified_at is not None:
            raise SpaceErrors.PHONE_ALREADY_VERIFIED
        now = timezone.now()
        cls.objects.filter(space=space, used_at__isnull=True).update(used_at=now)
        return cls.objects.create(
            space=space,
            phone=normalized,
            code=get_random_string(cls.CODE_LENGTH, allowed_chars='0123456789'),
            expires_at=now + datetime.timedelta(seconds=cls.EXPIRE_SECONDS),
        )

    @classmethod
    def verify(cls, space, phone, code):
        item = cls.objects.filter(
            space=space,
            phone=str(phone or '').strip(),
            code=str(code or '').strip(),
            used_at__isnull=True,
        ).order_by('-created_at').first()
        if item is None:
            raise SpaceErrors.PHONE_CODE_INVALID
        if item.expires_at <= timezone.now():
            raise SpaceErrors.PHONE_CODE_EXPIRED
        item.used_at = timezone.now()
        item.save(update_fields=['used_at'])
        space.admin_phone = item.phone
        space.admin_phone_verified_at = timezone.now()
        space.capacity_notice_tier = 0
        space.save(update_fields=['admin_phone', 'admin_phone_verified_at', 'capacity_notice_tier'])
        return space


class SpaceEmailVerificationCode(models.Model):
    CODE_LENGTH = 6
    EXPIRE_SECONDS = 10 * 60
    SEND_COOLDOWN_SECONDS = 60

    space = models.ForeignKey(
        Space,
        on_delete=models.CASCADE,
        related_name='email_codes',
        null=True,
        blank=True,
    )
    email = models.EmailField(db_index=True)
    purpose = models.IntegerField(
        choices=SpaceEmailCodePurposeChoice.to_choices(),
        db_index=True,
    )
    code = models.CharField(max_length=CODE_LENGTH, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, email: str, purpose: int, space: Space = None):
        email = (email or '').strip().lower()
        now = timezone.now()
        with transaction.atomic():
            if space is not None:
                Space.objects.select_for_update().only('id').get(id=space.id)
            query = cls.objects.select_for_update().filter(
                email=email,
                purpose=purpose,
                used_at__isnull=True,
            )
            if space is None:
                query = query.filter(space__isnull=True)
            else:
                query = query.filter(space=space)
            latest = query.order_by('-created_at').first()
            if latest and latest.created_at > now - datetime.timedelta(seconds=cls.SEND_COOLDOWN_SECONDS):
                raise SpaceErrors.EMAIL_CODE_TOO_FREQUENT
            query.update(used_at=now)

            code = get_random_string(cls.CODE_LENGTH, allowed_chars='0123456789')
            return cls.objects.create(
                space=space,
                email=email,
                purpose=purpose,
                code=code,
                expires_at=now + datetime.timedelta(seconds=cls.EXPIRE_SECONDS),
            )

    @classmethod
    def verify(cls, email: str, code: str, purpose: int, space: Space = None):
        email = (email or '').strip().lower()
        code = (code or '').strip()
        query = cls.objects.filter(
            email=email,
            purpose=purpose,
            code=code,
            used_at__isnull=True,
        ).order_by('-created_at')
        if space is None:
            query = query.filter(space__isnull=True)
        else:
            query = query.filter(space=space)
        item = query.first()
        if item is None:
            raise SpaceErrors.EMAIL_CODE_INVALID
        if item.expires_at <= timezone.now():
            raise SpaceErrors.EMAIL_CODE_EXPIRED
        item.used_at = timezone.now()
        item.save(update_fields=['used_at'])
        return item
