from datetime import timedelta
import uuid
from typing import List

from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext as _
from smartdjango import models, Choice

from Chat.validators import ChatErrors, ChatMemberErrors, ChatValidator, ChatMemberValidator
from User.models import User

from Chat.voice_models import GroupVoiceCall, GroupVoiceParticipant, VoiceCall, VoiceIdentity, VoiceWeeklyQuota


class ChatTypeChoice(Choice):
    DIRECT = 0
    GROUP = 1


class ChatPurposeChoice(Choice):
    NORMAL = 0
    SUBMISSION = 1
    RESEARCH = 2


class ChatMemberRoleChoice(Choice):
    MEMBER = 0
    OWNER = 1


class ChatMemberStatusChoice(Choice):
    PENDING = 0
    ACTIVE = 1
    LEFT = 2
    REJECTED = 3
    KICKED = 4


class SubmissionMemberRoleChoice(Choice):
    AUTHOR = 0
    REVIEWER = 1


class SubmissionInviteStatusChoice(Choice):
    PENDING = 0
    ACCEPTED = 1
    EXPIRED = 2
    DECLINED = 3


class SubmissionStatusChoice(Choice):
    DRAFT = 0
    REVIEW = 1
    REVISION = 2
    TERMINATED = 3
    READY = 4
    PUBLISHED = 5
    WITHDRAWN = 6


