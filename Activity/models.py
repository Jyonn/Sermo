import random
import uuid
from Activity.presentation import presentation
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import models, transaction
from django.utils import timezone


class ActivityCampaign(models.Model):
    class AssignmentMode(models.TextChoices):
        AUTOMATIC = 'automatic', 'Automatic'
        MANUAL = 'manual', 'Manual'

    key = models.SlugField(max_length=80, unique=True)
    title = models.CharField(max_length=80)
    title_en = models.CharField(max_length=120, blank=True, default='')
    summary = models.CharField(max_length=200, blank=True, default='')
    summary_en = models.CharField(max_length=240, blank=True, default='')
    assignment_mode = models.CharField(
        max_length=16,
        choices=AssignmentMode.choices,
        default=AssignmentMode.MANUAL,
        db_index=True,
    )
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    event_key = models.CharField(max_length=80, default='square.statement.publish')
    daily_user_limit = models.PositiveSmallIntegerField(default=1)
    config = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    original = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='reruns')
    edition = models.PositiveIntegerField(default=1, db_default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['original', 'edition'], name='activity_edition_unique'),
        ]

class NumberDuel(models.Model):
    room_state = models.JSONField(null=True, blank=True)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey('SpaceActivity', on_delete=models.CASCADE, related_name='number_duels')
    host = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='hosted_number_duels')
    guest = models.ForeignKey('User.User', null=True, blank=True, on_delete=models.CASCADE, related_name='joined_number_duels')
    code = models.CharField(max_length=8, unique=True)
    quick_voice_events = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=12, default='waiting', db_index=True)
    stake = models.PositiveSmallIntegerField(default=0)
    host_stake = models.PositiveSmallIntegerField(null=True, blank=True)
    guest_stake = models.PositiveSmallIntegerField(null=True, blank=True)
    funded = models.BooleanField(default=False)
    scoring_date = models.DateField(null=True, blank=True)
    practice_reason = models.CharField(max_length=16, blank=True, default='')
    host_secret = models.TextField(blank=True, default='')
    guest_secret = models.TextField(blank=True, default='')
    round = models.PositiveSmallIntegerField(default=1)
    winner = models.ForeignKey('User.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='won_number_duels')
    reason = models.CharField(max_length=16, blank=True, default='')
    deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)


class NumberDuelGuess(models.Model):
    duel = models.ForeignKey(NumberDuel, on_delete=models.CASCADE, related_name='guesses')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE)
    round = models.PositiveSmallIntegerField()
    value = models.CharField(max_length=4)
    exact = models.PositiveSmallIntegerField()
    misplaced = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['duel', 'user', 'round'], name='number_duel_guess_unique')]


class NumberDuelReward(models.Model):
    duel = models.ForeignKey(NumberDuel, on_delete=models.CASCADE, related_name='rewards')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='number_duel_rewards')
    opponent = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='+')
    date = models.DateField(db_index=True)
    points = models.SmallIntegerField(default=0)
    reason = models.CharField(max_length=16)
    counted = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['duel', 'user'], name='number_duel_reward_unique')]


class LandlordTable(models.Model):
    room_state = models.JSONField(null=True, blank=True)
    class Status(models.TextChoices):
        WAITING = 'waiting', 'Waiting'
        BIDDING = 'bidding', 'Bidding'
        DOUBLING = 'doubling', 'Doubling'
        PLAYING = 'playing', 'Playing'
        FINISHED = 'finished', 'Finished'
        ABANDONED = 'abandoned', 'Abandoned'

    run = models.ForeignKey('SpaceActivity', on_delete=models.CASCADE, related_name='landlord_tables')
    code = models.CharField(max_length=8, unique=True)
    quick_voice_events = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.WAITING)
    version = models.PositiveIntegerField(default=1)
    first_bidder = models.PositiveSmallIntegerField(default=0)
    turn = models.PositiveSmallIntegerField(null=True, blank=True)
    landlord = models.PositiveSmallIntegerField(null=True, blank=True)
    winner = models.PositiveSmallIntegerField(null=True, blank=True)
    forfeited_position = models.PositiveSmallIntegerField(null=True, blank=True)
    deadline = models.DateTimeField(null=True, blank=True)
    bottom_cards = models.JSONField(default=list)
    bids = models.JSONField(default=list)
    moves = models.JSONField(default=list)
    last_cards = models.JSONField(default=list)
    last_player = models.PositiveSmallIntegerField(null=True, blank=True)
    multiplier = models.PositiveIntegerField(default=1, db_default=1)
    spring = models.BooleanField(default=False, db_default=False)
    round_number = models.PositiveIntegerField(default=1, db_default=1)
    host_position = models.PositiveSmallIntegerField(default=0, db_default=0)
    mode = models.CharField(max_length=16, default='classic', db_default='classic')
    deck_order = models.JSONField(default=list, null=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['run', 'status', 'updated_at'], name='landlord_open_tables'),
            models.Index(fields=['run', 'status', 'finished_at'], name='landlord_annual_results'),
        ]


class LandlordSeat(models.Model):
    table = models.ForeignKey(LandlordTable, on_delete=models.CASCADE, related_name='seats')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='landlord_seats')
    position = models.PositiveSmallIntegerField()
    hand = models.JSONField(default=list)
    won = models.BooleanField(default=False)
    doubled = models.BooleanField(null=True, default=None)
    trustee = models.BooleanField(default=False, db_default=False)
    plays = models.PositiveSmallIntegerField(default=0, db_default=0)
    score = models.IntegerField(default=0, db_default=0)
    ready = models.BooleanField(default=False, db_default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['table', 'position'], name='landlord_seat_position'),
            models.UniqueConstraint(fields=['table', 'user'], name='landlord_seat_user'),
        ]


