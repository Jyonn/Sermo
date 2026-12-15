from django.urls import path
from Message.views import MessageCopyView
from Message.video_quality import VideoQualityView

from Message.views import ExternalMediaPreviewRefreshView, ExternalMediaPreviewView, MessageView, MessageAudioTranscriptView, MessageBatchView, MessageClearView, MessageEventSyncBaselineView, MessageEventSyncView, MessageForwardView, MessageHistoryRecoveryView, MessageReconcileView, MessageSearchCalendarView, MessageSearchView, MessageUploadView, MessageBlobView, MessageBlobThumbnailView, MessageMediaMetadataView, MessageLinkPreviewView, MessageResourceFinalizeView, MessageResourceView, PinnedMessageView

from Message.views import MessageHistoryManagementView
from Message.monifa import MonifaOtpView
from Message.pagora import PagoraSharePreviewView
from Message.flash_images import FlashImageRevealView, FlashImageSendView

urlpatterns = [
    path('flash-image', FlashImageSendView.as_view()),
    path('flash-image/reveal', FlashImageRevealView.as_view()),
    path('monifa-otp', MonifaOtpView.as_view()),
    path('pagora-preview', PagoraSharePreviewView.as_view(), name='pagora share preview'),
    path('history', MessageHistoryManagementView.as_view(), name='history management'),
    path('copies', MessageCopyView.as_view(), name='message copy suggestions'),
    path('blob/<slug:blob_slug>/thumbnail', MessageBlobThumbnailView.as_view(), name='message blob thumbnail'),
    path('blob/<slug:blob_slug>', MessageBlobView.as_view(), name='message blob'),
    path('blob/<slug:blob_slug>/display', MessageBlobView.as_view()),
    path('blob/<slug:blob_slug>/download', MessageBlobView.as_view()),
    path('link-preview', MessageLinkPreviewView.as_view(), name='message link preview'),
    path('external-media-preview', ExternalMediaPreviewView.as_view(), name='external media preview'),
    path('external-media-preview/refresh', ExternalMediaPreviewRefreshView.as_view(), name='external media preview refresh'),
    path('audio-transcript', MessageAudioTranscriptView.as_view(), name='message audio transcript'),
    path('upload', MessageUploadView.as_view(), name='message upload'),
    path('resources', MessageResourceView.as_view(), name='message resources'),
    path('resources/finalize', MessageResourceFinalizeView.as_view(), name='message resource finalize'),
    path('media-metadata', MessageMediaMetadataView.as_view(), name='message media metadata'),
    path('video-quality', VideoQualityView.as_view(), name='message video quality'),
    path('sync-v2/baseline', MessageEventSyncBaselineView.as_view(), name='message event sync baseline'),
    path('sync-v2', MessageEventSyncView.as_view(), name='message event sync'),
    path('pins', PinnedMessageView.as_view(), name='pinned messages'),
    path('batch', MessageBatchView.as_view(), name='message batch'),
    path('forward', MessageForwardView.as_view(), name='message forward'),
    path('clear', MessageClearView.as_view(), name='message clear'),
    path('restore', MessageHistoryRecoveryView.as_view(), name='message history restore'),
    path('reconcile', MessageReconcileView.as_view(), name='message reconcile'),
    path('search', MessageSearchView.as_view(), name='message search'),
    path('search/calendar', MessageSearchCalendarView.as_view(), name='message search calendar'),
    path('', MessageView.as_view(), name='message'),
]
