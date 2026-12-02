from django.http import HttpResponseRedirect
from django.views import View
from smartdjango import OK, analyse

from Message.models import MessageTypeChoice
from Sticker.models import StickerAsset, UserSticker
from Sticker.params import StickerParams
from Sticker.validators import StickerErrors
from utils import auth
from utils.auth import Request
from Sticker.services import delete_unreferenced_sticker_asset
from Sticker.library import sticker_library_payload, sticker_explore_payload
from utils.qiniu import build_sticker_display_uri, issue_sticker_upload


class StickerView(View):
    @auth.require_user
    @analyse.query(StickerParams.offset, StickerParams.limit)
    def get(self, request: Request):
        series = request.GET.get('series_id')
        if series is not None and (not series.isdigit() or len(series) > 15):
            raise StickerErrors.INVALID_HASH
        return sticker_library_payload(request.user, request.query.offset, request.query.limit, request, int(series) if series is not None else None)

    @auth.require_user
    @analyse.json(StickerParams.message_id)
    def post(self, request: Request):
        request.user.require_capability('menu.sticker.create')
        message = request.json.message
        if message.type != MessageTypeChoice.IMAGE:
            raise StickerErrors.INVALID_IMAGE
        if not message.chat.has_active_member(request.user):
            raise StickerErrors.NOT_ACCESSIBLE
        try:
            if message.media_resource_id:
                mime_type = message.media_resource.asset.mime_type
            else:
                mime_type = message._parse_payload(message.content).get('mime_type') or ''
            asset, _ = StickerAsset.from_source_uri(
                message.source_media_uri(),
                mime_type=mime_type,
            )
        except Exception:
            raise StickerErrors.DOWNLOAD_FAILED
        sticker, _ = UserSticker.collect(request.user, asset)
        request.user.award_growth('explore:sticker_create')
        return sticker.jsonl(request=request)

    @auth.require_user
    @analyse.query(StickerParams.sticker_id)
    def delete(self, request: Request):
        sticker = request.query.sticker
        if sticker.user_id != request.user.id:
            raise StickerErrors.NOT_ACCESSIBLE
        asset = sticker.asset
        if sticker.is_uploaded:
            sticker.in_home=False;sticker.save(update_fields=['in_home'])
            return OK
        sticker.delete()
        delete_unreferenced_sticker_asset(asset)
        return OK


class StickerExploreView(View):
    @auth.require_user
    @analyse.query(StickerParams.offset, StickerParams.limit)
    def get(self, request: Request):
        return sticker_explore_payload(request.user, request.query.offset, request.query.limit, request)


class StickerCollectView(View):
    @auth.require_user
    @analyse.json(StickerParams.asset_id)
    def post(self, request: Request):
        sticker, _ = UserSticker.collect(request.user, request.json.asset)
        return sticker.jsonl(request=request)


class StickerPrepareView(View):
    @auth.require_user
    @analyse.json(
        StickerParams.content_hash,
        StickerParams.file_name,
        StickerParams.content_type,
        StickerParams.file_size,
    )
    def post(self, request: Request):
        request.user.require_capability('menu.sticker.create')
        asset = StickerAsset.objects.filter(content_hash=request.json.content_hash).first()
        if asset is not None:
            asset.queue_missing_dimensions()
            from Sticker.series import collect_uploaded
            sticker = collect_uploaded(request, asset)
            request.user.award_growth('explore:sticker_create')
            return dict(upload_required=False, sticker=sticker.jsonl(request=request))
        return dict(
            upload_required=True,
            upload=issue_sticker_upload(
                content_hash=request.json.content_hash,
                file_name=request.json.file_name,
                content_type=request.json.content_type,
            ),
        )


class StickerCompleteView(View):
    @auth.require_user
    @analyse.json(
        StickerParams.content_hash,
        StickerParams.storage_key,
        StickerParams.content_type,
        StickerParams.file_size,
    )
    def post(self, request: Request):
        request.user.require_capability('menu.sticker.create')
        expected_prefixes = tuple(f'{root}/messages/sticker/{request.json.content_hash}.' for root in ('frienden', 'sermo'))
        if not request.json.storage_key.startswith(expected_prefixes):
            raise StickerErrors.INVALID_HASH
        asset, created = StickerAsset.objects.get_or_create(
            content_hash=request.json.content_hash,
            defaults=dict(
                storage_key=request.json.storage_key,
                mime_type=(request.json.content_type or 'image/png')[:100],
                file_size=request.json.file_size,
            ),
        )
        if created or not (asset.pixel_width and asset.pixel_height):
            asset.queue_missing_dimensions()
        from Sticker.series import collect_uploaded
        sticker = collect_uploaded(request, asset)
        request.user.award_growth('explore:sticker_create')
        return sticker.jsonl(request=request)


class StickerAssetView(View):
    def get(self, request, asset_id: int):
        asset = StickerAsset.objects.filter(id=asset_id).first()
        if asset is None:
            raise StickerErrors.NOT_FOUND
        return HttpResponseRedirect(build_sticker_display_uri(asset.source_uri()))
