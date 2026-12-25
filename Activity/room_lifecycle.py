"""Shared room policies. Mutations run inside the room's row lock."""
from dataclasses import asdict, dataclass, field
from datetime import timedelta

from django.core.cache import cache
from django.db import connection
from django.db.models import Q

from Activity.models import FourPlayerTable, LandlordTable, NumberDuel
from Activity.table_activity import BETWEEN_ROUNDS, ROOM_WAIT, public_user

# Visible rooms and docked rooms poll every 1–3 seconds. Allow several misses.
OFFLINE = 10
GRACE = 30
PLAYING = ('playing', 'bidding', 'doubling')
IDLE = timedelta(minutes=15)


@dataclass
class BotSeat:
    """Virtual seat persisted under the table lock, never a User or an ORM row."""
    position: int
    user_id: int
    ready: bool = True
    trustee: bool = True
    # Dou Dizhu stores individual hands on seats rather than on the board.
    hand: list = field(default_factory=list)
    doubled: bool | None = None
    won: bool = False
    plays: int = 0
    score: int = 0


def member(seat, viewer):
    if isinstance(seat, BotSeat):
        return dict(user_id=seat.user_id, name=f'Bot {seat.position + 1}', avatar_uri=None,
                    bot=True, other_space=False)
    return public_user(seat.user, viewer)


def humans(seats):
    return [s for s in seats.values() if not isinstance(s, BotSeat)]


def load_seats(table):
    seats = {seat.position: seat for seat in table.seats.select_related('user').order_by('position')}
    for data in (table.room_state or {}).get('bots', []):
        bot = BotSeat(**data)
        seats[bot.position] = bot
    return dict(sorted(seats.items()))


def store_bots(table, seats):
    bots = [asdict(s) for s in seats.values() if isinstance(s, BotSeat)]
    if bots:
        table.room_state = {**(table.room_state or {}), 'bots': bots}
    elif table.room_state:
        table.room_state.pop('bots', None)


def assign_host(table, seats):
    positions = [s.position for s in humans(seats)]
    if not positions:
        if table.room_state:
            table.room_state.pop('bots', None)
        seats.clear()
        return False
    if table.host_position not in positions:
        table.host_position = min(positions)
    return True


def age(room, uid, now):
    fallback = room.created_at if isinstance(room, NumberDuel) else room.updated_at
    return heartbeat_age(room.room_state, uid, fallback, now)


def heartbeat_age(state, uid, fallback, now):
    return now.timestamp() - (state or {}).get(str(uid), fallback.timestamp())


def offline(room, uid, now):
    return age(room, uid, now) >= OFFLINE


def expired(room, uid, now):
    return age(room, uid, now) >= OFFLINE + GRACE


def heartbeat(room, uid, now):
    state = room.room_state or {}
    if now.timestamp() - state.get(str(uid), 0) >= 3:
        state[str(uid)] = now.timestamp()
        room.room_state = state
        # Polls must not advance the turn version, deadline or idle cutoff.
        room.save(update_fields=['room_state'])


def sync_seats(table, seats, now, viewer=None):
    if table.status == 'abandoned':
        return
    # Existing rooms from before the first heartbeat-aware release get a grace period.
    if table.room_state is None and seats:
        table.room_state = {str(s.user_id): now.timestamp() for s in seats.values()}
        table.save(update_fields=['room_state'])
    waiting = table.status in BETWEEN_ROUNDS
    changed = False
    for seat in humans(seats):
        pos = seat.position
        uid = seat.user_id
        if expired(table, uid, now):
            if waiting:
                depart(table, seat)
                del seats[pos]
                changed = True
                continue
            if not seat.trustee:
                seat.trustee = True
                seat.save(update_fields=['trustee'])
                turn = table.turn if isinstance(table, LandlordTable) else table.board.get('turn')
                if turn == pos and table.deadline:
                    table.deadline = min(table.deadline, now + timedelta(seconds=2))
                changed = True
        if viewer == uid:
            heartbeat(table, uid, now)
    if changed:
        if not assign_host(table, seats):
            table.status = 'abandoned'
            if isinstance(table, LandlordTable):
                table.finished_at = now
        table.version += 1
        table.save()


def depart(table, seat):
    state = table.room_state or {}
    state.pop(str(seat.user_id), None)
    request = state.get('swap')
    if request and seat.position in (request['source'], request['target']):
        state.pop('swap')
    seat.delete()


def swap_info(table, seats, now):
    request = (table.room_state or {}).get('swap')
    if not request or table.status not in BETWEEN_ROUNDS or request['until'] <= now.timestamp():
        return None
    if request['round'] != table.round_number:
        return None
    for key in ('source', 'target'):
        seat = seats.get(request[key])
        if not seat or seat.pk != request[key + '_id']:
            return None
    return {key: request[key] for key in ('source', 'target')}


