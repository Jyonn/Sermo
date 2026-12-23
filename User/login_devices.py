"""Manage this account's live logins, never expose bearer or renewal credentials."""
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from django.views import View
from smartdjango import OK

from User.models import RefreshToken, User, WebPushSubscription
from utils import auth


def active_logins(request):
    # Same lock order as refresh and push registration. Check access again
    # under the lock so a concurrently removed device cannot remove another.
    User.objects.select_for_update().get(pk=request.user.pk)
    tokens = RefreshToken.objects.filter(
        user=request.user, revoked_at__isnull=True, expires_at__gt=timezone.now(),
    )
    if not tokens.filter(login_id=request.login_id).exists():
        raise auth.AuthErrors.REVOKED
    return tokens


class LoginDevicesView(View):
    @auth.require_user
    @transaction.atomic
    def get(self, request):
        devices = []
        for token in active_logins(request).order_by('-created_at'):
            # Older, dormant devices have no metadata until their next renewal.
            if token.login_id is None:
                token.login_id = uuid4()
                token.save(update_fields=['login_id'])
            devices.append(dict(
                id=str(token.login_id), current=token.login_id == request.login_id,
                client=token.client_label or '', site=token.login_site or '',
                login_at=token.login_at.timestamp() if token.login_at else None,
                verified_at=token.created_at.timestamp(),
            ))
        return sorted(devices, key=lambda item: not item['current'])


class RemoveLoginDeviceView(View):
    @auth.require_user
    @transaction.atomic
    def delete(self, request, login_id):
        if login_id == request.login_id:
            raise auth.AuthErrors.FORMAT
        # Idempotent for expired, previously removed and unrelated IDs.
        active_logins(request).filter(login_id=login_id).update(revoked_at=timezone.now())
        WebPushSubscription.objects.filter(user=request.user, login_id=login_id).update(
            enabled=False, opted_in=False,
        )
        return OK
