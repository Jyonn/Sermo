import datetime
from uuid import UUID, uuid4
from typing import Optional, Callable

import jwt

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string, salted_hmac
from django.utils import translation
from django.utils.translation import gettext_lazy as _
from oba import Obj
from smartdjango import Error, Code, Validator, DictValidator, analyse
from smartdjango.analyse import get_request, Request as BaseRequest

from Chat.models import Chat
from Space.models import Space
from Sermo.settings import SECRET_KEY
from User.models import User, RefreshToken, WebPushSubscription
from User.validators import UserErrors


class Request(BaseRequest):
    json: Obj
    query: Obj
    argument: Obj
    data: Obj
    user: User
    login_id: UUID
    space: Space


@Error.register
class AuthErrors:
    EXPIRED = Error(_('Token expired'), code=Code.Unauthorized)
    FORMAT = Error(_('Incorrect format'), code=Code.BadRequest)
    REVOKED = Error(_('Token revoked'), code=Code.Unauthorized)


class Symbols:
    EXPIRE = 'expire'
    TIME = 'time'
    TYPE = 'type'
    JTI = 'jti'
    ALGORITHM = 'HS256'
    ACCESS = 'access'
    REFRESH = 'refresh'


ACCESS_EXPIRE_SECONDS = 15 * 60
REFRESH_EXPIRE_SECONDS = 30 * 24 * 60 * 60
REFRESH_RETRY_SECONDS = 120
SPACE_ACCESS_EXPIRE_SECONDS = 24 * 60 * 60
PLATFORM_ADMIN_ACCESS_EXPIRE_SECONDS = 8 * 60 * 60


def _encode_token(data: dict, expire_second: int, token_type: str, jti: Optional[str] = None, issued_at: Optional[float] = None):
    payload = dict(data)
    payload[Symbols.TIME] = datetime.datetime.now().timestamp() if issued_at is None else issued_at
    payload[Symbols.EXPIRE] = expire_second
    payload[Symbols.TYPE] = token_type
    if jti:
        payload[Symbols.JTI] = jti
    token = jwt.encode(payload, key=SECRET_KEY, algorithm=Symbols.ALGORITHM)
    if isinstance(token, bytes):
        token = token.decode()
    return token, payload


def decrypt(data_str: str, expected_type: Optional[str] = None):
    try:
        data = jwt.decode(data_str, key=SECRET_KEY, algorithms=Symbols.ALGORITHM)
    except jwt.DecodeError as err:
        raise AuthErrors.FORMAT(details=err)
    DictValidator().fields(
        Validator(Symbols.EXPIRE).bool(lambda x: isinstance(x, int), message=_('Invalid JWT expire')),
        Validator(Symbols.TIME).bool(lambda x: isinstance(x, float), message=_('Invalid JWT time')),
    ).clean(data)
    if datetime.datetime.now().timestamp() > data[Symbols.TIME] + data[Symbols.EXPIRE]:
        raise AuthErrors.EXPIRED
    if expected_type is not None:
        token_type = data.get(Symbols.TYPE)
        if token_type != expected_type:
            raise AuthErrors.FORMAT(details=_('Invalid token type'))
    return data


def _get_authorization_token(request):
    token = request.headers.get('Authorization')
    if not token:
        raise AuthErrors.FORMAT(details=_('Missing authorization header'))
    token = token.strip()
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    if not token:
        raise AuthErrors.FORMAT(details=_('Missing authorization header'))
    return token


def _require_user(func, checker: Optional[Callable[[User], bool]] = None):
    def wrapper(*args, **kwargs):
        request = get_request(*args)
        token = _get_authorization_token(request)
        data = decrypt(token, expected_type=Symbols.ACCESS)

        # Older access tokens have no device identity. Ask clients to perform
        # their normal refresh before accepting further authenticated requests.
        if not data.get('sid'):
            raise AuthErrors.EXPIRED
        request.login_id = UUID(data['sid'])
        user = User.objects.filter(
            pk=data['user_id'], is_deleted=False, deletion_due_at__isnull=True, refresh_tokens__login_id=request.login_id,
            refresh_tokens__revoked_at__isnull=True, refresh_tokens__expires_at__gt=timezone.now(),
        ).first()
        if user is None:
            raise AuthErrors.REVOKED
        request.user = user
        translation.activate(user.language)

        if checker is not None and not checker(user):
            raise AuthErrors.FORMAT(details=_('Invalid user role'))

        return func(*args, **kwargs)
    return wrapper


def require_user(func):
    return _require_user(func)


