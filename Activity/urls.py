from Activity.club import ClubView
from django.urls import path
from Activity.views import FourPlayerView, GameLeaderboardView, LandlordLeaderboardView, LandlordView, NumberDuelView, RecordShopView
from Activity.views import AdminActivityRerunView, ExplorerRewardClaimView
from Activity.views import BgmEntranceView, BgmMeView, BgmSettingsView
from Activity.views import GameQuickVoiceView

from Activity.views import AdminActivityClaimView, AdminActivityListView, ActiveActivityView, ActivityClaimView, ActivityContributionView, ActivityDetailView, ActivityMilestoneRewardClaimView, ActivityPersonalRewardClaimView, ActivitySeenView, ActivitySpaceRewardClaimView, ActivityStarryNightRewardClaimView


urlpatterns = [
    path('club/space', ClubView.as_view()),
    path('<slug:key>/explorer/rewards/<int:tier>/claim', ExplorerRewardClaimView.as_view(), name='annual explorer reward claim'),
    path('<slug:key>/duel', NumberDuelView.as_view(), name='number duel'),
    path('<slug:key>/quick-voice', GameQuickVoiceView.as_view(), name='game room quick voice'),
    path('<slug:key>/landlord', LandlordView.as_view(), name='landlord table'),
    path('<slug:key>/landlord/leaderboard', LandlordLeaderboardView.as_view(), name='landlord leaderboard'),
    path('<slug:key>/leaderboard', GameLeaderboardView.as_view(), name='game leaderboard'),
    path('<slug:key>/table', FourPlayerView.as_view(), name='four player table'),
    path('bgm/me', BgmMeView.as_view(), name='my activity bgm'),
    path('<slug:key>/bgm/enter', BgmEntranceView.as_view(), name='activity bgm entrance'),
    path('<slug:key>/bgm', BgmSettingsView.as_view(), name='activity bgm settings'),
    path('active', ActiveActivityView.as_view(), name='active activities'),
    path('admin', AdminActivityListView.as_view(), name='admin activities'),
    path('admin/<slug:key>/claim', AdminActivityClaimView.as_view(), name='admin activity claim'),
    path('admin/<slug:key>/rerun/<slug:action>', AdminActivityRerunView.as_view(), name='admin activity rerun'),
    path('<slug:key>/record-shop/<slug:action>', RecordShopView.as_view(), name='record shop action'),
    path('<slug:key>', ActivityDetailView.as_view(), name='activity detail'),
    path('<slug:key>/seen', ActivitySeenView.as_view(), name='activity seen'),
    path('<slug:key>/claim', ActivityClaimView.as_view(), name='activity claim'),
    path('<slug:key>/personal-reward/claim', ActivityPersonalRewardClaimView.as_view(), name='activity personal reward claim'),
    path('<slug:key>/rewards/<slug:reward_key>/claim', ActivityMilestoneRewardClaimView.as_view(), name='activity milestone reward claim'),
    path('<slug:key>/starry-reward/claim', ActivityStarryNightRewardClaimView.as_view(), name='activity starry night reward claim'),
    path('<slug:key>/space-reward/claim', ActivitySpaceRewardClaimView.as_view(), name='activity space reward claim'),
    path('<slug:key>/contribute', ActivityContributionView.as_view(), name='activity contribution'),
]