class Chat(models.Model):
    validators = ChatValidator
    vldt = ChatValidator

    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='chats', db_index=True)
    chat_type = models.IntegerField(choices=ChatTypeChoice.to_choices(), db_index=True)
    purpose = models.IntegerField(choices=ChatPurposeChoice.to_choices(), default=ChatPurposeChoice.NORMAL, db_index=True)
    title = models.CharField(max_length=vldt.TITLE_MAX_LENGTH, null=True, blank=True)
    group_background_theme = models.CharField(max_length=16, blank=True, default='')
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_chats')

    created_at = models.DateTimeField(auto_now_add=True)
    last_chat_at = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    is_space_group = models.BooleanField(default=False, db_index=True)

    @classmethod
    def index(cls, chat_id):
        try:
            return cls.objects.get(id=chat_id, is_deleted=False)
        except cls.DoesNotExist:
            raise ChatErrors.NOT_EXISTS(chat=chat_id)

    @property
    def group(self):
        return self.chat_type == ChatTypeChoice.GROUP

    @property
    def direct(self):
        return self.chat_type == ChatTypeChoice.DIRECT

    @property
    def submission(self):
        return self.purpose == ChatPurposeChoice.SUBMISSION

    @property
    def research(self):
        return self.purpose == ChatPurposeChoice.RESEARCH

    def _dictify_purpose(self):
        return 'research' if self.research else 'submission' if self.submission else 'normal'

    def _dictify_created_at(self):
        return self.created_at.timestamp()

    def _dictify_last_chat_at(self):
        return self.last_chat_at.timestamp()

    def _dictify_last_message(self):
        from Message.models import Message
        message = Message.latest_preview_for_user(self)
        if message is not None:
            return message.jsonl()
        return None

    def active_members(self):
        return self.chat_members.filter(
            status=ChatMemberStatusChoice.ACTIVE,
            user__is_deleted=False,
        ).select_related('user')

    def ordered_members(self):
        members = self.active_members()
        if not self.research:
            return members.order_by('joined_at', 'created_at', 'id')

        # Research memberships start at chat creation for history access.
        # The latest accepted invitation records when the member actually joined.
        accepted_at = SubmissionInvite.objects.filter(
            chat_id=self.pk,
            invitee_id=OuterRef('user_id'),
            status=SubmissionInviteStatusChoice.ACCEPTED,
            accepted_at__isnull=False,
        ).order_by('-accepted_at').values('accepted_at')[:1]
        return members.annotate(
            roster_joined_at=Coalesce(Subquery(accepted_at), 'joined_at', 'created_at'),
        ).order_by('roster_joined_at', 'user_id')

    def _dictify_members(self):
        payload = []
        for item in self.ordered_members():
            user = item.user.jsonl()
            joined_at = item.roster_joined_at if self.research else item.joined_at
            user['joined_at'] = joined_at.timestamp() if joined_at else None
            user['submission_role'] = item.submission_role_name
            user['group_chat_mute'] = item.mute_payload()
            payload.append(user)
        return payload

    def _dictify_owner(self):
        owner = ChatMember.objects.filter(
            chat=self,
            role=ChatMemberRoleChoice.OWNER,
            status=ChatMemberStatusChoice.ACTIVE,
            user__is_deleted=False,
        ).select_related('user').first()
        return owner.user.tiny_json() if owner else None

    def json(self, *, include_last_message=True):
        fields = (
            'id->chat_id',
            'chat_type',
            'purpose',
            'title',
            'group_background_theme',
            'is_space_group',
            'owner',
            'members',
            'group',
            'created_at',
            'last_chat_at',
        )
        return self.dictify(*fields, *(['last_message'] if include_last_message else []))

    def set_group_background(self, operator: User, theme: str):
        from User.home_city import WEATHER_BACKGROUND_STYLES

        if not self.group or self.submission:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if not self.is_owner(operator):
            raise ChatErrors.FORBIDDEN
        normalized_theme = operator.validators.chat_background_theme(theme) if theme else ''
        if normalized_theme == 'custom' or normalized_theme in WEATHER_BACKGROUND_STYLES:
            raise ChatErrors.FORBIDDEN
        if normalized_theme != self.group_background_theme:
            if normalized_theme:
                operator.require_capability(f'menu.personalization.background.use.{normalized_theme}')
            self.group_background_theme = normalized_theme
            self.save(update_fields=['group_background_theme'])
            self._emit_state_changed()
        return self

    def jsonl(self):
        return self.json()

    def _active_user_ids(self):
        return list(
            ChatMember.objects.filter(
                chat=self,
                status=ChatMemberStatusChoice.ACTIVE,
                user__is_deleted=False,
            ).values_list('user_id', flat=True)
        )

    def _emit_state_changed(self, extra_user_ids=None):
        from User.models import UserStateEvent, UserStateEventKindChoice

        user_ids = set(self._active_user_ids())
        user_ids.update(extra_user_ids or [])
        UserStateEvent.emit_many(user_ids, UserStateEventKindChoice.CHATS_CHANGED, self.id)

    def remove(self):
        if self.research:
            raise ChatErrors.FORBIDDEN
        if self.submission:
            raise ChatErrors.FORBIDDEN
        if self.is_space_group:
            raise ChatErrors.FORBIDDEN
        user_ids = self._active_user_ids()
        self.is_deleted = True
        self.save(update_fields=['is_deleted'])
        self._emit_state_changed(user_ids)

    def has_active_member(self, user: User):
        if self.research and not user.space.research_enabled:
            return False
        member_exists = ChatMember.objects.filter(
            chat=self,
            user=user,
            status=ChatMemberStatusChoice.ACTIVE,
        ).exists()
        if not member_exists:
            return False
        if not self.direct:
            return True
        return self._direct_friendship_valid()

    def is_owner(self, user: User):
        return ChatMember.objects.filter(
            chat=self,
            user=user,
            role=ChatMemberRoleChoice.OWNER,
            status=ChatMemberStatusChoice.ACTIVE,
        ).exists()

    def send_restriction_for(self, user: User):
        global_mute = user.chat_mute_payload()
        if global_mute['active']:
            return {'scope': 'global', **global_mute}
        if self.group:
            member = ChatMember.objects.filter(
                chat=self,
                user=user,
                status=ChatMemberStatusChoice.ACTIVE,
            ).first()
            if member:
                group_mute = member.mute_payload()
                if group_mute['active']:
                    return {'scope': 'group', **group_mute}
        return {'scope': None, 'active': False, 'permanent': False, 'muted_until': None}

    def require_user_message_allowed(self, user: User):
        from Message.validators import MessageErrors

        if self.send_restriction_for(user)['active']:
            raise MessageErrors.CHAT_MUTED
        return self

    def mute_member(self, operator: User, target: User, duration: str):
        from utils.chat_moderation import resolve_chat_mute

        if not self.group or self.submission:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if not (self.is_owner(operator) or operator.can_operate_square):
            raise ChatErrors.FORBIDDEN
        if target.is_space_operator and not operator.is_official:
            raise ChatErrors.FORBIDDEN
        if target.id == operator.id or target.is_official:
            raise ChatErrors.FORBIDDEN
        member = ChatMember.objects.filter(
            chat=self,
            user=target,
            status=ChatMemberStatusChoice.ACTIVE,
        ).first()
        if member is None:
            raise ChatMemberErrors.NOT_MEMBER(user=target.name, chat=self.id)
        if member.role == ChatMemberRoleChoice.OWNER:
            raise ChatErrors.FORBIDDEN
        permanent, muted_until = resolve_chat_mute(duration)
        with transaction.atomic():
            member.chat_muted_permanently = permanent
            member.chat_muted_until = muted_until
            member.chat_muted_by = operator
            member.save(update_fields=['chat_muted_permanently', 'chat_muted_until', 'chat_muted_by', 'updated_at'])
            from Message.models import Message
            Message.create_system(
                self,
                operator,
                'group_member_muted',
                member_name=target.name,
                member_user_id=target.id,
                duration=duration,
            )
            self._emit_state_changed()
        return member

    def unmute_member(self, operator: User, target: User):
        if not self.group or self.submission:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if not (self.is_owner(operator) or operator.is_space_operator):
            raise ChatErrors.FORBIDDEN
        member = ChatMember.objects.filter(
            chat=self,
            user=target,
            status=ChatMemberStatusChoice.ACTIVE,
        ).first()
        if member is None:
            raise ChatMemberErrors.NOT_MEMBER(user=target.name, chat=self.id)
        was_active = member.mute_payload()['active']
        member.chat_muted_permanently = False
        member.chat_muted_until = None
        member.chat_muted_by = None
        member.save(update_fields=['chat_muted_permanently', 'chat_muted_until', 'chat_muted_by', 'updated_at'])
        if was_active:
            from Message.models import Message
            Message.create_system(self, operator, 'group_member_unmuted', member_name=target.name,member_user_id=target.id)
            self._emit_state_changed()
        return member

    @classmethod
    def get_user_chats(cls, user: User, purpose=ChatPurposeChoice.NORMAL, submission_role=None):
        filters = dict(
            is_deleted=False,
            chat_members__user=user,
            chat_members__status=ChatMemberStatusChoice.ACTIVE,
            purpose__in=[ChatPurposeChoice.NORMAL, ChatPurposeChoice.RESEARCH] if purpose == ChatPurposeChoice.NORMAL and user.space.research_enabled else [purpose],
        )
        if purpose == ChatPurposeChoice.SUBMISSION:
            if submission_role == 'reviewer':
                filters.update(
                    chat_members__submission_role=SubmissionMemberRoleChoice.REVIEWER,
                    submission_record__status__gt=SubmissionStatusChoice.DRAFT,
                )
            else:
                filters['chat_members__submission_role'] = SubmissionMemberRoleChoice.AUTHOR
        chats = list(
            cls.objects.filter(**filters).distinct()
        )
        return [
            chat for chat in chats
            if chat.has_active_member(user)
            and (not chat.is_space_group or user.is_official or user.has_password)
            and (not chat.is_space_group or user.space.space_group_enabled)
            and (chat.submission or not chat.group or user.has_capability('chat.group.join'))
        ]

    @classmethod
    def sync_space_group(cls, space):
        if not space.space_group_enabled or not space.official_user_id:
            return None
        with transaction.atomic():
            from Space.models import Space
            Space.objects.select_for_update().get(id=space.id)
            chat, _created = cls.objects.get_or_create(
                space=space,
                is_space_group=True,
                is_deleted=False,
                defaults=dict(
                    chat_type=ChatTypeChoice.GROUP,
                    purpose=ChatPurposeChoice.NORMAL,
                    title=f'{space.name} · 大家',
                    created_by=space.official_user,
                ),
            )
            cls.ensure_space_group_member(space.official_user, chat=chat)
            ChatMember.objects.filter(
                chat=chat,
                status=ChatMemberStatusChoice.ACTIVE,
                user__is_deleted=False,
                user__password__isnull=True,
            ).exclude(user_id=space.official_user_id).update(
                status=ChatMemberStatusChoice.KICKED,
                left_at=timezone.now(),
            )
            ChatMember.objects.filter(
                chat=chat,
                status=ChatMemberStatusChoice.ACTIVE,
                user__is_deleted=False,
                user__password='',
            ).exclude(user_id=space.official_user_id).update(
                status=ChatMemberStatusChoice.KICKED,
                left_at=timezone.now(),
            )
            users = User.objects.filter(
                space=space,
                is_deleted=False,
                left_space_group_manually=False,
            ).exclude(
                Q(id=space.official_user_id) | Q(password__isnull=True) | Q(password='')
            ).order_by('created_at', 'id')
            for user in users:
                cls.ensure_space_group_member(user, chat=chat)
            if _created:
                from Message.models import Message
                Message.create_system(
                    chat=chat,
                    user=space.official_user,
                    event='space_group_created',
                    group_title=chat.title,
                )
            return chat

    @classmethod
    def dissolve_space_group(cls, space):
        chat = cls.objects.filter(
            space=space,
            is_space_group=True,
            is_deleted=False,
        ).first()
        if chat is None:
            return None
        user_ids = chat._active_user_ids()
        chat.is_deleted = True
        chat.save(update_fields=['is_deleted'])
        chat._emit_state_changed(user_ids)
        return chat

    @classmethod
    def ensure_space_group_member(cls, user, chat=None):
        if not user.space.space_group_enabled or user.is_deleted:
            return None
        if not user.is_official and not user.has_password:
            return None
        if user.left_space_group_manually and not user.is_official:
            return None
        chat = chat or cls.sync_space_group(user.space)
        if chat is None:
            return None
        member, created = ChatMember.objects.get_or_create(
            chat=chat,
            user=user,
            defaults=dict(
                role=ChatMemberRoleChoice.OWNER if user.is_official else ChatMemberRoleChoice.MEMBER,
                status=ChatMemberStatusChoice.ACTIVE,
                invited_by=user.space.official_user,
                joined_at=timezone.now(),
                left_at=None,
            ),
        )
        joined = created or member.status != ChatMemberStatusChoice.ACTIVE
        if not created and joined:
            member.status = ChatMemberStatusChoice.ACTIVE
            member.role = ChatMemberRoleChoice.OWNER if user.is_official else ChatMemberRoleChoice.MEMBER
            member.joined_at = timezone.now()
            member.left_at = None
            member.save(update_fields=['status', 'role', 'joined_at', 'left_at', 'updated_at'])
        if joined and not user.is_official:
            from Message.models import Message
            Message.create_system(
                chat=chat,
                user=user.space.official_user,
                event='space_group_member_joined',
                member_name=user.name,
                member_user_id=user.id,
                space_name=user.space.name,
            )
        return member

    @classmethod
    def _pair(cls, self_user: User, peer_user: User):
        if self_user.id == peer_user.id:
            raise ChatErrors.FORBIDDEN
        if self_user.space_id != peer_user.space_id:
            raise ChatErrors.UNALIGNED_SPACE
        if self_user.id < peer_user.id:
            return self_user, peer_user
        return peer_user, self_user

    @classmethod
    def _has_friendship(cls, user_low: User, user_high: User):
        from Friendship.models import Friendship, FriendshipStatusChoice

        return Friendship.objects.filter(
            space=user_low.space,
            user_low=user_low,
            user_high=user_high,
            status=FriendshipStatusChoice.ACCEPTED,
        ).exists()

    @classmethod
    def _require_friendship(cls, user_low: User, user_high: User):
        if not cls._has_friendship(user_low, user_high):
            raise ChatErrors.NOT_FRIENDS

    @classmethod
    def _require_friend_of(cls, owner: User, target: User):
        user_low, user_high = cls._pair(owner, target)
        if not cls._has_friendship(user_low, user_high):
            raise ChatErrors.TARGET_NOT_FRIEND(user=target.name)

    def _direct_friendship_valid(self):
        if not self.direct:
            return True
        active_member_ids = list(
            ChatMember.objects.filter(
                chat=self,
                status=ChatMemberStatusChoice.ACTIVE,
            ).values_list('user_id', flat=True)
        )
        if len(active_member_ids) != 2:
            return False
        user_low_id, user_high_id = sorted(active_member_ids)
        from Friendship.models import Friendship, FriendshipStatusChoice
        return Friendship.objects.filter(
            space_id=self.space_id,
            user_low_id=user_low_id,
            user_high_id=user_high_id,
            status=FriendshipStatusChoice.ACCEPTED,
        ).exists()

    @classmethod
    def get_or_create_direct(cls, self_user: User, peer_user: User):
        user_low, user_high = cls._pair(self_user, peer_user)
        cls._require_friendship(user_low, user_high)
        direct_chats = cls.objects.filter(
            space_id=user_low.space_id,
            chat_type=ChatTypeChoice.DIRECT,
            is_deleted=False,
        )
        for chat in direct_chats:
            active_member_ids = list(
                ChatMember.objects.filter(chat=chat, status=ChatMemberStatusChoice.ACTIVE)
                .values_list('user_id', flat=True)
            )
            if len(active_member_ids) == 2 and set(active_member_ids) == {user_low.id, user_high.id}:
                return chat

        with transaction.atomic():
            chat = cls.objects.create(
                space_id=user_low.space_id,
                chat_type=ChatTypeChoice.DIRECT,
                title=None,
                created_by=self_user,
            )
            ChatMember.objects.create(
                chat=chat,
                user=user_low,
                role=ChatMemberRoleChoice.MEMBER,
                status=ChatMemberStatusChoice.ACTIVE,
                invited_by=self_user,
                joined_at=timezone.now(),
            )
            ChatMember.objects.create(
                chat=chat,
                user=user_high,
                role=ChatMemberRoleChoice.MEMBER,
                status=ChatMemberStatusChoice.ACTIVE,
                invited_by=self_user,
                joined_at=timezone.now(),
            )
            chat._emit_state_changed()
            return chat

    @classmethod
    def ensure_direct_friendship(cls, initiator: User, peer: User):
        from Friendship.models import Friendship, FriendshipStatusChoice

        space, user_low, user_high = Friendship._pair(initiator, peer)
        friendship, _created = Friendship.objects.get_or_create(
            space=space,
            user_low=user_low,
            user_high=user_high,
            defaults=dict(
                requested_by=initiator,
                status=FriendshipStatusChoice.ACCEPTED,
                responded_at=timezone.now(),
                source=Friendship.SOURCE_DIRECT,
            ),
        )
        if friendship.status != FriendshipStatusChoice.ACCEPTED:
            friendship.status = FriendshipStatusChoice.ACCEPTED
            friendship.requested_by = initiator
            friendship.responded_at = timezone.now()
            friendship.source = Friendship.SOURCE_DIRECT
            friendship.save(update_fields=['status', 'requested_by', 'responded_at', 'source', 'updated_at'])
        friendship._emit_state_changes(chats=True, friends=True, requests=True)
        return friendship

    @classmethod
    def create_group(cls, creator: User, users: List[User], title: str = None):
        creator.space.require_chat_enabled()
        creator.require_capability('chat.group.create')
        normalized = {creator.id: creator}
        for user in users:
            if user.space_id != creator.space_id:
                raise ChatErrors.UNALIGNED_SPACE
            if user.is_deleted:
                raise ChatErrors.USER_DELETED(user=user.name)
            if user.id != creator.id:
                cls._require_friend_of(creator, user)
                creator.space.require_group_join_allowed(user)
            normalized[user.id] = user

        final_title = (title or '').strip()
        if not final_title:
            final_title = _('Group Chat')

        with transaction.atomic():
            chat = cls.objects.create(
                space=creator.space,
                chat_type=ChatTypeChoice.GROUP,
                title=final_title,
                created_by=creator,
            )
            ChatMember.objects.create(
                chat=chat,
                user=creator,
                role=ChatMemberRoleChoice.OWNER,
                status=ChatMemberStatusChoice.ACTIVE,
                invited_by=creator,
                joined_at=timezone.now(),
            )
            for user in normalized.values():
                if user.id == creator.id:
                    continue
                ChatMember.invite(chat=chat, user=user, invited_by=creator)
            from Message.models import Message
            invited_names = [user.name for user in normalized.values() if user.id != creator.id]
            Message.create_system(
                chat,
                creator,
                'group_created',
                member_names=invited_names,
                member_user_ids=[user.id for user in normalized.values() if user.id!=creator.id],
                member_count=len(invited_names),
            )
            creator.award_growth('explore:create_group')
            chat._emit_state_changed()
            return chat

    @classmethod
    def create_submission(cls, creator: User, recipient: User, title: str, client_draft_id: str):
        creator.space.require_submission_enabled()
        if recipient.space_id != creator.space_id or recipient.is_deleted:
            raise ChatErrors.SUBMISSION_RECIPIENT_INVALID
        if not (recipient.is_official or recipient.is_space_operator):
            raise ChatErrors.SUBMISSION_RECIPIENT_INVALID
        normalized_title = (title or '').strip()
        if not normalized_title:
            raise ChatErrors.SUBMISSION_TITLE_REQUIRED

        existing = cls.objects.filter(
            space=creator.space,
            purpose=ChatPurposeChoice.SUBMISSION,
            created_by=creator,
            submission_record__client_draft_id=client_draft_id,
            is_deleted=False,
        ).first()
        if existing is not None:
            return existing, False

        from Friendship.models import Friendship, FriendshipStatusChoice
        space, user_low, user_high = Friendship._pair(creator, recipient)
        friendship, _created = Friendship.objects.get_or_create(
            space=space,
            user_low=user_low,
            user_high=user_high,
            defaults=dict(
                requested_by=creator,
                status=FriendshipStatusChoice.ACCEPTED,
                responded_at=timezone.now(),
                source=Friendship.SOURCE_DIRECT,
            ),
        )
        if friendship.status != FriendshipStatusChoice.ACCEPTED:
            friendship.status = FriendshipStatusChoice.ACCEPTED
            friendship.responded_at = timezone.now()
            friendship.save(update_fields=['status', 'responded_at', 'updated_at'])
        friendship._emit_state_changes(chats=True, friends=True, requests=True)

        chat = cls.objects.create(
            space=creator.space,
            chat_type=ChatTypeChoice.GROUP,
            purpose=ChatPurposeChoice.SUBMISSION,
            title=normalized_title,
            created_by=creator,
        )
        ChatMember.objects.create(
            chat=chat,
            user=creator,
            role=ChatMemberRoleChoice.MEMBER,
            submission_role=SubmissionMemberRoleChoice.AUTHOR,
            status=ChatMemberStatusChoice.ACTIVE,
            invited_by=creator,
            joined_at=chat.created_at,
        )
        ChatMember.objects.create(
            chat=chat,
            user=recipient,
            role=ChatMemberRoleChoice.OWNER,
            submission_role=SubmissionMemberRoleChoice.REVIEWER,
            status=ChatMemberStatusChoice.ACTIVE,
            invited_by=creator,
            joined_at=chat.created_at,
        )
        Submission.objects.create(
            chat=chat,
            author=creator,
            recipient=recipient,
            client_draft_id=client_draft_id,
        )
        return chat, True

    def rename(self, operator: User, title: str):
        if self.research:
            raise ChatErrors.FORBIDDEN
        if not self.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if self.is_space_group and not operator.is_official:
            raise ChatErrors.FORBIDDEN
        operator.require_capability('chat.group.rename')
        next_title = (title or '').strip() or self.title
        if next_title == self.title:
            return
        previous_title = self.title
        with transaction.atomic():
            self.title = next_title
            self.save(update_fields=['title'])
            from Message.models import Message
            Message.create_system(
                self,
                operator,
                'group_renamed',
                old_title=previous_title,
                new_title=next_title,
            )
            self._emit_state_changed()

    def invite_member(self, inviter: User, user: User):
        if self.research:
            raise ChatErrors.FORBIDDEN
        if not self.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if self.submission:
            raise ChatErrors.FORBIDDEN
        inviter.require_capability('chat.group.invite')
        if user.space_id != self.space_id:
            raise ChatErrors.UNALIGNED_SPACE
        if user.is_deleted:
            raise ChatErrors.USER_DELETED(user=user.name)
        if user.id != inviter.id:
            self._require_friend_of(inviter, user)
            self.space.require_group_join_allowed(user)
        member = ChatMember.invite(chat=self, user=user, invited_by=inviter)
        self._emit_state_changed([user.id])
        return member

    def invite_submission_member(self, inviter: User, user: User, submission_role: int):
        if not self.submission:
            raise ChatErrors.FORBIDDEN
        submission = self.submission_record
        inviter_role = submission.role_for(inviter)
        allowed_role = {
            'author': SubmissionMemberRoleChoice.AUTHOR,
            'reviewer': SubmissionMemberRoleChoice.REVIEWER,
        }.get(inviter_role)
        if allowed_role is None or submission_role != allowed_role:
            raise ChatErrors.SUBMISSION_INVITE_FORBIDDEN
        if user.space_id != self.space_id:
            raise ChatErrors.UNALIGNED_SPACE
        if user.is_deleted:
            raise ChatErrors.USER_DELETED(user=user.name)
        if submission_role not in (SubmissionMemberRoleChoice.AUTHOR, SubmissionMemberRoleChoice.REVIEWER):
            raise ChatErrors.SUBMISSION_ROLE_INVALID
        if submission_role == SubmissionMemberRoleChoice.AUTHOR and inviter.id != submission.author_id:
            raise ChatErrors.SUBMISSION_INVITE_FORBIDDEN
        if submission_role == SubmissionMemberRoleChoice.AUTHOR:
            self._require_friend_of(inviter, user)
        if submission_role == SubmissionMemberRoleChoice.REVIEWER and not (user.is_official or user.is_space_operator):
            raise ChatErrors.SUBMISSION_RECIPIENT_INVALID
        with transaction.atomic():
            invitation = SubmissionInvite.create_invitation(
                chat=self,
                invitee=user,
                inviter=inviter,
                role=submission_role,
            )
            if submission_role == SubmissionMemberRoleChoice.REVIEWER:
                self.ensure_direct_friendship(inviter, user)
            from Message.models import Message
            message = Message.create_submission_invite(invitation)
            return invitation, message

    def invite_members(self, inviter: User, users: List[User]):
        with transaction.atomic():
            members = [self.invite_member(inviter, user) for user in users]
            if members:
                from Message.models import Message
                Message.create_system(
                    self,
                    inviter,
                    'members_invited',
                    member_names=[member.user.name for member in members],
                    member_user_ids=[member.user_id for member in members],
                    member_count=len(members),
                )
            return members

    def respond_invite(self, user: User, accept: bool):
        if not self.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if self.submission:
            raise ChatErrors.SUBMISSION_INVITE_FORBIDDEN
        member = ChatMember.respond(chat=self, user=user, accept=accept)
        self._emit_state_changed([user.id])
        return member

    def remove_member(self, operator: User, user: User):
        if self.research:
            raise ChatErrors.FORBIDDEN
        if not self.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if not self.is_owner(operator):
            raise ChatErrors.FORBIDDEN
        member = ChatMember.kick(chat=self, user=user)
        self._emit_state_changed([user.id])
        return member

    def remove_members(self, operator: User, users: List[User]):
        with transaction.atomic():
            members = [self.remove_member(operator, user) for user in users]
            if members:
                from Message.models import Message
                Message.create_system(
                    self,
                    operator,
                    'members_removed',
                    member_names=[member.user.name for member in members],
                    member_user_ids=[member.user_id for member in members],
                    member_count=len(members),
                )
            return members

    def transfer_ownership(self, operator: User, target: User):
        if self.research:
            raise ChatErrors.FORBIDDEN
        if self.submission or self.is_space_group:
            raise ChatErrors.FORBIDDEN
        if not self.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=self.id)
        if operator.id == target.id:
            raise ChatMemberErrors.OWNER_TRANSFER_TO_SELF

        with transaction.atomic():
            owner_member = ChatMember.objects.select_for_update().filter(
                chat=self,
                user=operator,
                role=ChatMemberRoleChoice.OWNER,
                status=ChatMemberStatusChoice.ACTIVE,
            ).first()
            if owner_member is None:
                raise ChatErrors.FORBIDDEN
            target_member = ChatMember.objects.select_for_update().filter(
                chat=self,
                user=target,
                status=ChatMemberStatusChoice.ACTIVE,
                user__is_deleted=False,
            ).first()
            if target_member is None:
                raise ChatMemberErrors.NOT_MEMBER(user=target.name, chat=self.id)

            owner_member.role = ChatMemberRoleChoice.MEMBER
            owner_member.save(update_fields=['role', 'updated_at'])
            target_member.role = ChatMemberRoleChoice.OWNER
            target_member.save(update_fields=['role', 'updated_at'])

            from Message.models import Message
            Message.create_system(
                self,
                operator,
                'ownership_transferred',
                new_owner_name=target.name,
                new_owner_user_id=target.id,
            )
            self._emit_state_changed()
        return target_member

    def leave(self, user: User):
        if self.research:
            raise ChatErrors.FORBIDDEN
        if self.submission:
            raise ChatErrors.SUBMISSION_LEAVE_FORBIDDEN
        member = ChatMember.objects.filter(
            chat=self,
            user=user,
            status=ChatMemberStatusChoice.ACTIVE,
        ).first()
        if member is None:
            raise ChatMemberErrors.NOT_MEMBER(user=user.name, chat=self.id)
        if self.group and member.role == ChatMemberRoleChoice.OWNER:
            raise ChatMemberErrors.OWNER_LEAVE_FORBIDDEN
        with transaction.atomic():
            if self.group:
                from Message.models import Message
                Message.create_system(self, user, 'member_left')
            member.status = ChatMemberStatusChoice.LEFT
            member.left_at = timezone.now()
            member.save(update_fields=['status', 'left_at', 'updated_at'])
            if self.is_space_group:
                user.left_space_group_manually = True
                user.save(update_fields=['left_space_group_manually'])
            self._emit_state_changed([user.id])
        return member


