from django.urls import path
from User.birthday_views import PlatformBirthdayLetterView
from Sticker.series import StickerPackReviewView
from Sticker.resources import ResourceAdminView, ResourceAdminAssetView, ResourceAdminUploadView
from User.oauth_application_views import OAuthAdminApplicationsView
from PlatformAdmin.debug_reports import DebugReportDetailView, DebugReportListView, DebugReportUploadView
from PlatformAdmin.operations import OperationsView, ClientFaultView, ReleaseSwitchView
from PlatformAdmin.activities import PlatformActivityView

from PlatformAdmin.views import (
    ChatDateMagicGrantView,
    FounderMedalView,
    AuditLogView, ChatFlashImageView, ChatListView, ChatMessageView, DashboardView, EmailCodeView, EmailDeliveryListView,
    EmailReviewDetailView, EmailReviewView,
    IdentityDocumentView, IdentityReviewView, LoginView, MemberListView, MessageDeliveryView,
    MfaDisableView, MfaSetupView, MfaVerifyView, SpaceFeatureGrantView, SpaceListView,
)
from AccessPolicy.views import (
    PlatformPolicyDetailView, PlatformPolicyListView, PlatformPolicySimulateView,
)

urlpatterns = [
    path('operations', OperationsView.as_view()),
    path('operations/fault', ClientFaultView.as_view()),
    path('operations/switches', ReleaseSwitchView.as_view()),
    path('activity-reruns', PlatformActivityView.as_view()),
    path('activity-reruns/<int:request_id>', PlatformActivityView.as_view()),
    path('members/<int:user_id>/birthday-letter', PlatformBirthdayLetterView.as_view()),
    path('sticker-packs', StickerPackReviewView.as_view()),
    path('sticker-packs/<int:series_id>', StickerPackReviewView.as_view()),
    path('resources', ResourceAdminView.as_view()),
    path('resources/upload', ResourceAdminUploadView.as_view()),
    path('resources/<int:asset_id>', ResourceAdminAssetView.as_view()),
    path('oauth/applications', OAuthAdminApplicationsView.as_view()),
    path('oauth/applications/<int:app_id>', OAuthAdminApplicationsView.as_view()),
    path('debug-reports/upload', DebugReportUploadView.as_view()),
    path('debug-reports', DebugReportListView.as_view()),
    path('debug-reports/<int:report_id>', DebugReportDetailView.as_view()),
    path('email-code', EmailCodeView.as_view()),
    path('login', LoginView.as_view()),
    path('dashboard', DashboardView.as_view()),
    path('spaces', SpaceListView.as_view()),
    path('spaces/<int:space_id>/members', MemberListView.as_view()),
    path('spaces/<int:space_id>/members/<int:user_id>/chat-date-magic', ChatDateMagicGrantView.as_view()),
    path('spaces/<int:space_id>/features/<str:feature_key>', SpaceFeatureGrantView.as_view()),
    path('members/<int:user_id>/chats', ChatListView.as_view()),
    path('members/<int:user_id>/founder-medal', FounderMedalView.as_view()),
    path('chats/<int:chat_id>/messages', ChatMessageView.as_view()),
    path('chats/<int:chat_id>/messages/<int:message_id>/flash-image', ChatFlashImageView.as_view()),
    path('messages/<int:message_id>/deliveries', MessageDeliveryView.as_view()),
    path('email-deliveries', EmailDeliveryListView.as_view()),
    path('email-review', EmailReviewView.as_view()),
    path('email-review/<int:record_id>', EmailReviewDetailView.as_view()),
    path('identity/<int:space_id>/document', IdentityDocumentView.as_view()),
    path('identity/<int:space_id>/review', IdentityReviewView.as_view()),
    path('mfa/setup', MfaSetupView.as_view()),
    path('mfa/verify', MfaVerifyView.as_view()),
    path('mfa/disable', MfaDisableView.as_view()),
    path('audit', AuditLogView.as_view()),
    path('permissions', PlatformPolicyListView.as_view()),
    path('permissions/simulate', PlatformPolicySimulateView.as_view()),
    path('permissions/<path:capability_key>', PlatformPolicyDetailView.as_view()),
]
