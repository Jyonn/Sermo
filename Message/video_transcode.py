import uuid
from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from qiniu import Auth, PersistentFop, urlsafe_base64_encode

from Config.models import Config, CI
from Message.models import MediaAsset
from utils.qiniu import avatar_uri_for_key, delete_message_media_file
from Message.video_metadata import fetch_qiniu_avinfo, parse_avinfo


PLAYBACK_SHORT_EDGE = 720
SIZE_ERROR = 'unexpected playback short edge'
ORIGINAL_RETENTION = timedelta(days=7)
VIDEO_MAX_BYTES_PER_MINUTE = 20_000_000
MAX_ATTEMPTS = 3


def video_transcode_fops(width, height, bitrate=1400):
    # Qiniu applies a single-axis resize to the encoded frame before auto-rotation.
    # A 3840x2160 track rotated 90° needs x720>, just like a landscape recording.
    # Leave the long edge unconstrained for tall screen recordings and wide video.
    target = f'x{PLAYBACK_SHORT_EDGE}' if width >= height else f'{PLAYBACK_SHORT_EDGE}x'
    return (f'avthumb/mp4/vcodec/libx264/s/{target}>/vb/{bitrate}k'
            '/r/30/acodec/aac/ab/96k/pixFmt/yuv420p')


def _client():
    auth = Auth(Config.get_value_by_key(CI.QINIU_ACCESS_KEY), Config.get_value_by_key(CI.QINIU_SECRET_KEY))
    bucket = Config.get_value_by_key(CI.QINIU_BUCKET)
    pipeline = Config.get_value_by_key(CI.QINIU_VIDEO_PIPELINE, default='') or None
    return bucket, PersistentFop(auth, bucket, pipeline)


def submit_video_transcode(asset_id):
    eligible = {MediaAsset.TRANSCODE_NONE, MediaAsset.TRANSCODE_FAILED}
    asset = MediaAsset.objects.filter(id=asset_id, kind=MediaAsset.KIND_VIDEO, transcode_status__in=eligible, transcode_attempts__lt=MAX_ATTEMPTS).first()
    if asset is None:
        return asset
    original_key = asset.original_key or asset.source_key
    original_uri = asset.original_uri or asset.source_uri
    playback_key = f'frienden/messages/video-playback/{uuid.uuid4().hex}.mp4'
    claimed = MediaAsset.objects.filter(
        id=asset.id, transcode_status=asset.transcode_status, transcode_attempts=asset.transcode_attempts,
    ).update(
        original_key=original_key, original_uri=original_uri,
        playback_key=playback_key, transcode_status=MediaAsset.TRANSCODE_PENDING,
        transcode_error='', transcode_persistent_id='', updated_at=timezone.now(),
        original_file_size=asset.original_file_size or asset.file_size,
        transcode_attempts=F('transcode_attempts') + 1,
    )
    if not claimed:
        return MediaAsset.objects.get(id=asset.id)
    try:
        bucket, client = _client()
        bitrate = 1400
        if 'exceeds 20 MB' in asset.transcode_error:
            bitrate = 1000 if asset.transcode_attempts == 1 else 700
        width, height = asset.pixel_width, asset.pixel_height
        if not width or not height or asset.transcode_error.startswith(SIZE_ERROR):
            dimensions = parse_avinfo(fetch_qiniu_avinfo(original_uri))
            width, height = dimensions['pixel_width'], dimensions['pixel_height']
        operations = video_transcode_fops(width, height, bitrate)
        operation = f'{operations}|saveas/{urlsafe_base64_encode(f"{bucket}:{playback_key}")}'
        result, info = client.execute(original_key, [operation], 0)
        persistent_id = (result or {}).get('persistentId')
        if not persistent_id:
            raise RuntimeError(getattr(info, 'text_body', None) or 'missing persistentId')
        MediaAsset.objects.filter(id=asset.id, playback_key=playback_key).update(
            transcode_persistent_id=persistent_id, transcode_error='',
            pixel_width=width, pixel_height=height,
        )
    except Exception as error:
        MediaAsset.objects.filter(id=asset.id, playback_key=playback_key).update(
            original_key=original_key, original_uri=original_uri,
            playback_key=playback_key, transcode_status=MediaAsset.TRANSCODE_FAILED,
            transcode_error=str(error)[:500],
        )
    return MediaAsset.objects.get(id=asset.id)