class ChatMember(models.Model):
    validators = ChatMemberValidator
    vldt = ChatMemberValidator

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='chat_members')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_memberships')
    role = models.IntegerField(
        choices=ChatMemberRoleChoice.to_choices(),
        default=ChatMemberRoleChoice.MEMBER,
    )
    submission_role = models.IntegerField(
        choices=SubmissionMemberRoleChoice.to_choices(),
        null=True,
        blank=True,
        db_index=True,
    )
    status = models.IntegerField(
        choices=ChatMemberStatusChoice.to_choices(),
        default=ChatMemberStatusChoice.PENDING,
        db_index=True,
    )
    invited_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_chat_invites',
    )
    joined_at = models.DateTimeField(null=True, blank=True)
    left_at = models.DateTimeField(null=True, blank=True)
    chat_muted_until = models.DateTimeField(null=True, blank=True, db_index=True)
    chat_muted_permanently = models.BooleanField(default=False, db_index=True)
    chat_muted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='managed_group_chat_mutes',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['chat', 'user'], name='unique_chat_member'),
        ]

    def _dictify_created_at(self):
        return self.created_at.timestamp()

    def _dictify_updated_at(self):
        return self.updated_at.timestamp()

    def _dictify_user(self):
        return self.user.tiny_json()

    def _dictify_invited_by(self):
        return self.invited_by.tiny_json() if self.invited_by_id else None

    def _dictify_chat_id(self):
        return self.chat_id

    def _dictify_chat(self):
        return self.chat.jsonl()

    def mute_payload(self):
        from utils.chat_moderation import chat_mute_payload

        return chat_mute_payload(self.chat_muted_permanently, self.chat_muted_until)

    @property
    def submission_role_name(self):
        return {
            SubmissionMemberRoleChoice.AUTHOR: 'author',
            SubmissionMemberRoleChoice.REVIEWER: 'reviewer',
        }.get(self.submission_role)

    def _dictify_submission_role(self):
        return self.submission_role_name

    def json(self):
        return self.dictify('chat_id', 'chat', 'user', 'invited_by', 'role', 'submission_role', 'status', 'created_at', 'updated_at')

    @classmethod
    def index(cls, member_id):
        try:
            return cls.objects.get(id=member_id)
        except cls.DoesNotExist:
            raise ChatMemberErrors.NOT_EXISTS(chat=member_id)

    @classmethod
    def invite(cls, chat: Chat, user: User, invited_by: User):
        member = cls.objects.filter(chat=chat, user=user).first()
        if member is None:
            member = cls.objects.create(
                chat=chat,
                user=user,
                role=ChatMemberRoleChoice.MEMBER,
                status=ChatMemberStatusChoice.ACTIVE,
                invited_by=invited_by,
                joined_at=timezone.now(),
            )
            from User.models import NotificationEvent
            NotificationEvent.emit_system_event(
                user=user,
                actor=invited_by,
                payload=dict(kind='group_invite', chat_id=chat.id, chat_name=chat.title),
            )
            return member

        if member.status == ChatMemberStatusChoice.ACTIVE:
            raise ChatMemberErrors.ALREADY_MEMBER(user=user.name, chat=chat.id)

        member.role = ChatMemberRoleChoice.MEMBER
        member.status = ChatMemberStatusChoice.ACTIVE
        member.invited_by = invited_by
        member.joined_at = timezone.now()
        member.left_at = None
        member.save(update_fields=['role', 'status', 'invited_by', 'joined_at', 'left_at', 'updated_at'])
        from User.models import NotificationEvent
        NotificationEvent.emit_system_event(
            user=user,
            actor=invited_by,
            payload=dict(kind='group_invite', chat_id=chat.id, chat_name=chat.title),
        )
        return member

    @classmethod
    def respond(cls, chat: Chat, user: User, accept: bool):
        member = cls.objects.filter(chat=chat, user=user).first()
        if member is None:
            raise ChatMemberErrors.INVITE_NOT_FOUND
        if member.status != ChatMemberStatusChoice.PENDING:
            raise ChatMemberErrors.INVITE_CLOSED

        if accept:
            member.status = ChatMemberStatusChoice.ACTIVE
            member.joined_at = chat.created_at if chat.submission else timezone.now()
            member.left_at = None
            member.save(update_fields=['status', 'joined_at', 'left_at', 'updated_at'])
        else:
            member.status = ChatMemberStatusChoice.REJECTED
            member.left_at = timezone.now()
            member.save(update_fields=['status', 'left_at', 'updated_at'])

        from User.models import NotificationEvent
        if member.invited_by_id:
            NotificationEvent.emit_system_event(
                user=member.invited_by,
                actor=user,
                payload=dict(
                    kind='group_invite_response',
                    chat_id=chat.id,
                    accepted=bool(accept),
                    user=user.tiny_json(),
                ),
            )
        return member

    @classmethod
    def kick(cls, chat: Chat, user: User):
        member = cls.objects.filter(chat=chat, user=user).first()
        if member is None:
            raise ChatMemberErrors.INVITE_NOT_FOUND
        member.status = ChatMemberStatusChoice.KICKED
        member.left_at = timezone.now()
        member.save(update_fields=['status', 'left_at', 'updated_at'])
        return member

    @classmethod
    def pending_for_user(cls, user: User, limit: int = 100):
        rows = cls.objects.filter(
            user=user,
            status=ChatMemberStatusChoice.PENDING,
            chat__purpose=ChatPurposeChoice.NORMAL,
            chat__is_deleted=False,
        ).select_related('chat', 'invited_by').order_by('-created_at')[:limit]
        return [row.json() for row in rows]