class LandlordRoundResult(models.Model):
    table = models.ForeignKey(LandlordTable, on_delete=models.CASCADE, related_name='round_results')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='landlord_results')
    round_number = models.PositiveIntegerField()
    score = models.IntegerField()
    won = models.BooleanField()
    finished_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['table', 'round_number', 'user'], name='landlord_round_user')]


class FourPlayerTable(models.Model):
    room_state = models.JSONField(null=True, blank=True)
    run = models.ForeignKey('SpaceActivity', on_delete=models.CASCADE, related_name='four_player_tables')
    code = models.CharField(max_length=8, unique=True)
    quick_voice_events = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=12, default='waiting')
    mode = models.CharField(max_length=16)
    version = models.PositiveIntegerField(default=1)
    host_position = models.PositiveSmallIntegerField(default=0)
    round_number = models.PositiveIntegerField(default=0)
    deadline = models.DateTimeField(null=True, blank=True)
    board = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['run', 'status', 'updated_at'], name='four_player_open_tables')]


class FourPlayerSeat(models.Model):
    table = models.ForeignKey(FourPlayerTable, on_delete=models.CASCADE, related_name='seats')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='four_player_seats')
    position = models.PositiveSmallIntegerField()
    ready = models.BooleanField(default=False)
    trustee = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['table', 'position'], name='four_player_seat_position'),
            models.UniqueConstraint(fields=['table', 'user'], name='four_player_seat_user'),
        ]


class FourPlayerResult(models.Model):
    table = models.ForeignKey(FourPlayerTable, on_delete=models.CASCADE, related_name='results')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='four_player_results')
    round_number = models.PositiveIntegerField()
    mode = models.CharField(max_length=16)
    score = models.IntegerField()
    won = models.BooleanField(default=False)
    finished_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['table', 'round_number', 'user'], name='four_player_round_user')]


class ActivityMilestone(models.Model):
    campaign = models.ForeignKey(ActivityCampaign, on_delete=models.CASCADE, related_name='milestones')
    threshold = models.PositiveIntegerField()
    resource_type = models.CharField(max_length=24)
    reward_pool = models.JSONField(default=list)
    reward_label = models.CharField(max_length=80, blank=True, default='')

    class Meta:
        ordering = ['threshold']
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'threshold'], name='activity_campaign_threshold_unique'),
        ]


class SpaceActivity(models.Model):
    campaign = models.ForeignKey(ActivityCampaign, on_delete=models.CASCADE, related_name='space_runs')
    space = models.ForeignKey('Space.Space', on_delete=models.CASCADE, related_name='activities')
    total_points = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(default=timezone.now, db_index=True)
    ends_at = models.DateTimeField(null=True, blank=True, db_index=True)
    history_backfilled_at = models.DateTimeField(null=True, blank=True)
    attention_started_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'space'], name='activity_campaign_space_unique'),
        ]

    def is_active(self, now=None):
        now = now or timezone.now()
        return self.claimed_at <= now and (self.ends_at is None or self.ends_at > now)


class ClubFixture(models.Model):
    run = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE)
    host = models.ForeignKey('User.User', on_delete=models.CASCADE)
    starts_at = models.DateTimeField(db_index=True)
    capacity = models.PositiveSmallIntegerField()
    cancelled = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['host','starts_at'], name='activity_host_time')]


class ClubReservation(models.Model):
    fixture = models.ForeignKey(ClubFixture, related_name='reservations', on_delete=models.CASCADE)
    user = models.ForeignKey('User.User', on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['fixture','user'], name='activity_reservation')]


class UserActivityView(models.Model):
    space_activity = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE, related_name='user_views')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='activity_views')
    seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['space_activity', 'user'], name='activity_space_user_view_unique'),
        ]


class UserActivityProgress(models.Model):
    campaign = models.ForeignKey(ActivityCampaign, on_delete=models.CASCADE, related_name='user_progress')
    space_activity = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE, related_name='user_progress')
    user = models.ForeignKey('User.User', on_delete=models.CASCADE, related_name='activity_progress')
    earned_points = models.PositiveIntegerField(default=0)
    available_points = models.PositiveIntegerField(default=0)
    contributed_points = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'user'], name='activity_campaign_user_unique'),
        ]


class ActivityEvent(models.Model):
    campaign = models.ForeignKey(ActivityCampaign, on_delete=models.CASCADE, related_name='events')
    progress = models.ForeignKey(UserActivityProgress, on_delete=models.CASCADE, related_name='events')
    event_key = models.CharField(max_length=80)
    event_reference = models.CharField(max_length=80, blank=True, default='')
    event_date = models.DateField(db_index=True)
    points = models.PositiveSmallIntegerField(default=1)
    claimed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['campaign', 'progress', 'event_key', 'event_date', 'event_reference'],
                name='activity_event_reference_unique',
            ),
        ]


