"""Chat and Square playback. Listing the renditions never issues a URL or consumes a view."""
import datetime
import uuid
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from django.views import View
from smartdjango import analyse

from Message.models import MediaAsset, Message, MessageTypeChoice, OriginalVideoView
from Message.params import MessageParams
from Message.validators import MessageErrors
from Message.video_transcode import MAX_ATTEMPTS, ORIGINAL_RETENTION
from User.models import User
from utils import auth
from utils.qiniu import sign_private_download_url


WEEKLY_LIMIT = 7
ZONE = ZoneInfo('Asia/Shanghai')
SESSION_LIFETIME = datetime.timedelta(hours=2)


def _week(now):
    today = now.astimezone(ZONE).date()
    return today - datetime.timedelta(days=today.weekday())


def quota_for(user, now=None):
    week = _week(now or timezone.now())
    reset = datetime.datetime.combine(week + datetime.timedelta(days=7), datetime.time.min, tzinfo=ZONE)
    if user.is_permanent_vip:
        return dict(limit=None, remaining=None, used=0, reset_at=reset.timestamp())
    used = OriginalVideoView.objects.filter(user=user, week=week).count()
    return dict(limit=WEEKLY_LIMIT, remaining=max(0, WEEKLY_LIMIT - used), used=used, reset_at=reset.timestamp())


def _video(message, user):
    if not message.chat.has_active_member(user) or not message.is_visible_to(user):
        raise MessageErrors.NOT_A_MEMBER
    if message.type != MessageTypeChoice.VIDEO:
        raise MessageErrors.TYPE_INVALID
    if not message.media_resource_id or message.media_resource.asset.kind != MediaAsset.KIND_VIDEO:
        raise MessageErrors.MEDIA_ASSET_INVALID
    return message.media_resource.asset


def _renditions(asset, user, now):
    ready = asset.transcode_status == MediaAsset.TRANSCODE_READY
    failed = asset.transcode_status == MediaAsset.TRANSCODE_FAILED and asset.transcode_attempts >= MAX_ATTEMPTS
    # Before a successful transcode the source itself is the original. Never
    # hand it out as a free playback rendition or as a fallback after cleanup.
    original = asset.original_uri if ready else asset.source_uri
    expiry = asset.transcoded_at + ORIGINAL_RETENTION if ready and asset.transcoded_at else None
    if asset.original_deleted_at or (ready and (not expiry or expiry <= now + datetime.timedelta(seconds=1))):
        original = ''
    edge = min(asset.pixel_width or 0, asset.pixel_height or 0)
    info = dict(
        standard='ready' if ready else 'failed' if failed else 'processing',
        standard_size=asset.file_size if ready else None,
        standard_p=(edge or None) if ready else None,
        original_size=asset.original_file_size or (asset.file_size if not ready else None),
        original_available=bool(original),
        original_expires_at=expiry.timestamp() if expiry else None,
        quota=quota_for(user, now),
    )
    return info, original


def video_renditions(asset, user):
    return _renditions(asset, user, timezone.now())[0]


@transaction.atomic
def grant_original(request, resolve_asset):
    try:
        session = uuid.UUID(request.json.session_id)
    except (ValueError, TypeError):
        raise MessageErrors.PAYLOAD_INVALID
    # All devices serialize on the same user, including the first view
    # of a new week. Re-read access and VIP status after taking the lock.
    user = User.objects.select_for_update().get(pk=request.user.pk)
    asset = resolve_asset(user)
    now = timezone.now()
    info, original = _renditions(asset, user, now)
    if not original:
        return info
    until = now + SESSION_LIFETIME
    if not user.is_permanent_vip:
        key = dict(user=user, week=_week(now), session_id=session)
        previous = OriginalVideoView.objects.filter(**key).first()
        if previous:
            if previous.asset_id != asset.pk:
                raise MessageErrors.PAYLOAD_INVALID
            until = previous.created_at + SESSION_LIFETIME
        elif not info['quota']['remaining']:
            return info
        else:
            OriginalVideoView.objects.create(**key, asset=asset)
            info['quota'] = quota_for(user, now)
    deadline = min(until.timestamp(), info['original_expires_at'] or until.timestamp())
    seconds = int(deadline - now.timestamp())
    if seconds <= 0:
        return dict(info, session_expired=True)
    uri = sign_private_download_url(original, expire_seconds=seconds)
    return dict(info, original_url=uri, valid_until=deadline)


class VideoQualityView(View):
    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def get(self, request):
        return video_renditions(_video(request.query.message, request.user), request.user)

    @auth.require_user
    @analyse.query(MessageParams.message_id)
    @analyse.json(MessageParams.playback_session)
    def post(self, request):
        return grant_original(request, lambda user: _video(Message.index(request.query.message.pk), user))