class SubmissionInvite(models.Model):
    EXPIRY_DAYS = 7

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='submission_invites')
    inviter = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sent_submission_invites')
    invitee = models.ForeignKey(User, on_delete=models.CASCADE, related_name='received_submission_invites')
    role = models.IntegerField(choices=SubmissionMemberRoleChoice.to_choices(), db_index=True)
    status = models.IntegerField(
        choices=SubmissionInviteStatusChoice.to_choices(),
        default=SubmissionInviteStatusChoice.PENDING,
        db_index=True,
    )
    expires_at = models.DateTimeField(db_index=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['chat', 'invitee', 'status'], name='submission_invitee_status'),
        ]

    @property
    def role_name(self):
        return {
            SubmissionMemberRoleChoice.AUTHOR: 'author',
            SubmissionMemberRoleChoice.REVIEWER: 'reviewer',
        }[self.role]

    @property
    def effective_status(self):
        if self.status == SubmissionInviteStatusChoice.DECLINED:
            return 'declined'
        if self.status == SubmissionInviteStatusChoice.ACCEPTED:
            return 'accepted'
        if self.status == SubmissionInviteStatusChoice.EXPIRED or self.expires_at <= timezone.now():
            return 'expired'
        member = ChatMember.objects.filter(
            chat=self.chat,
            user=self.invitee,
            status=ChatMemberStatusChoice.ACTIVE,
        ).only('submission_role').first()
        if member is not None:
            if self.chat.purpose == ChatPurposeChoice.RESEARCH:
                return 'accepted'
            return 'accepted' if member.submission_role == self.role else 'conflict'
        return 'pending'

    def can_decline(self, user):
        return bool(user and user.pk == self.invitee_id and user.space_id == self.chat.space_id
                    and self.status == SubmissionInviteStatusChoice.PENDING
                    and self.effective_status == 'pending')

    def jsonl(self, viewer: User = None):
        if self.chat.purpose == ChatPurposeChoice.RESEARCH:
            project = self.chat.research_project
            status = self.effective_status
            return dict(invite_id=self.id, chat_id=self.chat_id, role='author', status=status,
                        project=dict(id=project.pk, title=self.chat.title),
                        inviter=self.inviter.tiny_json(), invitee=self.invitee.tiny_json(),
                        created_at=self.created_at.timestamp(), expires_at=self.expires_at.timestamp(),
                        accepted_at=self.accepted_at.timestamp() if self.accepted_at else None,
                        can_accept=bool(viewer and viewer.pk == self.invitee_id and status == 'pending' and not self.chat.is_deleted and self.chat.space.research_enabled and project.status not in ('completed', 'archived') and self.chat.is_owner(self.inviter)),
                        can_decline=self.can_decline(viewer),
                        submission=dict(title=self.chat.title, status='draft', authors=[self.inviter.tiny_json()], reviewers=[]))
        submission = self.chat.submission_record.jsonl()
        status = self.effective_status
        return dict(
            invite_id=self.id,
            chat_id=self.chat_id,
            role=self.role_name,
            status=status,
            inviter=self.inviter.tiny_json(),
            invitee=self.invitee.tiny_json(),
            created_at=self.created_at.timestamp(),
            expires_at=self.expires_at.timestamp(),
            accepted_at=self.accepted_at.timestamp() if self.accepted_at else None,
            can_accept=bool(viewer and viewer.id == self.invitee_id and status == 'pending'),
            can_decline=self.can_decline(viewer),
            submission=dict(
                title=self.chat.title or '',
                status=submission['status'],
                authors=submission['authors'],
                reviewers=submission['reviewers'],
            ),
        )

    @classmethod
    def create_invitation(cls, chat: Chat, inviter: User, invitee: User, role: int):
        now = timezone.now()
        with transaction.atomic():
            Chat.objects.select_for_update().get(id=chat.id)
            if ChatMember.objects.filter(
                chat=chat,
                user=invitee,
                status=ChatMemberStatusChoice.ACTIVE,
            ).exists():
                raise ChatMemberErrors.ALREADY_MEMBER(user=invitee.name, chat=chat.id)
            cls.objects.filter(
                chat=chat,
                invitee=invitee,
                status=SubmissionInviteStatusChoice.PENDING,
                expires_at__lte=now,
            ).update(status=SubmissionInviteStatusChoice.EXPIRED, updated_at=now)
            if cls.objects.filter(
                chat=chat,
                invitee=invitee,
                role=role,
                status=SubmissionInviteStatusChoice.PENDING,
                expires_at__gt=now,
            ).exists():
                raise ChatMemberErrors.INVITE_PENDING(user=invitee.name, chat=chat.id)
            return cls.objects.create(
                chat=chat,
                inviter=inviter,
                invitee=invitee,
                role=role,
                expires_at=now + timedelta(days=cls.EXPIRY_DAYS),
            )

    def decline(self, user: User):
        with transaction.atomic():
            invitation = type(self).objects.select_related('chat').get(pk=self.pk)
            project = None
            if invitation.chat.purpose == ChatPurposeChoice.RESEARCH:
                project = ResearchProject.objects.select_for_update().get(chat=invitation.chat)
            Chat.objects.select_for_update().get(pk=invitation.chat_id)
            invitation = type(self).objects.select_for_update().select_related('chat').get(pk=self.pk)
            if user.pk != invitation.invitee_id or user.space_id != invitation.chat.space_id:
                raise ChatErrors.SUBMISSION_INVITE_FORBIDDEN
            if invitation.status == SubmissionInviteStatusChoice.DECLINED:
                self.status = invitation.status
                return
            if not invitation.can_decline(user):
                raise ChatErrors.SUBMISSION_INVITE_CLOSED
            invitation.status = SubmissionInviteStatusChoice.DECLINED
            invitation.save(update_fields=['status', 'updated_at'])
            from Message.models import Message
            Message.record_submission_invite_response(invitation, user, 'declined')
            if project is not None:
                project.revision += 1
                project.save(update_fields=['revision', 'updated_at'])
            invitation.chat._emit_state_changed([user.pk, invitation.inviter_id])
            self.status = invitation.status

    def accept(self, user: User):
        now = timezone.now()
        with transaction.atomic():
            invitation = type(self).objects.select_related('chat', 'invitee').get(id=self.id)
            research = invitation.chat.purpose == ChatPurposeChoice.RESEARCH
            if research:
                project = ResearchProject.objects.select_for_update().get(chat=invitation.chat)
            Chat.objects.select_for_update().get(id=invitation.chat_id)
            invitation = type(self).objects.select_for_update().select_related('chat', 'invitee').get(id=self.id)
            if invitation.invitee_id != user.id:
                raise ChatErrors.SUBMISSION_INVITE_FORBIDDEN
            if research:
                if (invitation.chat.is_deleted or not user.space.research_enabled or user.space_id != invitation.chat.space_id
                        or project.status in ('completed', 'archived') or not invitation.chat.is_owner(invitation.inviter)):
                    raise ChatErrors.SUBMISSION_INVITE_CLOSED
                user.space.require_group_join_allowed(user)
            if invitation.status != SubmissionInviteStatusChoice.PENDING:
                raise ChatErrors.SUBMISSION_INVITE_CLOSED
            if invitation.expires_at <= now:
                invitation.status = SubmissionInviteStatusChoice.EXPIRED
                invitation.save(update_fields=['status', 'updated_at'])
                raise ChatErrors.SUBMISSION_INVITE_EXPIRED

            member = ChatMember.objects.select_for_update().filter(chat=invitation.chat, user=user).first()
            if member is not None and member.status == ChatMemberStatusChoice.ACTIVE:
                raise ChatErrors.SUBMISSION_ROLE_CONFLICT
            if member is None:
                member = ChatMember(chat=invitation.chat, user=user)
            member.role = ChatMemberRoleChoice.MEMBER
            member.submission_role = None if research else invitation.role
            member.status = ChatMemberStatusChoice.ACTIVE
            member.invited_by = invitation.inviter
            member.joined_at = invitation.chat.created_at
            member.left_at = None
            member.save()
            if research:
                project.revision += 1
                project.save(update_fields=['revision', 'updated_at'])
                from Chat.research_notifications import notify_research
                notify_research(project,user,'join',{})

            invitation.status = SubmissionInviteStatusChoice.ACCEPTED
            invitation.accepted_at = now
            invitation.save(update_fields=['status', 'accepted_at', 'updated_at'])
            from Message.models import Message
            Message.record_submission_invite_response(invitation, user, 'accepted')
            invitation.chat._emit_state_changed([user.id, invitation.inviter_id])
            self.status = invitation.status
            self.accepted_at = invitation.accepted_at
            return member