class RecordShopShare(models.Model):
    run = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE)
    user = models.ForeignKey('User.User', on_delete=models.CASCADE)
    preview = models.ForeignKey('Message.LinkPreview', on_delete=models.CASCADE, related_name='record_shop_shares')
    surface = models.CharField(max_length=6)
    source_id = models.PositiveBigIntegerField()
    published_at = models.DateTimeField()
    resolved = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['run', 'surface', 'source_id'], name='record_shop_run_publish_once'),
        ]
        indexes = [
            models.Index(fields=['preview', 'resolved'], name='record_shop_pending_share'),
        ]


class RecordShopPreference(models.Model):
    progress = models.OneToOneField(UserActivityProgress, on_delete=models.CASCADE)
    singers = models.JSONField(default=list)
    equipped = models.CharField(max_length=12, blank=True, default='')


class RecordShopDiscovery(models.Model):
    progress = models.ForeignKey(UserActivityProgress, on_delete=models.CASCADE)
    album_id = models.SlugField(max_length=80)
    discovered_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['progress', 'album_id'], name='record_shop_discovery_once'),
        ]


class RecordShopAnnouncement(models.Model):
    run = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE)
    album_id = models.SlugField(max_length=80)
    album_snapshot = models.JSONField(null=True, blank=True)
    user = models.ForeignKey('User.User', on_delete=models.CASCADE)
    discovered_at = models.DateTimeField()
    statement = models.OneToOneField('Square.Statement', on_delete=models.SET_NULL, null=True, blank=True)
    published = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['run', 'album_id'], name='record_shop_space_first_once'),
        ]


class SpaceActivityReward(models.Model):
    space_activity = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE, related_name='rewards')
    milestone = models.ForeignKey(ActivityMilestone, on_delete=models.CASCADE, related_name='space_rewards')
    resource_type = models.CharField(max_length=24)
    reward_id = models.CharField(max_length=80)
    resource_key = models.CharField(max_length=80)
    unlocked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['space_activity', 'milestone'], name='activity_space_milestone_unique'),
        ]


class ActivityAwakening(models.Model):
    space_activity = models.ForeignKey(SpaceActivity, on_delete=models.CASCADE, related_name='awakenings')
    step = models.PositiveSmallIntegerField()
    threshold = models.PositiveIntegerField()
    user = models.ForeignKey('User.User', on_delete=models.SET_NULL, null=True, related_name='activity_awakenings')
    unlocked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['step']
        constraints = [
            models.UniqueConstraint(fields=['space_activity', 'step'], name='activity_space_awakening_unique'),
        ]


class UserActivityReward(models.Model):
    progress = models.OneToOneField(UserActivityProgress, on_delete=models.CASCADE, related_name='personal_reward')
    resource_type = models.CharField(max_length=24)
    reward_id = models.CharField(max_length=80)
    resource_key = models.CharField(max_length=80)
    unlocked_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True, db_index=True)


class ActivityRewardReceipt(models.Model):
    campaign = models.ForeignKey(ActivityCampaign, on_delete=models.CASCADE)
    user = models.ForeignKey('User.User', on_delete=models.CASCADE)
    reward_id = models.CharField(max_length=80)
    growth_points = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'user', 'reward_id'], name='activity_reward_receipt_unique'),
        ]


class ActivityRerunRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    previous_run = models.OneToOneField(SpaceActivity, on_delete=models.CASCADE, related_name='rerun_request')
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    submitted_at = models.DateTimeField(default=timezone.now)
    reviewed_at = models.DateTimeField(null=True, blank=True)


class BgmParticipation(models.Model):
    progress = models.OneToOneField(UserActivityProgress, on_delete=models.CASCADE, related_name='bgm_participation')
    style = models.CharField(max_length=8, default='blue')
    slots = models.JSONField(default=list)
    mode = models.CharField(max_length=8, default='off')
    track = models.CharField(max_length=8, default='1')
    receive_audio = models.BooleanField(default=False)
    joined_at = models.DateTimeField(auto_now_add=True)


class BgmEntrance(models.Model):
    participation = models.ForeignKey(BgmParticipation, on_delete=models.CASCADE, related_name='entrances')
    chat_id = models.PositiveBigIntegerField(db_index=True)
    request_id = models.CharField(max_length=80)
    system_message_id = models.PositiveBigIntegerField()
    audio_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['participation', 'request_id'], name='bgm_entrance_once')]


class BgmInteraction(models.Model):
    progress = models.ForeignKey(UserActivityProgress, on_delete=models.CASCADE, related_name='bgm_interactions')
    kind = models.CharField(max_length=12)
    reference = models.CharField(max_length=80)
    target = models.CharField(max_length=80)
    event_date = models.DateField(db_index=True)
    points = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['progress', 'kind', 'reference'], name='bgm_interaction_once')]


