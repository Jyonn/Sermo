from uuid import UUID, uuid4

from django.core import signing
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views import View

from Friendship.models import Friendship
from User.models import OAuthFriendBinding, User
from User.oauth import OAuthError, oauth_subject
from User.oauth_delegation import require_scope
from User.oauth_registry import approved
from User.oauth_scopes import FRIENDS_LINK_SCOPE, FRIENDS_READ_SCOPE
from User.oauth_views import _bearer, _error


SIGNING_SALT = 'frienden.oauth.friend-binding.v1'


class OAuthFriendsView(View):
    @require_scope(FRIENDS_READ_SCOPE)
    def get(self, request):
        grant = request.oauth_grant
        revision = approved(grant.client_id)
        if not revision or FRIENDS_LINK_SCOPE not in revision.scopes:
            raise OAuthError('access_denied', 'This app is not approved for friend discovery')
        bindings = OAuthFriendBinding.objects.filter(
            client_id=grant.client_id, disconnected_at__isnull=True,
            grant__revoked_at__isnull=True, grant__target_space_id=grant.target_space_id,
        )
        if not bindings.filter(user=request.user).exists():
            raise OAuthError('access_denied', 'Confirm this app binding before looking up friends')

        friends = [user for user, _ in Friendship.friend_relations_of(request.user)
                   if user.space_id == grant.target_space_id]
        matched_ids = set(bindings.filter(user_id__in=[user.id for user in friends]).values_list('user_id', flat=True))
        return dict(space_id=grant.target_space_id, friends=[
            dict(user_id=user.id, name=user.name, sub=oauth_subject(user))
            for user in friends if user.id in matched_ids
        ])


class OAuthFriendBindingView(View):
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

        token = signing.Signer(salt=SIGNING_SALT).sign(f'{binding.client_id}:{binding.disconnect_key}')
        return dict(disconnect_token=token)


class OAuthFriendBindingDisconnectView(View):
    def post(self, request):
        token = _bearer(request)
        if not token or len(token) > 256:
            return _error(OAuthError('invalid_token', 'Invalid disconnect token'))
        try:
            client_id, key = signing.Signer(salt=SIGNING_SALT).unsign(token).split(':', 1)
            disconnect_key = UUID(key)
        except (signing.BadSignature, ValueError):
            return _error(OAuthError('invalid_token', 'Invalid disconnect token'))
        if request.headers.get('X-OAuth-Client-ID') != client_id:
            return _error(OAuthError('invalid_token', 'Client does not match this binding'))

        OAuthFriendBinding.objects.filter(
            client_id=client_id, disconnect_key=disconnect_key, disconnected_at__isnull=True,
        ).update(disconnected_at=timezone.now())
        response = JsonResponse({'disconnected': True})
        response['Cache-Control'] = 'no-store'
        return response