class Submission(models.Model):
    chat = models.OneToOneField(Chat, on_delete=models.CASCADE, related_name='submission_record')
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name='authored_submissions')
    recipient = models.ForeignKey(User, on_delete=models.PROTECT, related_name='received_submissions')
    client_draft_id = models.CharField(max_length=64, unique=True)
    status = models.IntegerField(choices=SubmissionStatusChoice.to_choices(), default=SubmissionStatusChoice.DRAFT, db_index=True)
    current_round = models.PositiveIntegerField(default=1)
    submitted_at = models.DateTimeField(null=True, blank=True)
    published_statement = models.ForeignKey('Square.Statement', on_delete=models.SET_NULL, null=True, blank=True, related_name='source_submissions')
    created_at = models.DateTimeField(auto_now_add=True)

    STATUS_NAMES = {
        SubmissionStatusChoice.DRAFT: 'draft',
        SubmissionStatusChoice.REVIEW: 'review',
        SubmissionStatusChoice.REVISION: 'revision',
        SubmissionStatusChoice.TERMINATED: 'terminated',
        SubmissionStatusChoice.READY: 'ready',
        SubmissionStatusChoice.PUBLISHED: 'published',
        SubmissionStatusChoice.WITHDRAWN: 'withdrawn',
    }

    def jsonl(self, viewer=None):
        authors = []
        reviewers = []
        members = ChatMember.objects.filter(
            chat=self.chat,
            status=ChatMemberStatusChoice.ACTIVE,
            user__is_deleted=False,
            submission_role__isnull=False,
        ).select_related('user').order_by('joined_at', 'created_at', 'id')
        for member in members:
            if member.submission_role == SubmissionMemberRoleChoice.AUTHOR:
                authors.append(member.user)
            elif member.submission_role == SubmissionMemberRoleChoice.REVIEWER:
                reviewers.append(member.user)
        return dict(
            author=self.author.tiny_json(),
            recipient=self.recipient.tiny_json(),
            authors=[user.tiny_json() for user in authors] or [self.author.tiny_json()],
            reviewers=[user.tiny_json() for user in reviewers] or [self.recipient.tiny_json()],
            status=self.STATUS_NAMES[self.status],
            submitted_at=self.submitted_at.timestamp() if self.submitted_at else None,
            published_statement_id=self.published_statement_id,
            current_round=self.current_round,
            action_required=self.action_required_for(viewer) if viewer else False,
        )

    def member_users(self, submission_role: int):
        return [
            member.user
            for member in ChatMember.objects.filter(
                chat=self.chat,
                submission_role=submission_role,
                status=ChatMemberStatusChoice.ACTIVE,
                user__is_deleted=False,
            ).select_related('user').order_by('joined_at', 'created_at', 'id')
        ]

    def role_for(self, user: User):
        member = ChatMember.objects.filter(
            chat=self.chat,
            user=user,
            status=ChatMemberStatusChoice.ACTIVE,
        ).only('submission_role').first()
        if member is not None:
            role = member.submission_role_name
            if role:
                return role
        # Keep legacy rows usable during rolling deployments and before migration.
        if user.id == self.author_id:
            return 'author'
        if user.id == self.recipient_id:
            return 'reviewer'
        return 'member'

    def can_send(self, user: User):
        role = self.role_for(user)
        return (
            role == 'author' and self.status in (SubmissionStatusChoice.DRAFT, SubmissionStatusChoice.REVISION)
        ) or (
            role == 'reviewer' and self.status == SubmissionStatusChoice.REVIEW
        )

    def action_required_for(self, user: User):
        role = self.role_for(user)
        return bool(
            (role == 'author' and self.status == SubmissionStatusChoice.REVISION)
            or (role == 'reviewer' and self.status == SubmissionStatusChoice.REVIEW)
        )

    def release_current_round(self):
        from Message.models import Message, MessageEvent

        messages = list(Message.objects.filter(
            chat=self.chat,
            submission_round=self.current_round,
            submission_visible_at__isnull=True,
            is_deleted=False,
        ))
        if not messages:
            return []
        released_at = timezone.now()
        Message.objects.filter(id__in=[message.id for message in messages]).update(submission_visible_at=released_at)
        for message in messages:
            message.submission_visible_at = released_at
            MessageEvent.record_released(message)
        return messages

    def require_send_allowed(self, user: User):
        if not self.can_send(user):
            raise ChatErrors.SUBMISSION_SEND_FORBIDDEN

    def submit(self, user: User):
        if user.id != self.author_id or self.status not in (SubmissionStatusChoice.DRAFT, SubmissionStatusChoice.REVISION):
            raise ChatErrors.SUBMISSION_TRANSITION_FORBIDDEN
        from Message.models import Message, MessageTypeChoice
        if not Message.objects.filter(chat=self.chat, is_deleted=False).exclude(type=MessageTypeChoice.SYSTEM).exists():
            raise ChatErrors.SUBMISSION_EMPTY
        with transaction.atomic():
            self.release_current_round()
            self.current_round += 1
            self.status = SubmissionStatusChoice.REVIEW
            self.submitted_at = timezone.now()
            self.save(update_fields=['status', 'submitted_at', 'current_round'])
            from Message.models import Message
            official = self.chat.space.ensure_official_user()
            for reviewer in self.member_users(SubmissionMemberRoleChoice.REVIEWER):
                if reviewer.id == official.id:
                    continue
                Message.create_official_notice(
                    reviewer,
                    official,
                    'submission_submitted',
                    submission_title=self.chat.title,
                    submission_chat_id=self.chat_id,
                    submitted_by=user.name,
                )
            self.chat._emit_state_changed()
        return self

    def review(self, user: User, action: str):
        if self.role_for(user) != 'reviewer' or self.status != SubmissionStatusChoice.REVIEW:
            raise ChatErrors.SUBMISSION_TRANSITION_FORBIDDEN
        next_status = {
            'revision': SubmissionStatusChoice.REVISION,
            'terminate': SubmissionStatusChoice.TERMINATED,
            'ready': SubmissionStatusChoice.READY,
        }.get(action)
        if next_status is None:
            raise ChatErrors.SUBMISSION_TRANSITION_FORBIDDEN
        from Message.models import Message
        with transaction.atomic():
            self.release_current_round()
            self.current_round += 1
            self.status = next_status
            self.save(update_fields=['status', 'current_round'])
            official = self.chat.space.ensure_official_user()
            for author in self.member_users(SubmissionMemberRoleChoice.AUTHOR):
                if author.id == official.id:
                    continue
                Message.create_official_notice(
                    author,
                    user,
                    f'submission_{action}',
                    submission_title=self.chat.title,
                    submission_chat_id=self.chat_id,
                )
            self.chat._emit_state_changed()
        return self

    def withdraw(self, user: User):
        if user.id != self.author_id or self.status not in (
            SubmissionStatusChoice.DRAFT,
            SubmissionStatusChoice.REVIEW,
            SubmissionStatusChoice.REVISION,
            SubmissionStatusChoice.READY,
        ):
            raise ChatErrors.SUBMISSION_TRANSITION_FORBIDDEN
        self.status = SubmissionStatusChoice.WITHDRAWN
        self.save(update_fields=['status'])
        self.chat._emit_state_changed()
        return self