def refresh_video_transcode(asset_id):
    asset = MediaAsset.objects.filter(id=asset_id, transcode_status=MediaAsset.TRANSCODE_PENDING).first()
    if asset is None:
        return None
    # A retry can be claimed while the worker is polling. Only finish this job.
    job = MediaAsset.objects.filter(
        pk=asset.id, playback_key=asset.playback_key, transcode_persistent_id=asset.transcode_persistent_id,
        transcode_status=MediaAsset.TRANSCODE_PENDING,
    )
    if not asset.transcode_persistent_id:
        if asset.updated_at < timezone.now() - timedelta(minutes=5):
            job.update(transcode_status=MediaAsset.TRANSCODE_FAILED, transcode_error='missing persistentId')
            asset.refresh_from_db()
        return asset
    try:
        _bucket, client = _client()
        result, info = client.get_status(asset.transcode_persistent_id)
    except Exception as error:
        job.update(transcode_error=str(error)[:500])
        return MediaAsset.objects.get(id=asset.id)
    try:
        code = int((result or {}).get('code', -1))
        if code in {1, 2}:
            return asset
        if code != 0:
            raise RuntimeError((result or {}).get('desc') or getattr(info, 'text_body', None) or f'pfop code {code}')
        playback_uri = avatar_uri_for_key(asset.playback_key)
        try:
            properties = parse_avinfo(fetch_qiniu_avinfo(playback_uri))
        except Exception as error:
            job.update(transcode_error=str(error)[:500])
            return MediaAsset.objects.get(id=asset.id)
        duration = properties.get('duration_seconds')
        size = properties.get('file_size')
        if not duration or not size:
            raise RuntimeError('playback size or duration unavailable')
        if size > max(256_000, duration * VIDEO_MAX_BYTES_PER_MINUTE / 60):
            raise RuntimeError('playback exceeds 20 MB per minute')
        source_edge = min(asset.pixel_width or 0, asset.pixel_height or 0)
        output_edge = min(properties['pixel_width'], properties['pixel_height'])
        if source_edge >= PLAYBACK_SHORT_EDGE and output_edge != PLAYBACK_SHORT_EDGE:
            raise RuntimeError(f'{SIZE_ERROR}: {output_edge}px, expected {PLAYBACK_SHORT_EDGE}px')
        with transaction.atomic():
            published = job.update(
                source_key=asset.playback_key, source_uri=playback_uri,
                playback_uri=playback_uri, mime_type='video/mp4',
                transcode_status=MediaAsset.TRANSCODE_READY, transcoded_at=timezone.now(),
                transcode_error='',
                **{key: value for key, value in properties.items() if key in {'file_size', 'duration_seconds', 'pixel_width', 'pixel_height', 'frame_rate', 'bit_rate', 'video_codec', 'audio_codec'}},
            )
        if published:
            MediaAsset.refresh(MediaAsset.objects.get(id=asset.id), geocode=False)
    except Exception as error:
        job.update(
            transcode_status=MediaAsset.TRANSCODE_FAILED, transcode_error=str(error)[:500],
        )
    return MediaAsset.objects.get(id=asset.id)


def delete_expired_original(asset_id):
    asset = MediaAsset.objects.filter(id=asset_id, transcode_status=MediaAsset.TRANSCODE_READY, original_deleted_at__isnull=True).first()
    if asset is None or not asset.transcoded_at or asset.transcoded_at > timezone.now() - ORIGINAL_RETENTION:
        return False
    if not asset.original_key or asset.original_key == asset.source_key:
        return False
    delete_message_media_file(asset.original_key)
    MediaAsset.objects.filter(id=asset.id).update(original_deleted_at=timezone.now(), original_uri='')
    return True
