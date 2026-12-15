from django.views import View
from smartdjango import analyse

from Message.models import MediaAsset
from Message.params import MessageParams
from Message.video_quality import grant_original, video_renditions
from Square.models import Statement, StatementMedia
from Square.validators import SquareErrors
from utils import auth


def _video(user, media_id):
    user.space.require_square_enabled()
    user.require_capability('square.browse')
    item = StatementMedia.objects.select_related('media_asset').filter(
        pk=media_id, statement__in=Statement.visible_for(user), media_asset__kind=MediaAsset.KIND_VIDEO,
    ).first()
    if item is None:
        raise SquareErrors.NOT_EXISTS
    return item.media_asset


class StatementVideoQualityView(View):
    @auth.require_user
    def get(self, request, media_id):
        return video_renditions(_video(request.user, media_id), request.user)

    @auth.require_user
    @analyse.json(MessageParams.playback_session)
    def post(self, request, media_id):
        return grant_original(request, lambda user: _video(user, media_id))