class ChatReadState(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, db_index=True)
    last_read_at = models.DateTimeField(null=True, blank=True)
    last_read_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('chat', 'user')

    @classmethod
    @transaction.atomic
    def mark_read(cls, chat: Chat, user: User, through=None):
        from Message.models import Message
        from User.models import UserStateEvent, UserStateEventKindChoice
        # Older clients and explicit "mark all" actions have no message cursor.
        at = timezone.now()
        if through is not None:
            if not isinstance(through, int) or not 0 < through < 2**63:
                raise ChatErrors.FORBIDDEN
            message = Message.visible_for_user(chat, user).filter(pk=through).only(
                'created_at', 'submission_visible_at').first()
            if not message:
                raise ChatErrors.FORBIDDEN
            at = message.submission_visible_at or message.created_at
        state, _ = cls.objects.select_for_update().get_or_create(chat=chat, user=user)
        if state.covers(at, through):
            return state
        state.last_read_at = at
        state.last_read_message_id = through
        state.save(update_fields=['last_read_at', 'last_read_message_id', 'updated_at'])
        UserStateEvent.emit(user, UserStateEventKindChoice.CHAT_READ, chat.pk)
        return state

    def covers(self, at, message_id):
        return self.last_read_at is not None and (
            self.last_read_at > at or (self.last_read_at == at and (
                self.last_read_message_id is None or
                (message_id is not None and self.last_read_message_id >= message_id))))

    def snapshot(self, chat, user):
        return dict(chat_id=chat.pk, last_read_at=self.last_read_at.timestamp() if self.last_read_at else None,
                    last_read_message_id=self.last_read_message_id, unread_count=self.unread_count(chat, user, self),
                    has_unread_mention=chat.group and self.has_unread_mention(chat, user, self))

    @classmethod
    def _unread(cls, chat, user, state=None):
        from Message.models import Message
        state = state or cls.objects.filter(chat=chat, user=user).first()
        rows = Message.visible_for_user(chat, user).exclude(user=user)
        if not state or state.last_read_at is None:
            return rows
        rows = rows.alias(read_order=Coalesce('submission_visible_at', 'created_at')) if chat.submission else rows
        column = 'read_order' if chat.submission else 'created_at'
        after = Q(**{column + '__gt': state.last_read_at})
        if state.last_read_message_id:
            after |= Q(**{column: state.last_read_at}, pk__gt=state.last_read_message_id)
        return rows.filter(after)

    @classmethod
    def get_last_read_at(cls, chat: Chat, user: User):
        state = cls.objects.filter(chat=chat, user=user).first()
        return state.last_read_at if state else None

    @classmethod
    def unread_count(cls, chat: Chat, user: User, state=None):
        from Message.models import Message
        return Message.chat_activity(cls._unread(chat, user, state)).count()

    @classmethod
    def has_unread_mention(cls, chat: Chat, user: User, state=None):
        visible_message_ids = cls._unread(chat, user, state).values_list('id', flat=True)
        mentions = ChatMessageMention.objects.filter(
            chat=chat,
            user=user,
            message_id__in=visible_message_ids,
        )
        return mentions.exists()


