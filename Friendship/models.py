import time

import jwt
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from smartdjango import models, Choice

from Friendship.validators import FriendshipValidator, FriendshipErrors
from User.models import User
from utils.global_settings import Globals


class FriendshipStatusChoice(Choice):
    PENDING = 0
    ACCEPTED = 1
    REJECTED = 2
    DELETED = 3


class SavedReference(models.Model):
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    source = models.CharField(max_length=12)
    original = models.PositiveBigIntegerField()
    note = models.CharField(max_length=500, blank=True, default='')
    tags = models.JSONField(default=list)
    excerpt = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('owner','source','original')


class PrivateContact(models.Model):
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    friendship = models.ForeignKey('Friendship', on_delete=models.CASCADE)
    note = models.CharField(max_length=300,blank=True,default='')
    tags = models.JSONField(default=list)

    class Meta:
        unique_together = ('owner','friendship')


class SharedMemory(models.Model):
    friendship = models.ForeignKey('Friendship', on_delete=models.CASCADE)
    author = models.ForeignKey(User, on_delete=models.CASCADE)
    kind = models.CharField(max_length=16)
    title = models.CharField(max_length=100)
    day = models.DateField(null=True)
    done = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class Friendship(models.Model):
    validators = FriendshipValidator
    vldt = FriendshipValidator
    INVITE_TOKEN_EXPIRE_SECONDS = 7 * 24 * 60 * 60
    INVITE_TOKEN_ALGORITHM = 'HS256'
    SOURCE_DIRECT = 'direct'
    SOURCE_QR = 'qr'
    SOURCE_SQUARE = 'square'
    SOURCE_SEARCH = 'search'
    SOURCES = {SOURCE_DIRECT, SOURCE_QR, SOURCE_SQUARE, SOURCE_SEARCH}

    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='friendships', db_index=True)
    user_low = models.ForeignKey(User, on_delete=models.CASCADE, related_name='friendships_as_low')
    user_high = models.ForeignKey(User, on_delete=models.CASCADE, related_name='friendships_as_high')
    requested_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='requested_friendships',
    )
    status = models.IntegerField(
        choices=FriendshipStatusChoice.to_choices(),
        default=FriendshipStatusChoice.PENDING,
        db_index=True,
    )
    source = models.CharField(max_length=16, default='', blank=True)
    is_system_locked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['space', 'user_low', 'user_high'], name='unique_friendship_pair'),
        ]

    @classmethod
    def index(cls, friendship_id):
        try:
            return cls.objects.get(id=friendship_id)
        except cls.DoesNotExist:
            raise FriendshipErrors.NOT_EXISTS(attr='id', value=friendship_id)

    @classmethod
    def _pair(cls, user_a: User, user_b: User):
        if user_a.id == user_b.id:
            raise FriendshipErrors.INVALID_TARGET
        if user_a.space_id != user_b.space_id:
            raise FriendshipErrors.UNALIGNED_SPACE
        if user_a.id < user_b.id:
            return user_a.space, user_a, user_b
        return user_a.space, user_b, user_a

    @classmethod
    def between(cls, user_a: User, user_b: User):
        space, user_low, user_high = cls._pair(user_a, user_b)
        return cls.objects.filter(space=space, user_low=user_low, user_high=user_high).first()

    @classmethod
    def _invite_secret_key(cls):
        key = getattr(Globals, 'SECRET_KEY', None)
        key = (str(key).strip() if key is not None else '')
        if not key:
            raise FriendshipErrors.INVITE_TOKEN_SECRET_MISSING
        return key

    @classmethod
    def issue_invite_token(cls, inviter: User, permanent: bool = False):
        inviter.require_capability('contacts.qr')

        now = int(time.time())
        payload = dict(
            space=inviter.space_id,
            user=inviter.id,
            permanent=1 if permanent else 0,
        )
        if not permanent:
            payload['expire'] = now + cls.INVITE_TOKEN_EXPIRE_SECONDS
        token = jwt.encode(
            payload,
            key=cls._invite_secret_key(),
            algorithm=cls.INVITE_TOKEN_ALGORITHM,
        )
        if isinstance(token, bytes):
            token = token.decode()
        return dict(token=token, expire=payload.get('expire'), permanent=bool(payload['permanent']))

    @classmethod
    def _decode_invite_token(cls, token: str):
        token = (token or '').strip()
        if not token:
            raise FriendshipErrors.INVITE_TOKEN_INVALID
        try:
            payload = jwt.decode(
                token,
                key=cls._invite_secret_key(),
                algorithms=[cls.INVITE_TOKEN_ALGORITHM],
                options={'verify_exp': False},
            )
        except jwt.PyJWTError:
            raise FriendshipErrors.INVITE_TOKEN_INVALID

        try:
            space_id = int(payload.get('space'))
            inviter_id = int(payload.get('user'))
            permanent = 1 if int(payload.get('permanent') or 0) else 0
        except (TypeError, ValueError):
            raise FriendshipErrors.INVITE_TOKEN_INVALID

        expire = payload.get('expire')
        if permanent:
            expire = None
        else:
            try:
                expire = int(expire)
            except (TypeError, ValueError):
                raise FriendshipErrors.INVITE_TOKEN_INVALID

            if expire < int(time.time()):
                raise FriendshipErrors.INVITE_TOKEN_EXPIRED

        return dict(space=space_id, user=inviter_id, expire=expire, permanent=bool(permanent))

    @classmethod
    def preview_invite_token(cls, token: str):
        payload = cls._decode_invite_token(token)
        inviter = User.index(payload['user'])
        if inviter.space_id != payload['space']:
            raise FriendshipErrors.INVITE_TOKEN_SPACE_MISMATCH
        return dict(
            inviter=inviter,
            space=inviter.space,
            expire=payload['expire'],
            permanent=payload['permanent'],
        )

    @classmethod
    def redeem_invite_token(cls, token: str, requester: User):
        payload = cls.preview_invite_token(token)
        if payload['space'].id != requester.space_id:
            raise FriendshipErrors.INVITE_TOKEN_SPACE_MISMATCH
        inviter = payload['inviter']
        return cls.create(from_user=requester, to_user=inviter, source=cls.SOURCE_QR)

    def _is_participant(self, user: User):
        return user.id in (self.user_low_id, self.user_high_id)

    def _request_target(self):
        if self.requested_by_id is None:
            return self.user_low
        if self.requested_by_id == self.user_low_id:
            return self.user_high
        return self.user_low

    def _emit_state_changes(self, *, chats=False, friends=False, requests=False):
        from User.models import UserStateEvent, UserStateEventKindChoice

        users = [self.user_low_id, self.user_high_id]
        if chats:
            UserStateEvent.emit_many(users, UserStateEventKindChoice.CHATS_CHANGED, self.id)
        if friends:
            UserStateEvent.emit_many(users, UserStateEventKindChoice.FRIENDS_CHANGED, self.id)
        if requests:
            UserStateEvent.emit_many(users, UserStateEventKindChoice.FRIEND_REQUESTS_CHANGED, self.id)

    @classmethod
    def ensure_locked_friendship(cls, user_a: User, user_b: User):
        space, user_low, user_high = cls._pair(user_a, user_b)
        item, created = cls.objects.get_or_create(
            space=space,
            user_low=user_low,
            user_high=user_high,
            defaults=dict(
                requested_by=user_low,
                status=FriendshipStatusChoice.ACCEPTED,
                is_system_locked=True,
                responded_at=timezone.now(),
            ),
        )
        if not created and (
            item.status != FriendshipStatusChoice.ACCEPTED
            or not item.is_system_locked
        ):
            item.status = FriendshipStatusChoice.ACCEPTED
            item.is_system_locked = True
            item.responded_at = item.responded_at or timezone.now()
            item.save(update_fields=['status', 'is_system_locked', 'responded_at', 'updated_at'])
        return item

    @classmethod
    def create(cls, from_user: User, to_user: User, source: str = SOURCE_DIRECT, bypass_capability=False):
        from Space.models import SpaceOperator
        auto_accept = SpaceOperator.objects.filter(space=from_user.space, user=to_user, user__is_deleted=False).exists()
        source = source if source in cls.SOURCES else cls.SOURCE_DIRECT
        if not bypass_capability and not auto_accept:
            from_user.require_capability(
                'contacts.friend_request',
                context={'qr_invite': source == cls.SOURCE_QR},
            )
        space, user_low, user_high = cls._pair(from_user, to_user)
        item = cls.objects.filter(space=space, user_low=user_low, user_high=user_high).first()

        if item is None:
            item = cls.objects.create(
                space=space,
                user_low=user_low,
                user_high=user_high,
                requested_by=from_user,
                status=FriendshipStatusChoice.PENDING,
                source=source,
            )
        else:
            if item.status == FriendshipStatusChoice.ACCEPTED:
                raise FriendshipErrors.ALREADY_FRIENDS
            if item.status == FriendshipStatusChoice.PENDING:
                if auto_accept:
                    return item.accept(item._request_target())
                raise FriendshipErrors.REQUEST_EXISTS
            item.requested_by = from_user
            item.status = FriendshipStatusChoice.PENDING
            item.responded_at = None
            item.source = source
            item.save(update_fields=['requested_by', 'status', 'source', 'responded_at', 'updated_at'])

        if auto_accept:
            return item.accept(to_user)

        from User.models import NotificationEvent
        NotificationEvent.emit_system_event(
            user=to_user,
            actor=from_user,
            payload=dict(
                kind='friend_request',
                request_id=item.id,
                from_user=from_user.tiny_json(),
            ),
        )
        item._emit_state_changes(requests=True)
        return item

    def accept(self, user: User):
        if not self._is_participant(user):
            raise FriendshipErrors.REQUEST_FORBIDDEN
        if self.status != FriendshipStatusChoice.PENDING:
            raise FriendshipErrors.REQUEST_CLOSED
        if self.requested_by_id == user.id:
            raise FriendshipErrors.REQUEST_FORBIDDEN

        with transaction.atomic():
            self.status = FriendshipStatusChoice.ACCEPTED
            self.responded_at = timezone.now()
            self.save(update_fields=['status', 'responded_at', 'updated_at'])

            from User.models import NotificationEvent
            if self.requested_by_id:
                NotificationEvent.emit_system_event(
                    user=self.requested_by,
                    actor=user,
                    payload=dict(
                        kind='friend_request_accepted',
                        request_id=self.id,
                        by_user=user.tiny_json(),
                    ),
                )
            self._send_accept_welcome_message(responder=user)
            if self.source == 'qr':
                inviter = self._request_target()
                if inviter and inviter.verified:
                    month = timezone.localdate().strftime('%Y-%m')
                    awarded_count = inviter.growth_events.filter(
                        event_key__startswith=f'social:qr_friend:{month}:',
                        points__gt=0,
                    ).count()
                    if awarded_count < 2:
                        inviter.award_growth(f'social:qr_friend:{month}:{awarded_count + 1}')
            self._emit_state_changes(chats=True, friends=True, requests=True)
        return self

    def _send_accept_welcome_message(self, responder: User):
        requester = self.requested_by
        if requester is None or requester.is_deleted:
            return None
        return self.send_welcome_message(sender=responder, receiver=requester, event_key=f'friendship:{self.id}')

    @classmethod
    def send_welcome_message(cls, sender: User, receiver: User, event_key=None):
        if sender is None or receiver is None:
            return None
        if sender.is_deleted or receiver.is_deleted:
            return None
        from Chat.models import Chat
        from Message.models import WelcomeMessageTemplate
        from User.models import NotificationEvent

        chat = Chat.get_or_create_direct(sender, receiver)
        messages = WelcomeMessageTemplate.materialize_for(
            sender, chat, event_key=event_key,
        )
        for message in messages:
            NotificationEvent.emit_message_notifications(message, actor=sender)
        return messages[-1] if messages else None

    def reject(self, user: User):
        if not self._is_participant(user):
            raise FriendshipErrors.REQUEST_FORBIDDEN
        if self.status != FriendshipStatusChoice.PENDING:
            raise FriendshipErrors.REQUEST_CLOSED
        if self.requested_by_id == user.id:
            raise FriendshipErrors.REQUEST_FORBIDDEN

        self.status = FriendshipStatusChoice.REJECTED
        self.responded_at = timezone.now()
        self.save(update_fields=['status', 'responded_at', 'updated_at'])
        self._emit_state_changes(requests=True)
        return self

    def remove(self, user: User):
        if not self._is_participant(user):
            raise FriendshipErrors.REQUEST_FORBIDDEN
        if self.is_system_locked:
            raise FriendshipErrors.LOCKED_FORBIDDEN
        if self.status == FriendshipStatusChoice.PENDING:
            if self.requested_by_id != user.id:
                raise FriendshipErrors.REQUEST_FORBIDDEN
            self.status = FriendshipStatusChoice.DELETED
            self.responded_at = timezone.now()
            self.save(update_fields=['status', 'responded_at', 'updated_at'])
            self._emit_state_changes(requests=True)
            return self
        if self.status != FriendshipStatusChoice.ACCEPTED:
            raise FriendshipErrors.NOT_FRIENDS

        from Chat.calendar_policy import revoke_friend_displays
        with transaction.atomic():
            revoke_friend_displays(self.user_low, self.user_high)
            self.status = FriendshipStatusChoice.DELETED
            self.responded_at = timezone.now()
            self.save(update_fields=['status', 'responded_at', 'updated_at'])
            self._emit_state_changes(chats=True, friends=True)
        return self

    @classmethod
    def friends_of(cls, user: User):
        relations = cls.objects.filter(
            space=user.space,
            status=FriendshipStatusChoice.ACCEPTED,
        ).filter(Q(user_low=user) | Q(user_high=user))
        friends = []
        for relation in relations.select_related('user_low', 'user_high').prefetch_related(
            'user_low__resource_inventory', 'user_high__resource_inventory',
        ):
            friend = relation.user_high if relation.user_low_id == user.id else relation.user_low
            if not friend.is_deleted:
                friends.append(friend)
        friends.sort(
            key=lambda x: (
                1 if not (x.name_pinyin or '').strip() else 0,
                (x.name_pinyin or '').strip(),
                x.lower_name,
                x.id,
            )
        )
        return friends

    @classmethod
    def accepted_relations_of(cls, user: User):
        # System-locked contacts (including a space's official account) are
        # accepted friends. The lock prevents removal, not communication.
        return cls.objects.filter(
            space_id=user.space_id,
            status=FriendshipStatusChoice.ACCEPTED,
            user_low__is_deleted=False, user_high__is_deleted=False,
        ).filter(Q(user_low=user) | Q(user_high=user))

    @classmethod
    def friend_relations_of(cls, user: User):
        relations = cls.accepted_relations_of(user)
        rows = []
        for relation in relations.select_related('user_low', 'user_high'):
            friend = relation.user_high if relation.user_low_id == user.id else relation.user_low
            rows.append((friend, relation))

        rows.sort(
            key=lambda item: (
                1 if not (item[0].name_pinyin or '').strip() else 0,
                (item[0].name_pinyin or '').strip(),
                item[0].lower_name,
                item[0].id,
            )
        )
        return rows

    @classmethod
    def pending_incoming(cls, user: User):
        rows = cls.objects.filter(
            space=user.space,
            status=FriendshipStatusChoice.PENDING,
        ).filter(
            (Q(user_low=user) | Q(user_high=user)) &
            ~Q(requested_by=user)
        ).order_by('-updated_at')
        return list(rows.select_related('user_low', 'user_high', 'requested_by')[:100])

    @classmethod
    def pending_outgoing(cls, user: User):
        rows = cls.objects.filter(
            space=user.space,
            status=FriendshipStatusChoice.PENDING,
            requested_by=user,
        ).order_by('-updated_at')
        return list(rows.select_related('user_low', 'user_high', 'requested_by')[:100])

    @classmethod
    def request_history_incoming(cls, user: User):
        rows = cls.objects.filter(
            space=user.space,
            is_system_locked=False,
        ).filter(
            (Q(user_low=user) | Q(user_high=user))
            & ~Q(requested_by=user)
        ).order_by('-updated_at', '-id')
        return list(rows.select_related('user_low', 'user_high', 'requested_by')[:200])

    @classmethod
    def request_history_outgoing(cls, user: User):
        rows = cls.objects.filter(
            space=user.space,
            requested_by=user,
            is_system_locked=False,
        ).filter(
            Q(user_low=user) | Q(user_high=user)
        ).order_by('-updated_at', '-id')
        return list(rows.select_related('user_low', 'user_high', 'requested_by')[:200])

    def _dictify_created_at(self):
        return self.created_at.timestamp()

    def _dictify_updated_at(self):
        return self.updated_at.timestamp()

    def _dictify_responded_at(self):
        if self.responded_at is None:
            return None
        return self.responded_at.timestamp()

    def _dictify_from_user(self):
        if self.requested_by_id is None:
            return self.user_low.tiny_json()
        return self.requested_by.tiny_json()

    def _dictify_to_user(self):
        return self._request_target().tiny_json()

    def json(self):
        return self.dictify(
            'id->request_id',
            'status',
            'is_system_locked',
            'source',
            'from_user',
            'to_user',
            'created_at',
            'updated_at',
            'responded_at',
        )
