import secrets
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views import View

from Friendship.models import Friendship
from User.models import OAuthFriendBinding, User
from User.oauth import OAuthError, oauth_subject, require_eligible_user, require_grant_identity
from User.oauth_delegation import require_scope
from User.oauth_registry import approved
from User.oauth_scopes import FRIENDS_LINK_SCOPE, FRIENDS_READ_SCOPE
from User.oauth_views import _bearer, _error


SIGNING_SALT = 'frienden.oauth.friend-binding.v1'
FRIEND_SCOPES = {FRIENDS_READ_SCOPE, FRIENDS_LINK_SCOPE}


def binding_reference(request):
    token = _bearer(request)
    if not token or len(token) > 256:
        raise OAuthError('invalid_token', 'Invalid binding token')
    try:
        client_id, key = signing.Signer(salt=SIGNING_SALT).unsign(token).split(':', 1)
        key = UUID(key)
    except (signing.BadSignature, ValueError):
        raise OAuthError('invalid_token', 'Invalid binding token') from None
    if request.headers.get('X-OAuth-Client-ID') != client_id:
        raise OAuthError('invalid_token', 'Client does not match this binding')
    return client_id, key


def bound_friends(grant, user):
    revision = approved(grant.client_id)
    if not revision or not FRIEND_SCOPES <= set(revision.scopes):
        raise OAuthError('access_denied', 'This app is not approved for friend discovery')
    bindings = OAuthFriendBinding.objects.filter(
        client_id=grant.client_id, disconnected_at__isnull=True,
        grant__revoked_at__isnull=True, grant__target_space_id=grant.target_space_id,
    )
    if not bindings.filter(user=user).exists():
        raise OAuthError('access_denied', 'Confirm this app binding before looking up friends')
    friends = [friend for friend, _ in Friendship.friend_relations_of(user)
               if friend.space_id == grant.target_space_id]
    matched_ids = set(bindings.filter(user_id__in=[friend.id for friend in friends]).values_list('user_id', flat=True))
    return dict(space_id=grant.target_space_id, friends=[
        dict(user_id=friend.id, name=friend.name, sub=oauth_subject(friend))
        for friend in friends if friend.id in matched_ids
    ])


class OAuthFriendsView(View):
    @require_scope(FRIENDS_READ_SCOPE)
    def get(self, request):
        return bound_friends(request.oauth_grant, request.user)


class OAuthFriendBindingView(View):
    def get(self, request):
        try:
            # The binding token alone keeps its original disconnect-only authority.
            reader_key = getattr(settings, 'FRIENDEN_PAGORA_FRIENDS_KEY', '')
            supplied_key = request.headers.get('X-Frienden-Binding-Reader-Key', '')
            if (request.headers.get('X-OAuth-Client-ID') != 'pagora' or not reader_key
                    or not secrets.compare_digest(reader_key.encode(), supplied_key.encode())):
                raise OAuthError('invalid_token', 'Invalid binding reader')
            client_id, key = binding_reference(request)
            binding = OAuthFriendBinding.objects.select_related('user', 'grant').filter(
                client_id=client_id, disconnect_key=key, disconnected_at__isnull=True,
                grant__client_id=client_id, grant__revoked_at__isnull=True, grant__code_used_at__isnull=False,
            ).first()
            if (not binding or binding.grant.user_id != binding.user_id
                    or binding.grant.target_space_id != binding.user.space_id):
                raise OAuthError('invalid_token', 'The friend binding is no longer active')
            grant = binding.grant
            if not FRIEND_SCOPES <= set(grant.scopes):
                raise OAuthError('insufficient_scope', 'Missing friend discovery consent')
            require_eligible_user(binding.user)
            require_grant_identity(grant, binding.user)
            response = JsonResponse(bound_friends(grant, binding.user))
            response['Cache-Control'] = 'no-store'
            return response
        except OAuthError as error:
            return _error(error)

    @require_scope(FRIENDS_LINK_SCOPE)
    @transaction.atomic
    def post(self, request):
        grant = request.oauth_grant
        if grant.code_used_at is None:
            raise OAuthError('invalid_token', 'An exchanged authorization code is required')
        # Also serialize confirmations when this user has no binding row yet.
        user = User.objects.select_for_update().get(pk=grant.user_id)
        if user.is_deleted or user.space_id != grant.target_space_id:
            raise OAuthError('access_denied', 'The selected account or space has changed')

        binding = OAuthFriendBinding.objects.select_for_update().filter(user=user, client_id=grant.client_id).first()
        if binding is None:
            binding = OAuthFriendBinding.objects.create(user=user, client_id=grant.client_id, grant=grant)
        else:
            previous = binding.grant
            ended_at = binding.disconnected_at or previous.revoked_at
            if ended_at or previous.target_space_id != grant.target_space_id:
                if ended_at and grant.code_used_at <= ended_at:
                    raise OAuthError('access_denied', 'Authorize this app again after disconnecting')
                binding.grant = grant
                binding.disconnect_key = uuid4()
                binding.disconnected_at = None
                binding.save(update_fields=['grant', 'disconnect_key', 'disconnected_at'])
            elif FRIEND_SCOPES <= set(grant.scopes) and not FRIEND_SCOPES <= set(previous.scopes):
                binding.grant = grant
                binding.save(update_fields=['grant'])

        token = signing.Signer(salt=SIGNING_SALT).sign(f'{binding.client_id}:{binding.disconnect_key}')
        return dict(disconnect_token=token)


class OAuthFriendBindingDisconnectView(View):
    def post(self, request):
        try:
            client_id, disconnect_key = binding_reference(request)
        except OAuthError as error:
            return _error(error)

        OAuthFriendBinding.objects.filter(
            client_id=client_id, disconnect_key=disconnect_key, disconnected_at__isnull=True,
        ).update(disconnected_at=timezone.now())
        response = JsonResponse({'disconnected': True})
        response['Cache-Control'] = 'no-store'
        return response