class ScheduledMessage(models.Model):
    # Reservations have no message ID or read cursor until delivery.
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    delivery_id = models.UUIDField(default=uuid.uuid4, editable=False)
    message_type = models.PositiveSmallIntegerField(default=0, db_default=0)
    media_resource = models.ForeignKey('Message.MediaResource', related_name='reservations', on_delete=models.PROTECT, null=True)
    sticker = models.ForeignKey('Sticker.StickerAsset', related_name='reservations', on_delete=models.PROTECT, null=True)
    reply_options = models.JSONField(null=True)
    content = models.TextField()
    visibility = models.CharField(max_length=10, default='private')
    scheduled_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=10, default='pending')
    version = models.PositiveIntegerField(default=1)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'request_id'], name='scheduled_unique_request'),
        ]
        indexes = [
            models.Index(fields=['status', 'next_attempt_at', 'id'], name='scheduled_due'),
            models.Index(fields=['user', 'created_at'], name='scheduled_year'),
            models.Index(fields=['chat', 'status', 'scheduled_at'], name='scheduled_queue'),
        ]


class ChatUserPreference(models.Model):
    hide_scheduled_messages = models.BooleanField(default=False, db_default=False)
    folder = models.CharField(max_length=24, blank=True, default='')
    priority = models.BooleanField(default=False)
    archived = models.BooleanField(default=False)
    snoozed_until = models.DateTimeField(null=True, blank=True)

    def organizer(self):
        return dict(folder=self.folder, priority=self.priority, archived=self.archived,
                    snoozed_until=int(self.snoozed_until.timestamp()) if self.snoozed_until else 0)

    @classmethod
    def silenced(cls):
        return cls.objects.filter(Q(notifications_muted=True) | Q(snoozed_until__gt=timezone.now()))

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='user_preferences', db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_preferences', db_index=True)
    pinned = models.BooleanField(default=False)
    online_reminder_enabled = models.BooleanField(default=False)
    statement_reminder_enabled = models.BooleanField(default=False)
    notifications_muted = models.BooleanField(default=False)
    unread_badge_muted = models.BooleanField(default=False)
    use_personal_background = models.BooleanField(default=False)
    weather_city = models.JSONField(default=dict, blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('chat', 'user')

    @classmethod
    def ensure(cls, chat: Chat, user: User):
        preference, _created = cls.objects.get_or_create(chat=chat, user=user)
        return preference

    @classmethod
    def update(cls, chat: Chat, user: User, pinned=None, online_reminder_enabled=None, statement_reminder_enabled=None, notifications_muted=None, unread_badge_muted=None, use_personal_background=None):
        preference = cls.ensure(chat, user)
        updates = []
        if pinned is not None:
            preference.pinned = bool(pinned)
            updates.append('pinned')
        if online_reminder_enabled is not None:
            if chat.group and bool(online_reminder_enabled):
                raise ChatErrors.NOT_DIRECT_CHAT(chat=chat.id)
            preference.online_reminder_enabled = bool(online_reminder_enabled)
            updates.append('online_reminder_enabled')
        if statement_reminder_enabled is not None:
            if chat.group and bool(statement_reminder_enabled):
                raise ChatErrors.NOT_DIRECT_CHAT(chat=chat.id)
            preference.statement_reminder_enabled = bool(statement_reminder_enabled)
            updates.append('statement_reminder_enabled')
        if notifications_muted is not None:
            if not chat.group and bool(notifications_muted):
                raise ChatErrors.NOT_GROUP_CHAT(chat=chat.id)
            preference.notifications_muted = bool(notifications_muted)
            updates.append('notifications_muted')
        if unread_badge_muted is not None:
            if not chat.group and bool(unread_badge_muted):
                raise ChatErrors.NOT_GROUP_CHAT(chat=chat.id)
            if bool(unread_badge_muted) and not preference.notifications_muted:
                preference.notifications_muted = True
                updates.append('notifications_muted')
            preference.unread_badge_muted = bool(unread_badge_muted)
            updates.append('unread_badge_muted')
        if notifications_muted is not None and not bool(notifications_muted) and preference.unread_badge_muted:
            preference.unread_badge_muted = False
            updates.append('unread_badge_muted')
        if use_personal_background is not None:
            if not chat.group or chat.submission:
                raise ChatErrors.NOT_GROUP_CHAT(chat=chat.id)
            preference.use_personal_background = bool(use_personal_background)
            updates.append('use_personal_background')
        if updates:
            preference.save(update_fields=[*dict.fromkeys(updates), 'updated_at'])
        return preference

    def json(self):
        return self.dictify('pinned', 'online_reminder_enabled', 'statement_reminder_enabled', 'notifications_muted', 'unread_badge_muted', 'use_personal_background')

    @classmethod
    def emit_peer_statement_events(cls, statement):
        from User.models import NotificationEvent

        preferences = cls.objects.filter(
            statement_reminder_enabled=True,
            chat__chat_type=ChatTypeChoice.DIRECT,
            chat__is_deleted=False,
            chat__chat_members__user=statement.user,
            chat__chat_members__status=ChatMemberStatusChoice.ACTIVE,
            user__is_deleted=False,
        ).select_related('chat', 'user').distinct()
        for preference in preferences:
            if preference.user_id == statement.user_id or not preference.chat.has_active_member(preference.user):
                continue
            NotificationEvent.emit_system_event(
                user=preference.user,
                actor=statement.user,
                payload=dict(kind='friend_statement', statement_id=statement.id),
            )

    @classmethod
    def emit_peer_online_events(cls, peer: User):
        from User.models import NotificationEvent

        preferences = cls.objects.filter(
            online_reminder_enabled=True,
            chat__chat_type=ChatTypeChoice.DIRECT,
            chat__is_deleted=False,
            chat__chat_members__user=peer,
            chat__chat_members__status=ChatMemberStatusChoice.ACTIVE,
            user__is_deleted=False,
        ).select_related('chat', 'user').distinct()
        events = []
        for preference in preferences:
            if preference.user_id == peer.id or not preference.chat.has_active_member(preference.user):
                continue
            event = NotificationEvent.emit_system_event(
                user=preference.user,
                actor=peer,
                payload=dict(kind='peer_online', chat_id=preference.chat_id),
            )
            events.append(event)
        return events


class ChatMessageMention(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='message_mentions', db_index=True)
    message = models.ForeignKey('Message.Message', on_delete=models.CASCADE, related_name='chat_mentions')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_mentions', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['message', 'user'], name='unique_message_mention_user'),
        ]

    @classmethod
    def record(cls, message, user_ids):
        if not message.chat.group or not user_ids:
            return []
        active_user_ids = set(ChatMember.objects.filter(
            chat=message.chat,
            status=ChatMemberStatusChoice.ACTIVE,
            user_id__in=set(user_ids),
        ).exclude(user_id=message.user_id).values_list('user_id', flat=True))
        return cls.objects.bulk_create([
            cls(chat=message.chat, message=message, user_id=user_id)
            for user_id in active_user_ids
        ], ignore_conflicts=True)