def require_space(func):
    def wrapper(*args, **kwargs):
        request = get_request(*args)
        token = _get_authorization_token(request)
        data = decrypt(token, expected_type='space_access')
        request.space = Space.index(data['space_id'])
        return func(*args, **kwargs)

    return wrapper


def require_platform_admin(func):
    def wrapper(*args, **kwargs):
        request = get_request(*args)
        token = _get_authorization_token(request)
        data = decrypt(token, expected_type='platform_admin_access')
        from PlatformAdmin.models import PlatformAdminSecurity
        if data.get('password_auth') != 1 or data.get('auth_epoch') != PlatformAdminSecurity.primary().auth_epoch:
            raise AuthErrors.REVOKED
        request.platform_admin_email = data['email']
        return func(*args, **kwargs)
    return wrapper


@transaction.atomic
def get_login_token(user: User, request=None, *, interactive=False, ip=None):
    # Only an authenticated sign-in can undo deletion. Token rotation and
    # credential changes never restore an account, even on another device.
    locked = User.objects.select_for_update().only('is_deleted', 'deletion_due_at').get(pk=user.pk)
    if locked.is_deleted or (locked.deletion_due_at and locked.deletion_due_at <= timezone.now()):
        raise UserErrors.USER_DELETED
    cancelled = locked.deletion_due_at is not None
    if cancelled:
        if not interactive or user.deletion_due_at != locked.deletion_due_at:
            raise AuthErrors.REVOKED
        locked.deletion_due_at = None
        locked.save(update_fields=['deletion_due_at'])
    if interactive:
        user.log_login(ip=ip)
    result = _session_payload(user, _issue_refresh_token(user, request=request))
    if cancelled:
        result['deletion_cancelled'] = True
    return result


def _session_payload(user: User, token: RefreshToken):
    access_token, access_payload = _encode_token(
        dict(user.jwt_json(), sid=str(token.login_id)),
        expire_second=ACCESS_EXPIRE_SECONDS,
        token_type=Symbols.ACCESS,
    )
    return dict(
        auth=access_token,
        refresh=_refresh_token_value(token),
        data={**access_payload, **user.dictify('avatar_type', 'avatar_uri', 'avatar_cache_key', 'avatar_frame_style')},
    )


def get_space_login_token(space):
    access_token, access_payload = _encode_token(
        dict(
            space_id=space.id,
            slug=space.slug,
            email=space.email,
        ),
        expire_second=SPACE_ACCESS_EXPIRE_SECONDS,
        token_type='space_access',
    )
    return dict(
        auth=access_token,
        data=access_payload,
    )


def get_platform_admin_token(email, auth_epoch=None):
    if auth_epoch is None:
        from PlatformAdmin.models import PlatformAdminSecurity
        auth_epoch = PlatformAdminSecurity.primary().auth_epoch
    access_token, access_payload = _encode_token(
        dict(email=email, password_auth=1, auth_epoch=auth_epoch),
        expire_second=PLATFORM_ADMIN_ACCESS_EXPIRE_SECONDS,
        token_type='platform_admin_access',
    )
    return dict(auth=access_token, data=access_payload)


def _refresh_token_value(token: RefreshToken):
    issued_at = (token.expires_at - datetime.timedelta(seconds=REFRESH_EXPIRE_SECONDS)).timestamp()
    refresh_token, _payload = _encode_token(
        {'user_id': token.user_id},
        expire_second=REFRESH_EXPIRE_SECONDS,
        token_type=Symbols.REFRESH,
        jti=token.jti,
        issued_at=issued_at,
    )
    return refresh_token


def _client_details(request):
    # Save coarse product labels only, never the raw agent, IP or device fingerprint.
    headers = getattr(request, 'headers', {})
    ua = headers.get('User-Agent', '').lower()
    platform = next((name for marker, name in (
        ('ipad', 'iPad'), ('iphone', 'iPhone'), ('android', 'Android'), ('windows', 'Windows'),
        ('macintosh', 'macOS'), ('mac os x', 'macOS'), ('linux', 'Linux'),
    ) if marker in ua), '')
    app = next((name for marker, name in (
        ('micromessenger', 'WeChat'), ('frienden/', 'Frienden'), ('okhttp', 'Android'),
        ('edg', 'Edge'), ('opr/', 'Opera'), ('fxios', 'Firefox'), ('firefox/', 'Firefox'),
        ('crios/', 'Chrome'), ('chrome/', 'Chrome'), ('safari/', 'Safari'),
    ) if marker in ua), '')
    origin = headers.get('Origin', '').lower()
    site = origin.split('://')[-1] if origin in WebPushSubscription.SUPPORTED_WEB_ORIGINS else ''
    return ' · '.join(dict.fromkeys(filter(None, (platform, app)))), site


