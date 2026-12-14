"""
URL configuration for Sermo project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.urls import path, include
from Sticker.resources import ResourceCatalogView, ResourceFileView
from Chat.research import ResearchView
from Chat.research_inbox import ResearchInboxView
from Chat.research_resources import ResearchResourceView
from Chat.research_calendar import ResearchCalendarView
from Chat.research_chronelle import ResearchChronelleView
from Chat.research_meetings import ResearchMeetingView
from PlatformAdmin.frontend_releases import FrontendReleaseView, FrontendReleasePublishView
from Message.live_transcription import VoiceStreamTicketView, AdminVoiceStreamTicketView
from User.oauth_start import oauth_start

urlpatterns = [
    path('oauth/start', oauth_start, name='oauth start'),
    path('messages/voice-stream-ticket', VoiceStreamTicketView.as_view()),
    path('spaces/admin/voice-stream-ticket', AdminVoiceStreamTicketView.as_view()),
    path('frontend/releases',FrontendReleaseView.as_view()),
    path('platform-admin/frontend/releases',FrontendReleasePublishView.as_view()),
    path('resources/collections/<slug:slug>', ResourceCatalogView.as_view()),
    path('resources/assets/<int:asset_id>/<str:variant>/<str:digest>', ResourceFileView.as_view()),
    path('research/<int:project_id>/meetings/', ResearchMeetingView.as_view()),
    path('research/<int:project_id>/calendar/', ResearchCalendarView.as_view()),
    path('research/<int:project_id>/chronelle/<slug:resource>/', ResearchChronelleView.as_view()),
    path('research/<int:project_id>/chronelle/<slug:resource>/<str:identifier>/', ResearchChronelleView.as_view()),
    path('research/<int:project_id>/resources/', ResearchResourceView.as_view()),
    path('research/', ResearchView.as_view()),
    path('research/inbox/', ResearchInboxView.as_view()),
    path('research/<int:project_id>/', ResearchView.as_view()),
    path('users/', include('User.urls')),
    path('spaces/', include('Space.urls')),
    path('friends/', include('Friendship.urls')),
    path('chats/', include('Chat.urls')),
    path('messages/', include('Message.urls')),
    path('stickers/', include('Sticker.urls')),
    path('maps/', include('TravelMap.urls')),
    path('square/', include('Square.urls')),
    path('platform-admin/', include('PlatformAdmin.urls')),
    path('capabilities/', include('AccessPolicy.urls')),
    path('activities/', include('Activity.urls')),
]