class ChatBlockedWord(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='blocked_words')
    # NULL means a group-wide rule; direct-chat rules belong to one participant.
    owner = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='direct_chat_blocked_words')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_chat_blocked_words')
    word = models.CharField(max_length=80)
    normalized = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['chat', 'owner'])]


class ChatBlockedWordRequest(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='blocked_word_requests')
    applicant = models.ForeignKey(User, on_delete=models.CASCADE, related_name='blocked_word_requests')
    word = models.CharField(max_length=80)
    normalized = models.CharField(max_length=80)
    status = models.CharField(max_length=12, default='pending')
    message = models.OneToOneField('Message.Message', on_delete=models.SET_NULL, null=True, blank=True, related_name='blocked_word_request')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['chat', 'status'])]


class ResearchProject(models.Model):
    chat = models.OneToOneField(Chat, on_delete=models.CASCADE, related_name='research_project')
    description = models.TextField(blank=True)
    start = models.DateField()
    end = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=16, default='active')
    revision = models.PositiveIntegerField(default=1)
    tasks = models.JSONField(default=list)
    workflow = models.JSONField(default=dict)
    calendar_policies = models.JSONField(default=dict)
    calendar_displays = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)


class ResearchEvidence(models.Model):
    project = models.ForeignKey(ResearchProject, on_delete=models.CASCADE, related_name='evidence')
    reimbursement_id = models.CharField(max_length=64)
    media = models.ForeignKey('Message.MediaResource', on_delete=models.PROTECT, related_name='research_evidence')


class ResearchResource(models.Model):
    project = models.ForeignKey(ResearchProject, on_delete=models.CASCADE, related_name='resources')
    task_id = models.CharField(max_length=64, blank=True, default='')
    parent = models.ForeignKey('self', on_delete=models.RESTRICT, null=True, blank=True, related_name='children')
    creator = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    kind = models.CharField(max_length=8)
    name = models.CharField(max_length=180)
    url = models.URLField(max_length=2048, blank=True)
    media = models.ForeignKey('Message.MediaResource', on_delete=models.PROTECT, null=True, blank=True, related_name='research_resources')
    created_at = models.DateTimeField(auto_now_add=True)


class ResearchCalendarPreference(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='research_calendar_preference')
    default_busy = models.BooleanField(default=True)
    overrides = models.JSONField(default=dict)
    binding_subject = models.CharField(max_length=128, blank=True)


class ResearchMeeting(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(ResearchProject,on_delete=models.CASCADE,related_name='meetings')
    creator = models.ForeignKey(User,on_delete=models.CASCADE,related_name='+')
    payload = models.JSONField()
    status = models.CharField(max_length=16,default='pending')
    invitation_id = models.UUIDField(null=True,blank=True)
    lease_until = models.DateTimeField(null=True,blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