def _issue_refresh_token(user: User, jti=None, previous=None, request=None):
    label, site = _client_details(request)
    return RefreshToken.objects.create(
        user=user,
        login_id=previous.login_id if previous and previous.login_id else uuid4(),
        login_at=(previous.login_at or previous.created_at) if previous else timezone.now(),
        client_label=label or (previous.client_label if previous else ''),
        login_site=site or (previous.login_site if previous else ''),
        jti=jti or get_random_string(32),
        expires_at=timezone.now() + datetime.timedelta(seconds=REFRESH_EXPIRE_SECONDS),
    )


def _renewal_successor_jti(jti, renewal_id):
    if renewal_id is None:
        return None
    return salted_hmac('frienden.refresh.renewal', f'{jti}:{renewal_id}', secret=SECRET_KEY, algorithm='sha256').hexdigest()


@transaction.atomic
def refresh_login_token(refresh_token: str, renewal_id=None, request=None):
    data = decrypt(refresh_token, expected_type=Symbols.REFRESH)
    jti = data.get(Symbols.JTI)
    if not jti:
        raise AuthErrors.FORMAT(details=_('Missing refresh token id'))
    # Removal and rotation must serialize on the same stable row, even when
    # the previous token has just been replaced by its successor.
    user = User.objects.select_for_update().filter(
        pk=data['user_id'], is_deleted=False, deletion_due_at__isnull=True,
    ).first()
    if user is None:
        raise AuthErrors.REVOKED
    tokens = RefreshToken.objects.select_for_update().filter(user=user)
    token = tokens.filter(jti=jti).first()
    if token is None:
        raise AuthErrors.REVOKED
    now = timezone.now()
    if token.expires_at <= now:
        raise AuthErrors.EXPIRED
    successor_jti = _renewal_successor_jti(jti, renewal_id)
    if token.revoked_at is not None:
        # Retry only the same client operation, while its successor is still valid.
        if not successor_jti or now - token.revoked_at > datetime.timedelta(seconds=REFRESH_RETRY_SECONDS):
            raise AuthErrors.REVOKED
        successor = tokens.filter(jti=successor_jti, revoked_at__isnull=True, expires_at__gt=now).first()
        if successor is None:
            raise AuthErrors.REVOKED
        if not successor.login_id:
            successor.login_id = uuid4()
            successor.save(update_fields=['login_id'])
        return _session_payload(user, successor)
    token.revoke()
    return _session_payload(user, _issue_refresh_token(user, successor_jti, token, request))


@transaction.atomic
def revoke_refresh_token(refresh_token: str, renewal_id=None):
    data = decrypt(refresh_token, expected_type=Symbols.REFRESH)
    jti = data.get(Symbols.JTI)
    if not jti:
        return
    tokens = RefreshToken.objects.select_for_update().filter(user_id=data['user_id'])
    token = tokens.filter(jti=jti).first()
    if token is None:
        return
    token.revoke()
    successor_jti = _renewal_successor_jti(jti, renewal_id)
    if successor_jti:
        successor = tokens.filter(jti=successor_jti).first()
        if successor is not None:
            successor.revoke()


def _is_groupchat_owner(request):
    chat: Chat = request.data.chat
    return chat.group and chat.is_owner(request.user)


def _is_chat_member(request):
    chat: Chat = request.data.chat
    return chat.has_active_member(request.user)


def _is_submission_participant(request):
    chat: Chat = request.query.chat
    if not chat.submission:
        return False
    from Chat.models import ChatMember, ChatMemberStatusChoice, Submission, SubmissionMemberRoleChoice

    if ChatMember.objects.filter(
        chat=chat,
        user=request.user,
        status=ChatMemberStatusChoice.ACTIVE,
        submission_role__in=(SubmissionMemberRoleChoice.AUTHOR, SubmissionMemberRoleChoice.REVIEWER),
    ).exists():
        return True
    legacy_roles = Submission.objects.filter(chat=chat).values_list('author_id', 'recipient_id').first()
    return bool(legacy_roles and request.user.id in legacy_roles)


def _is_message_owner(request):
    return request.user.id == request.data.message.user_id


def require_chat_owner():
    return analyse.request(
        _is_groupchat_owner,
        message=_("You are not the owner of this chat")
    )


def require_chat_member():
    return analyse.request(_is_chat_member, message=_("You are not a member of this chat"))


def require_submission_participant():
    return analyse.request(_is_submission_participant, message=_("You are not allowed to operate this chat"))


def require_message_owner():
    return analyse.request(_is_message_owner, message=_("You are not the owner of this message"))
