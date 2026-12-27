"""Campaign and room identity shared by the permanent tabletop activities."""
import re
import secrets

from datetime import timedelta

from django.db.models import Count, Prefetch, Q
from Activity.models import SpaceActivity
from Activity.presentation import presentation


FOUR_PLAYER_MODES = ('shuangkou', 'mahjong', 'relay', 'holdem')
TABLE_MODES = ('landlord', *FOUR_PLAYER_MODES)
BETWEEN_ROUNDS = ('waiting', 'finished')
ROOM_WAIT = 30 * 60
ROOM_CHARACTERS = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'


def eligible(user, *, allow_verified_contact=False):
    if user.is_deleted or user.is_imported_placeholder:
        return False
    return user.verified or bool(allow_verified_contact and (user.email_verified_at or user.phone_verified_at))


def forfeit_scores(positions, quitter, opponents, stake=1):
    """The quitter pays each opponent. An uninvolved teammate keeps their score."""
    return {position: -stake * len(opponents) if position == quitter
            else stake if position in opponents else 0 for position in positions}


def activity_run(key, user, modes, *, lock=False):
    rows = SpaceActivity.objects.select_for_update() if lock else SpaceActivity.objects
    run = rows.filter(space_id=user.space_id, campaign__key=key, campaign__enabled=True).select_related('campaign').first()
    return run if run and run.campaign.config.get('mode') in modes and run.is_active() else None


def room_code(value):
    if isinstance(value, str):
        value = value.strip().upper()
        if re.fullmatch(f'[{ROOM_CHARACTERS}]{{8}}', value):
            return value
    return None


def new_room(model, **fields):
    while True:
        code = ''.join(secrets.choice(ROOM_CHARACTERS) for _ in range(8))
        if not model.objects.filter(code=code).exists():
            return model.objects.create(code=code, **fields)


def open_campaign_rooms(rows, run, now):
    """Only active runs of the same game campaign are discoverable/joinable."""
    return rows.filter(run__campaign_id=run.campaign_id, run__claimed_at__lte=now).filter(
        Q(run__ends_at__isnull=True) | Q(run__ends_at__gt=now))


def joinable_tables(rows, run, now):
    return open_campaign_rooms(rows, run, now).filter(
        status__in=BETWEEN_ROUNDS, updated_at__gt=now - timedelta(seconds=ROOM_WAIT))


def waiting_members(table, viewer, now, capacity):
    from Activity.room_lifecycle import expired
    members = {seat.position: seat.user for seat in table.seats.all() if eligible(seat.user)
               and not expired(table, seat.user_id, now)}
    bots = len((table.room_state or {}).get('bots', []))
    if len(members) + bots >= capacity or any(same_player(viewer, u) for u in members.values()):
        return {}, bots
    return members, bots


def waiting_tables(model, seats, run, viewer, now, capacity, *, include_mode=False):
    available = (joinable_tables(model.objects, run, now)
                 .only('code', 'host_position', 'mode', 'room_state', 'updated_at')
                 .annotate(seat_count=Count('seats'))
                 .filter(seat_count__gt=0, seat_count__lt=capacity)
                 .prefetch_related(Prefetch('seats', queryset=seats.select_related('user').order_by('position')))
                 .order_by('-updated_at', '-pk')[:30])
    rooms = []
    for table in available:
        members, bots = waiting_members(table, viewer, now, capacity)
        if not members:
            continue
        host = members.get(table.host_position, next(iter(members.values())))
        summary = dict(code=table.code, host=public_user(host, viewer), count=len(members) + bots)
        if bots:
            summary['bots'] = bots
        if include_mode:
            summary['mode'] = table.mode
        rooms.append(summary)
    return rooms


def same_player(first, second):
    """Two space identities with the same verified contact cannot take two seats."""
    from User.models import account_switch_phone_variants
    if first.pk == second.pk:
        return True
    if (first.phone and second.phone and first.phone_verified_at and second.phone_verified_at
            and account_switch_phone_variants(first.phone) & account_switch_phone_variants(second.phone)):
        return True
    return bool(first.email and second.email and first.email_verified_at and second.email_verified_at
                and first.email.lower() == second.email.lower())


def public_user(user, viewer=None):
    result = user.dictify('user_id', 'name', 'avatar_uri')
    if viewer is not None:
        result['other_space'] = user.space_id != viewer.space_id
    return result


def activity_payload(campaign, user, run):
    return dict(
        key=campaign.key, title=campaign.title, title_en=campaign.title_en, summary=campaign.summary,
        summary_en=campaign.summary_en, theme=campaign.config['mode'], starts_at=run.claimed_at.timestamp(),
        ends_at=run.ends_at.timestamp() if run.ends_at else None, active=run.is_active(),
        assignment_mode=campaign.assignment_mode, duration_seconds=campaign.duration_seconds,
        presentation=presentation(campaign.config), newly_claimed=not run.user_views.filter(user=user).exists(),
        verified=eligible(user), today_earned=False, claimable_points=0, available_points=0, contributed_points=0,
        personal_event_count=0, personal_event_target=0, personal_reward_claimable=False, personal_reward=None,
        space_reward_claimable=None, official_user=None, space_total=0, target=0, milestones=[], awakenings=[],
    )