class ActivityService:
    AWAKENING_COUNT = 8
    FRIENDLY_NEIGHBOR_MODE = 'friendly_neighbor'
    STARRY_NIGHT_MODE = 'starry_night_streak'
    BEIJING_TIMEZONE = ZoneInfo('Asia/Shanghai')

    @staticmethod
    @transaction.atomic
    def claim_for_space(campaign, space, claimed_at=None, *, rerun_authorized=False):
        from Activity.eligibility import ActivityEligibilityErrors, missing_activity_requirements
        from Activity.reruns import RerunErrors
        existing = SpaceActivity.objects.filter(campaign=campaign, space=space).first()
        if existing:
            return existing
        if campaign.edition > 1 and not rerun_authorized:
            raise RerunErrors.UNAVAILABLE
        if missing_activity_requirements(campaign, space):
            raise ActivityEligibilityErrors.UNAVAILABLE
        claimed_at = claimed_at or timezone.now()
        ends_at = (
            claimed_at + timedelta(seconds=campaign.duration_seconds)
            if campaign.duration_seconds else None
        )
        if campaign.config.get('mode') == 'annual_explorer':
            from Activity.explorer import ExplorerService
            claimed_at, ends_at = ExplorerService.START, ExplorerService.END
        space_activity, created = SpaceActivity.objects.get_or_create(
            campaign=campaign,
            space=space,
            defaults={
                'claimed_at': claimed_at,
                'ends_at': ends_at,
                'attention_started_at': claimed_at,
            },
        )
        if created and campaign.edition == 1 and campaign.config.get('mode') == ActivityService.STARRY_NIGHT_MODE:
            ActivityService.backfill_starry_night_progress(space_activity, claimed_at)
        return space_activity

    @classmethod
    def backfill_starry_night_progress(cls, space_activity, claimed_at=None):
        """Seed the starry streak from ordinary chats in the five local dates before claim."""
        if space_activity.campaign.edition > 1:
            return {'eligible_users': 0, 'events_created': 0, 'rewards_created': 0}
        from Chat.models import ChatPurposeChoice
        from Message.models import Message
        from User.models import UserAccountLevelChoice

        claimed_at = claimed_at or space_activity.claimed_at
        local_claimed_at = claimed_at.astimezone(cls.BEIJING_TIMEZONE)
        first_date = local_claimed_at.date() - timedelta(days=4)
        range_start = datetime.combine(first_date, time(20), tzinfo=cls.BEIJING_TIMEZONE)
        messages = Message.objects.filter(
            user__space=space_activity.space,
            user__account_level=UserAccountLevelChoice.VERIFIED,
            user__is_deleted=False,
            chat__purpose=ChatPurposeChoice.NORMAL,
            is_deleted=False,
            created_at__gte=range_start,
            created_at__lte=claimed_at,
        ).select_related('user').order_by('user_id', 'created_at')
        qualifying = {}
        for message in messages.iterator():
            local_created_at = message.created_at.astimezone(cls.BEIJING_TIMEZONE)
            if local_created_at.hour >= 20:
                qualifying.setdefault((message.user_id, local_created_at.date()), message)
        progress_by_user = {}
        events_created = 0
        rewards_created = 0
        with transaction.atomic():
            for (user_id, event_date), message in qualifying.items():
                progress = progress_by_user.get(user_id)
                if progress is None:
                    _, progress = cls._progress(space_activity.campaign, message.user, space_activity)
                    progress_by_user[user_id] = progress
                _, created = ActivityEvent.objects.get_or_create(
                    campaign=space_activity.campaign,
                    progress=progress,
                    event_key=space_activity.campaign.event_key,
                    event_date=event_date,
                    event_reference='',
                    defaults={'points': 1, 'claimed_at': message.created_at},
                )
                events_created += int(created)
            for progress in progress_by_user.values():
                streak = cls._starry_streak(progress, local_claimed_at)
                target = int(space_activity.campaign.config.get('streak_days', 5))
                if progress.earned_points < target and progress.earned_points != streak:
                    progress.earned_points = streak
                    progress.save(update_fields=['earned_points', 'updated_at'])
            SpaceActivity.objects.filter(id=space_activity.id).update(history_backfilled_at=timezone.now())
            space_activity.history_backfilled_at = timezone.now()
        return {
            'eligible_users': len(progress_by_user),
            'events_created': events_created,
            'rewards_created': rewards_created,
        }

    @classmethod
    def ensure_automatic_for_space(cls, space):
        from Activity.eligibility import missing_activity_requirements
        for campaign in ActivityCampaign.objects.filter(
            enabled=True,
            assignment_mode=ActivityCampaign.AssignmentMode.AUTOMATIC,
        ):
            if not missing_activity_requirements(campaign, space):
                cls.claim_for_space(campaign, space)

    @staticmethod
    def space_activities(space, active_only=False):
        now = timezone.now()
        queryset = SpaceActivity.objects.filter(
            space=space,
            campaign__enabled=True,
            claimed_at__lte=now,
        ).select_related('campaign')
        if active_only:
            queryset = queryset.filter(models.Q(ends_at__isnull=True) | models.Q(ends_at__gt=now))
        return queryset.order_by('claimed_at', 'id')

    @classmethod
    def active_campaigns_for_space(cls, space, include_managed=False):
        cls.ensure_automatic_for_space(space)
        runs = cls.space_activities(space, active_only=True)
        if include_managed:
            return list(runs)
        return [run for run in runs if run.campaign.config.get('theme') != 'permanent-vip']

    @classmethod
    def space_activity_for(cls, campaign, space, active_only=False):
        queryset = cls.space_activities(space, active_only=active_only)
        return queryset.get(campaign=campaign)

    @staticmethod
    def mark_seen(space_activity, user):
        if user.space_id != space_activity.space_id:
            raise ValueError('activity does not belong to this space')
        UserActivityView.objects.update_or_create(
            space_activity=space_activity,
            user=user,
            defaults={'seen_at': timezone.now()},
        )

    @classmethod
    def admin_payloads(cls, space):
        from Activity.eligibility import missing_activity_requirements
        from Activity.reruns import edition_fields, rerun_info
        cls.ensure_automatic_for_space(space)
        runs = {item.campaign_id: item for item in cls.space_activities(space).select_related('rerun_request')}
        latest_runs = {}
        for run in runs.values():
            series = run.campaign.original_id or run.campaign_id
            latest_runs[series] = max(run.campaign.edition, latest_runs.get(series, 0))
        payloads = []
        campaigns = list(ActivityCampaign.objects.filter(enabled=True).select_related('original').order_by('-created_at', '-id'))
        for campaign in campaigns:
            run = runs.get(campaign.id)
            if run is None and campaign.edition > 1:
                continue
            status = 'unclaimed'
            if run is not None:
                status = 'active' if run.is_active() else 'ended'
            missing = missing_activity_requirements(campaign, space)
            payloads.append(dict(
                **edition_fields(campaign),
                rerun=rerun_info(run) if run and campaign.edition == latest_runs[campaign.original_id or campaign.id] else None,
                eligible=not missing,
                missing_requirements=missing,
                key=campaign.key,
                title=campaign.title,
                title_en=campaign.title_en,
                summary=campaign.summary,
                summary_en=campaign.summary_en,
                theme=campaign.config.get('theme', ''),
                assignment_mode=campaign.assignment_mode,
                mandatory=campaign.assignment_mode == ActivityCampaign.AssignmentMode.AUTOMATIC,
                duration_seconds=campaign.duration_seconds,
                status=status,
                claimed=run is not None,
                claimed_at=run.claimed_at.timestamp() if run else None,
                ends_at=run.ends_at.timestamp() if run and run.ends_at else None,
            ))
        return payloads

    @staticmethod
    def _progress(campaign, user, space_activity=None):
        space_activity = space_activity or SpaceActivity.objects.get(campaign=campaign, space=user.space)
        progress, _ = UserActivityProgress.objects.get_or_create(
            campaign=campaign,
            user=user,
            defaults={'space_activity': space_activity},
        )
        return space_activity, progress

    @classmethod
    def record_event(cls, user, event_key, event_reference=''):
        if not user.verified or user.is_deleted:
            return []
        awarded = []
        cls.ensure_automatic_for_space(user.space)
        for space_activity in cls.space_activities(user.space, active_only=True).filter(campaign__event_key=event_key):
            campaign = space_activity.campaign
            with transaction.atomic():
                space_activity, progress = cls._progress(campaign, user, space_activity)
                progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
                today_events = ActivityEvent.objects.filter(
                    campaign=campaign,
                    progress=progress,
                    event_key=event_key,
                    event_date=timezone.localdate(),
                )
                earns_force = today_events.filter(points__gt=0).count() < campaign.daily_user_limit
                event, created = ActivityEvent.objects.get_or_create(
                    campaign=campaign,
                    progress=progress,
                    event_key=event_key,
                    event_date=timezone.localdate(),
                    event_reference=str(event_reference),
                    defaults={'points': 1 if earns_force else 0},
                )
                if created:
                    cls._ensure_personal_reward(progress)
                    awarded.append(campaign.key)
        return awarded

    @classmethod
    def record_friendly_neighbor_reply(cls, user, event_reference):
        """Award daily web points while retaining zero-point events as anti-abuse history."""
        if not user.verified or user.is_deleted:
            return 0
        awarded = 0
        for space_activity in cls.space_activities(user.space, active_only=True).filter(
                campaign__event_key='square.statement.comment'):
            campaign = space_activity.campaign
            if campaign.config.get('mode') != cls.FRIENDLY_NEIGHBOR_MODE:
                continue
            with transaction.atomic():
                _, progress = cls._progress(campaign, user, space_activity)
                progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
                today = ActivityEvent.objects.filter(
                    campaign=campaign,
                    progress=progress,
                    event_key=campaign.event_key,
                    event_date=timezone.localdate(),
                )
                reply_index = today.count()
                daily_limit = int(campaign.config.get('daily_points_limit', 25))
                daily_points = sum(today.values_list('points', flat=True))
                schedule = campaign.config.get('reply_points') or [20, 10, 5]
                nominal = int(schedule[min(reply_index, len(schedule) - 1)])
                points = max(0, min(nominal, daily_limit - daily_points))
                event, created = ActivityEvent.objects.get_or_create(
                    campaign=campaign,
                    progress=progress,
                    event_key=campaign.event_key,
                    event_date=timezone.localdate(),
                    event_reference=str(event_reference),
                    defaults={'points': points, 'claimed_at': timezone.now()},
                )
                if created and event.points:
                    progress.earned_points += event.points
                    progress.save(update_fields=['earned_points', 'updated_at'])
                    awarded += event.points
        return awarded

    @classmethod
    def record_starry_night_chat(cls, user, event_reference, occurred_at=None):
        """Record one Beijing-evening chat day; completed rewards remain manually claimable."""
        if not user.verified or user.is_deleted:
            return []
        occurred_at = occurred_at or timezone.now()
        local_time = timezone.localtime(occurred_at)
        if local_time.hour < 20:
            return []
        unlocked = []
        for space_activity in cls.space_activities(user.space, active_only=True).filter(
                campaign__event_key='chat.message.send'):
            campaign = space_activity.campaign
            if campaign.config.get('mode') != cls.STARRY_NIGHT_MODE:
                continue
            if campaign.edition > 1 and not space_activity.is_active(occurred_at):
                continue
            with transaction.atomic():
                _, progress = cls._progress(campaign, user, space_activity)
                progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
                ActivityEvent.objects.get_or_create(
                    campaign=campaign,
                    progress=progress,
                    event_key=campaign.event_key,
                    event_date=local_time.date(),
                    event_reference='',
                    defaults={'points': 1, 'claimed_at': occurred_at},
                )
                streak = cls._starry_streak(progress, local_time)
                target = int(campaign.config.get('streak_days', 5))
                if progress.earned_points < target and progress.earned_points != streak:
                    progress.earned_points = streak
                    progress.save(update_fields=['earned_points', 'updated_at'])
        return unlocked

    @classmethod
    def _starry_streak(cls, progress, local_now):
        end_date = local_now.date()
        if not progress.events.filter(event_date=end_date).exists():
            end_date -= timedelta(days=1)
        return cls._consecutive_streak(progress, end_date)

    @classmethod
    def claim_starry_night_reward(cls, campaign, user):
        if campaign.config.get('mode') != cls.STARRY_NIGHT_MODE:
            raise ValueError('activity reward does not exist')
        space_activity, progress = cls._progress(campaign, user)
        if not space_activity.is_active():
            raise ValueError('activity is not active')
        target = int(campaign.config.get('streak_days', 5))
        reward = campaign.config.get('reward') or {}
        streak = max(progress.earned_points, cls._starry_streak(progress, timezone.localtime()))
        if streak < target or not reward:
            raise ValueError('activity reward is not ready')
        from Activity.reruns import grant_resource
        return grant_resource(
            campaign, user,
            reward.get('resource_type', 'background'),
            reward['reward_id'],
            reward['resource_key'],
            metadata={'kind': 'consecutive_evening_chat', 'streak_days': target},
        )

    @staticmethod
    def _consecutive_streak(progress, end_date):
        dates = set(progress.events.filter(event_date__lte=end_date).values_list('event_date', flat=True))
        streak = 0
        cursor = end_date
        while cursor in dates:
            streak += 1
            cursor -= timedelta(days=1)
        return streak

    @classmethod
    def claim_milestone_reward(cls, campaign, user, reward_key):
        from Activity.reruns import grant_resource

        reward = next((item for item in campaign.config.get('user_rewards', []) if item.get('key') == reward_key), None)
        if reward is None:
            raise ValueError('activity reward does not exist')
        with transaction.atomic():
            run, progress = cls._progress(campaign, user)
            if not run.is_active():
                raise ValueError('activity is not active')
            progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
            if progress.earned_points < int(reward['threshold']):
                raise ValueError('activity reward is not ready')
            item = grant_resource(
                campaign, user,
                reward['resource_type'],
                reward['reward_id'],
                reward['resource_key'],
                metadata={'kind': 'user_milestone', 'threshold': int(reward['threshold'])},
            )
        return item

    @classmethod
    def claim(cls, campaign, user):
        if campaign.config.get('mode') == 'annual_explorer':
            from Activity.explorer import ExplorerErrors
            raise ExplorerErrors.INVALID
        with transaction.atomic():
            _, progress = cls._progress(campaign, user)
            progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
            events = ActivityEvent.objects.select_for_update().filter(
                campaign=campaign,
                progress=progress,
                points__gt=0,
                claimed_at__isnull=True,
            )
            amount = sum(events.values_list('points', flat=True))
            if amount:
                claimed_at = timezone.now()
                events.update(claimed_at=claimed_at)
                progress.earned_points += amount
                progress.available_points += amount
                progress.save(update_fields=['earned_points', 'available_points', 'updated_at'])
        return amount

    @classmethod
    def _ensure_personal_reward(cls, progress):
        target = int(progress.campaign.config.get('personal_event_target', 0))
        pool = progress.campaign.config.get('personal_reward_pool') or []
        if not target or not pool or progress.events.count() < target:
            return None
        existing = UserActivityReward.objects.filter(progress=progress).first()
        if existing:
            return existing
        owned = set(progress.user.resource_inventory.values_list('reward_id', flat=True))
        available = [item for item in pool if item.get('reward_id') not in owned] or pool
        choice = random.SystemRandom().choice(available)
        reward = UserActivityReward.objects.create(
            progress=progress,
            resource_type=choice.get('resource_type', 'bubble'),
            reward_id=choice['reward_id'],
            resource_key=choice['resource_key'],
        )
        return reward

    @classmethod
    def claim_personal_reward(cls, campaign, user):
        from Activity.reruns import grant_resource

        with transaction.atomic():
            _, progress = cls._progress(campaign, user)
            progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
            reward = cls._ensure_personal_reward(progress)
            if reward is None:
                raise ValueError('personal reward is not ready')
            reward = UserActivityReward.objects.select_for_update().get(id=reward.id)
            if reward.claimed_at is None:
                target = int(campaign.config.get('personal_event_target', 0))
                grant_resource(
                    campaign, user, reward.resource_type, reward.reward_id, reward.resource_key,
                    metadata={'kind': 'personal_task', 'target': target},
                )
                reward.claimed_at = timezone.now()
                reward.save(update_fields=['claimed_at'])
        return reward

    @staticmethod
    def _grant_reward_to_members(reward):
        from Activity.reruns import grant_resource
        from User.models import User

        users = User.objects.filter(space=reward.space_activity.space, is_deleted=False).order_by('pk')
        for user in users.iterator():
            grant_resource(
                reward.space_activity.campaign, user,
                reward.resource_type,
                reward.reward_id,
                reward.resource_key,
                metadata={'threshold': reward.milestone.threshold},
            )

    @classmethod
    def claim_space_reward(cls, campaign, user):
        """Claim the next reached space milestone without auto-granting on contribution."""
        with transaction.atomic():
            space_activity, _ = cls._progress(campaign, user)
            space_activity = SpaceActivity.objects.select_for_update().get(id=space_activity.id)
            claimed_milestone_ids = space_activity.rewards.values_list('milestone_id', flat=True)
            milestone = (
                campaign.milestones.filter(threshold__lte=space_activity.total_points)
                .exclude(id__in=claimed_milestone_ids)
                .order_by('threshold', 'id')
                .first()
            )
            if milestone is None:
                raise ValueError('space reward is not ready')

            used_keys = set(space_activity.rewards.values_list('resource_key', flat=True))
            available = [item for item in milestone.reward_pool if item.get('resource_key') not in used_keys]
            if not available:
                raise ValueError('space reward pool is exhausted')
            choice = random.SystemRandom().choice(available)
            reward = SpaceActivityReward.objects.create(
                space_activity=space_activity,
                milestone=milestone,
                resource_type=milestone.resource_type,
                reward_id=choice['reward_id'],
                resource_key=choice['resource_key'],
            )
            cls._grant_reward_to_members(reward)
        return reward

    @classmethod
    def _claimable_space_milestone(cls, space_activity):
        claimed_milestone_ids = space_activity.rewards.values_list('milestone_id', flat=True)
        return (
            space_activity.campaign.milestones.filter(threshold__lte=space_activity.total_points)
            .exclude(id__in=claimed_milestone_ids)
            .order_by('threshold', 'id')
            .first()
        )

    @classmethod
    def contribute(cls, campaign, user):
        with transaction.atomic():
            space_activity, progress = cls._progress(campaign, user)
            space_activity = SpaceActivity.objects.select_for_update().get(id=space_activity.id)
            progress = UserActivityProgress.objects.select_for_update().get(id=progress.id)
            amount = progress.available_points
            if amount:
                previous_total = space_activity.total_points
                progress.available_points = 0
                progress.contributed_points += amount
                progress.save(update_fields=['available_points', 'contributed_points', 'updated_at'])
                space_activity.total_points += amount
                space_activity.save(update_fields=['total_points', 'updated_at'])
                cls._record_crossed_awakenings(space_activity, user, previous_total)
        return amount

    @classmethod
    def _record_crossed_awakenings(cls, space_activity, user, previous_total=0):
        target = max(space_activity.campaign.milestones.values_list('threshold', flat=True), default=24)
        count = int(space_activity.campaign.config.get('awakening_count', cls.AWAKENING_COUNT))
        for step in range(1, count + 1):
            threshold = max(1, round(target * step / count))
            if previous_total < threshold <= space_activity.total_points:
                ActivityAwakening.objects.get_or_create(
                    space_activity=space_activity,
                    step=step,
                    defaults={'threshold': threshold, 'user': user},
                )

    @classmethod
    def _ensure_legacy_awakenings(cls, space_activity):
        if space_activity.total_points <= 0:
            return
        contributors = list(
            space_activity.user_progress.filter(contributed_points__gt=0)
            .select_related('user').order_by('updated_at', 'id')
        )
        if not contributors:
            return
        target = max(space_activity.campaign.milestones.values_list('threshold', flat=True), default=24)
        count = int(space_activity.campaign.config.get('awakening_count', cls.AWAKENING_COUNT))
        contribution_owners = [
            contributor.user
            for contributor in contributors
            for _ in range(contributor.contributed_points)
        ]
        for step in range(1, count + 1):
            threshold = max(1, round(target * step / count))
            if threshold > space_activity.total_points:
                break
            contributor = contribution_owners[min(threshold - 1, len(contribution_owners) - 1)]
            ActivityAwakening.objects.get_or_create(
                space_activity=space_activity,
                step=step,
                defaults={'threshold': threshold, 'user': contributor},
            )

    @classmethod
    def payload(cls, campaign, user, space_activity=None):
        from Activity.experience import activity_experience
        from Activity.reruns import edition_fields, reward_growth
        payload = cls._payload(campaign, user, space_activity)
        if page := activity_experience(campaign.config):
            payload['experience'] = page
        return {**payload, **edition_fields(campaign), 'rerun_growth': reward_growth(campaign, user)}

    @classmethod
    def catalog_payload(cls, campaign, user, space_activity):
        from Activity.experience import activity_catalog_item
        from Activity.reruns import edition_fields
        return activity_catalog_item({**cls._payload(campaign, user, space_activity, catalog=True), **edition_fields(campaign)})

    @classmethod
    def _payload(cls, campaign, user, space_activity=None, *, catalog=False):
        from Activity.reruns import claimed_rewards
        if space_activity is None:
            space_activity = SpaceActivity.objects.get(campaign=campaign, space=user.space)
        if campaign.config.get('mode') == 'annual_explorer':
            from Activity.explorer import ExplorerService
            return ExplorerService.payload(campaign, user, space_activity)
        if campaign.config.get('mode') == 'bgm_collection':
            from Activity.bgm import BgmService
            return BgmService.payload(campaign, user, space_activity, catalog_only=catalog)
        if campaign.config.get('mode') == 'number_duel':
            from Activity.number_duel import NumberDuelService
            return NumberDuelService.activity_payload(campaign, user, space_activity)
        from Activity.table_activity import TABLE_MODES, activity_payload
        if campaign.config.get('mode') in TABLE_MODES:
            return activity_payload(campaign, user, space_activity)
        if (
            campaign.config.get('mode') == cls.STARRY_NIGHT_MODE
            and campaign.edition == 1 and space_activity.history_backfilled_at is None
        ):
            cls.backfill_starry_night_progress(space_activity, space_activity.claimed_at)
        space_activity, progress = cls._progress(campaign, user, space_activity)
        personal_reward = cls._ensure_personal_reward(progress)
        cls._ensure_legacy_awakenings(space_activity)
        rewards = {item.milestone_id: item for item in space_activity.rewards.select_related('milestone')}
        if campaign.edition == 1:
            for reward in rewards.values():
                cls._grant_reward_to_members(reward)
        claimable_space_milestone = cls._claimable_space_milestone(space_activity)
        milestones = []
        for item in campaign.milestones.all():
            reward = rewards.get(item.id)
            milestones.append(dict(
                threshold=item.threshold,
                unlocked=reward is not None,
                claimable=claimable_space_milestone is not None and item.id == claimable_space_milestone.id,
                resource_key=reward.resource_key if reward else '',
                reward_id=reward.reward_id if reward else '',
                reward_label=item.reward_label,
            ))
        claimable_points = sum(progress.events.filter(points__gt=0, claimed_at__isnull=True).values_list('points', flat=True))
        payload = dict(
            key=campaign.key,
            title=campaign.title,
            title_en=campaign.title_en,
            summary=campaign.summary,
            summary_en=campaign.summary_en,
            starts_at=space_activity.claimed_at.timestamp(),
            ends_at=space_activity.ends_at.timestamp() if space_activity.ends_at else None,
            active=campaign.enabled and space_activity.is_active(),
            assignment_mode=campaign.assignment_mode,
            duration_seconds=campaign.duration_seconds,
            theme=campaign.config.get('theme', ''),
            presentation=presentation(campaign.config),
            newly_claimed=bool(
                space_activity.attention_started_at
                and not space_activity.user_views.filter(user=user).exists()
            ),
            verified=bool(user.verified),
            today_earned=progress.events.filter(event_date=timezone.localdate()).exists(),
            claimable_points=claimable_points,
            available_points=progress.available_points,
            contributed_points=progress.contributed_points,
            personal_event_count=progress.events.count(),
            personal_event_target=int(campaign.config.get('personal_event_target', 0)),
            personal_reward_claimable=bool(personal_reward and personal_reward.claimed_at is None),
            personal_reward=dict(
                resource_key=personal_reward.resource_key,
                reward_id=personal_reward.reward_id,
            ) if personal_reward and personal_reward.claimed_at else None,
            space_reward_claimable=dict(
                threshold=claimable_space_milestone.threshold,
                reward_label=claimable_space_milestone.reward_label,
            ) if claimable_space_milestone else None,
            official_user=user.space.official_user.tiny_json() if user.space.official_user_id else None,
            space_total=space_activity.total_points,
            target=max([item['threshold'] for item in milestones], default=0),
            milestones=milestones,
            awakenings=[dict(
                step=item.step,
                threshold=item.threshold,
                user=item.user.tiny_json() if item.user else None,
            ) for item in space_activity.awakenings.select_related('user')],
        )
        if campaign.config.get('mode') == cls.FRIENDLY_NEIGHBOR_MODE:
            today_events = progress.events.filter(event_date=timezone.localdate())
            today_points = sum(today_events.values_list('points', flat=True))
            reply_count = today_events.count()
            daily_limit = int(campaign.config.get('daily_points_limit', 25))
            schedule = campaign.config.get('reply_points') or [20, 10, 5]
            next_nominal = int(schedule[min(reply_count, len(schedule) - 1)])
            owned = claimed_rewards(campaign, user)
            payload['friendly_neighbor'] = dict(
                web_points=progress.earned_points,
                today_points=today_points,
                today_reply_count=reply_count,
                daily_limit=daily_limit,
                next_reply_points=max(0, min(next_nominal, daily_limit - today_points)),
                rewards=[dict(
                    key=item['key'],
                    threshold=int(item['threshold']),
                    resource_type=item['resource_type'],
                    resource_key=item['resource_key'],
                    claimed=item['reward_id'] in owned,
                    claimable=payload['active'] and progress.earned_points >= int(item['threshold']) and item['reward_id'] not in owned,
                ) for item in campaign.config.get('user_rewards', [])],
            )
        if campaign.config.get('mode') == cls.STARRY_NIGHT_MODE:
            reward = campaign.config.get('reward') or {}
            target = int(campaign.config.get('streak_days', 5))
            owned = bool(reward and reward.get('reward_id') in claimed_rewards(campaign, user))
            achieved = progress.earned_points >= target
            payload['starry_night'] = dict(
                streak_days=target if owned or achieved else min(target, cls._starry_streak(progress, timezone.localtime())),
                target_days=target,
                window_start=campaign.config.get('window_start', '20:00'),
                window_end=campaign.config.get('window_end', '24:00'),
                reward_key=reward.get('resource_key', ''),
                reward_owned=owned,
                reward_claimable=payload['active'] and not owned and achieved,
            )
        if campaign.config.get('mode') == 'record_shop':
            from Activity.record_shop import progress_payload
            payload['record_shop'] = progress_payload(progress, payload['active'], catalog_only=catalog)
        return payload