def change_seat(table, seats, own, data, capacity, now, invalid):
    if table.status not in BETWEEN_ROUNDS:
        raise invalid
    action, value = data['action'], data.get('value')
    pending = swap_info(table, seats, now)
    state = table.room_state
    if action in ('add_bot', 'remove_bot'):
        if type(value) is not int or not 0 <= value < capacity:
            raise invalid
        if action == 'add_bot':
            if value in seats:
                raise invalid
            # Stable across position compaction and unique even after removal.
            state['bot_seq'] = state.get('bot_seq', 0) + 1
            seats[value] = BotSeat(position=value, user_id=-state['bot_seq'])
        elif isinstance(seats.get(value), BotSeat):
            del seats[value]
        else:
            raise invalid
        store_bots(table, seats)
        return
    if action == 'seat':
        if type(value) is not int or not 0 <= value < capacity or value == own.position:
            raise invalid
        other = seats.get(value)
        if other:
            if isinstance(other, BotSeat) or pending or offline(table, other.user_id, now):
                raise invalid
            state['swap'] = dict(source=own.position, target=value, source_id=own.pk, target_id=other.pk,
                                 until=now.timestamp() + 30, round=table.round_number)
            return
        if pending and own.position in pending.values():
            state.pop('swap')
        source, target = own.position, value
    else:
        if not pending or type(value) is not bool:
            raise invalid
        source, target = pending['source'], pending['target']
        if own.position != target and (value or own.position != source):
            raise invalid
        state.pop('swap')
        if not value:
            return
        # Temporarily occupy the first out-of-range index to respect (table, position).
        seats[target].position = capacity
        seats[target].save(update_fields=['position'])
    mover = seats.pop(source)
    mover.position = target
    mover.save(update_fields=['position'])
    if target in seats:
        seats[source] = seats[target]
        seats[source].position = source
        seats[source].save(update_fields=['position'])
        if table.host_position == target:
            table.host_position = source
        elif table.host_position == source:
            table.host_position = target
    elif table.host_position == source:
        table.host_position = target
    seats[target] = mover


def occupied_tables(now):
    return (Q(status__in=BETWEEN_ROUNDS, updated_at__gt=now - timedelta(seconds=ROOM_WAIT)) |
            Q(status__in=PLAYING, updated_at__gt=now - IDLE))


def guard_entry(user, run, now, busy):
    """Serialize admissions across campaigns, including concurrent first joins."""
    from User.models import User, account_switch_phone_variants
    from Activity.number_duel import NumberDuelService
    identities = Q(pk=user.pk)
    if user.phone and user.phone_verified_at:
        phones = account_switch_phone_variants(user.phone)
        phones |= {p[1:] for p in phones if p.startswith('+86')}
        identities |= Q(phone__in=phones, phone_verified_at__isnull=False)
    members = list(User.objects.filter(identities).values_list('pk', flat=True))
    ids = set(User.objects.filter(pk__in=members).order_by('pk').select_for_update().values_list('pk', flat=True))
    active = Q(run__ends_at__isnull=True) | Q(run__ends_at__gt=now)
    for model in (LandlordTable, FourPlayerTable):
        rows = model.objects.filter(active, occupied_tables(now), seats__user_id__in=ids)
        for table in rows:
            members = set(table.seats.values_list('user_id', flat=True)) & ids
            if table.run.campaign_id == run.campaign_id:
                members.discard(user.pk)  # existing service handles own reconnect
            if not members:
                continue
            if table.status in BETWEEN_ROUNDS:
                table = model.objects.select_for_update().get(pk=table.pk)
                seats = {s.position: s for s in table.seats.all()}
                sync_seats(table, seats, now)
                if not any(s.user_id in members for s in seats.values()):
                    continue
            raise busy
    duels = NumberDuel.objects.filter(active, Q(host_id__in=ids) | Q(guest_id__in=ids)).exclude(status='finished')
    for duel in duels.select_for_update():
        if duel.run.campaign_id == run.campaign_id and user.pk in (duel.host_id, duel.guest_id):
            continue
        NumberDuelService.expire(duel)
        if duel.status != 'finished':
            raise busy


def playing_games(user_ids, now):
    # Share only the campaign, never the room code, seats or originating space.
    key = 'activity:playing-campaigns:v2'
    users = None if connection.in_atomic_block else cache.get(key)
    if users is None:
        users = {}
        active = Q(run__campaign__enabled=True) & (Q(run__ends_at__isnull=True) | Q(run__ends_at__gt=now))
        fields = ('run__campaign__key', 'run__campaign__title', 'run__campaign__title_en')
        for model in (LandlordTable, FourPlayerTable):
            rooms = model.objects.filter(active, occupied_tables(now))
            rows = rooms.values_list('seats__user_id', 'status', 'room_state', 'updated_at', *fields)
            for uid, status, state, updated, *game in rows:
                if uid and (status in PLAYING or heartbeat_age(state, uid, updated, now) < OFFLINE + GRACE):
                    users[uid] = game
        duels = NumberDuel.objects.filter(active, deadline__gt=now).exclude(status='finished')
        for duel in duels.select_related('run__campaign').only(
                'status', 'host_id', 'guest_id', 'created_at', 'room_state', *fields):
            campaign = duel.run.campaign
            for player in (duel.host_id, duel.guest_id):
                if player and (duel.status == 'playing' or not expired(duel, player, now)):
                    users[player] = [campaign.key, campaign.title, campaign.title_en]
        if not connection.in_atomic_block:
            cache.set(key, users, 2)
    return {uid: dict(key=users[uid][0], title=users[uid][1], title_en=users[uid][2])
            for uid in user_ids if uid in users}


def playing_game(uid, now):
    return playing_games([uid], now).get(uid)


def gaming(uid, now):
    return playing_game(uid, now) is not None
