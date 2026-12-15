from django.urls import path
from Square.video_quality import StatementVideoQualityView
from Square.views import SquareMedalsView, StatementHistoryView, StatementSyncView

from Square.views import AdminSquareMuteView, AdminStatementView, PinnedStatementView, SquareChatRecordStatementView, SquareQuotaView, SquareStatusView, StatementAuthorMuteView, StatementCalendarView, StatementCommentDetailView, StatementCommentLikeView, StatementCommentView, StatementDetailView, StatementEmoticonView, StatementLikeView, StatementLocationView, StatementMediaThumbnailView, StatementMediaView, StatementNearbyLocationView, StatementPinView, StatementUploadView, StatementView


urlpatterns = [
    path('videos/<int:media_id>/quality', StatementVideoQualityView.as_view(), name='square video quality'),
    path('medals', SquareMedalsView.as_view(), name='square medals'),
    path('quota', SquareQuotaView.as_view(), name='square quota'),
    path('status', SquareStatusView.as_view(), name='square status'),
    path('media/<slug:blob_slug>/thumbnail', StatementMediaThumbnailView.as_view(), name='square media thumbnail'),
    path('media/<slug:blob_slug>', StatementMediaView.as_view(), name='square media'),
    path('media/<slug:blob_slug>/display', StatementMediaView.as_view()),
    path('media/<slug:blob_slug>/download', StatementMediaView.as_view()),
    path('emoticons/<slug:blob_slug>', StatementEmoticonView.as_view(), name='square emoticon'),
    path('upload', StatementUploadView.as_view(), name='square upload'),
    path('location', StatementLocationView.as_view(), name='square location'),
    path('location/nearby', StatementNearbyLocationView.as_view(), name='square nearby locations'),
    path('statements', StatementView.as_view(), name='square statements'),
    path('statements/sync', StatementSyncView.as_view(), name='square statement sync'),
    path('statements/calendar', StatementCalendarView.as_view(), name='square statement calendar'),
    path('statements/chat-record', SquareChatRecordStatementView.as_view(), name='square chat record statement'),
    path('admin/statements', AdminStatementView.as_view(), name='square admin statements'),
    path('admin/mutes', AdminSquareMuteView.as_view(), name='square admin mutes'),
    path('statements/pinned', PinnedStatementView.as_view(), name='square pinned statement'),
    path('statements/<int:statement_id>/pin', StatementPinView.as_view(), name='square statement pin'),
    path('statements/<int:statement_id>/mute-author', StatementAuthorMuteView.as_view(), name='square statement mute author'),
    path('statements/<int:statement_id>/comments', StatementCommentView.as_view(), name='square statement comments'),
    path('statements/<int:statement_id>', StatementDetailView.as_view(), name='square statement detail'),
    path('statements/<int:statement_id>/history', StatementHistoryView.as_view(), name='square statement history'),
    path('statements/<int:statement_id>/like', StatementLikeView.as_view(), name='square statement like'),
    path('comments/<int:comment_id>/like', StatementCommentLikeView.as_view(), name='square comment like'),
    path('comments/<int:comment_id>', StatementCommentDetailView.as_view(), name='square comment detail'),
]
