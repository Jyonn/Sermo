"""Shared server-owned room lifecycle for tabletop activities."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from smartdjango import Code, Error

from Activity import holdem, hongzhong, mahjong, relay, shuangkou, room_lifecycle as rooms_policy
from Activity.card_game import FORCED_PASS_TIME
from Activity.models import FourPlayerResult, FourPlayerSeat, FourPlayerTable
from Activity.table_activity import (BETWEEN_ROUNDS, FOUR_PLAYER_MODES, ROOM_WAIT, activity_run, eligible,
                                     forfeit_scores, new_room, joinable_tables, room_code, same_player, waiting_tables)


@Error.register
class FourPlayerErrors:
    CLOSED = Error(_('This space has not opened this game'), code=Code.Forbidden)
    ACCOUNT = Error(_('A verified account is required'), code=Code.Forbidden)
    IDENTITY = Error(_('This verified identity is already seated'), code=Code.BadRequest)
    TABLE = Error(_('This table is full or no longer available'), code=Code.BadRequest)
    BUSY = Error(_('Finish or leave your current table first'), code=Code.BadRequest)
    TURN = Error(_('It is not your turn'), code=Code.BadRequest)
    CARDS = Error(_('Choose a legal play'), code=Code.BadRequest)
    INVALID = Error(_('Invalid table action'), code=Code.BadRequest)


ENGINES = {'shuangkou': shuangkou, 'mahjong': mahjong, 'relay': relay, 'holdem': holdem}
LIVE = (*BETWEEN_ROUNDS, 'playing')
WAIT = timedelta(seconds=ROOM_WAIT)
IDLE = timedelta(minutes=15)
TURN = timedelta(seconds=35)
CALL = timedelta(seconds=8)
AUTOMATIC = timedelta(seconds=2)
HAND_BREAK = timedelta(seconds=8)


def _seats(table):
    return rooms_policy.load_seats(table)


def _touch(table):
    table.version += 1
    table.save()


def _run(key, user, lock=False):
    run = activity_run(key, user, FOUR_PLAYER_MODES, lock=lock)
    if not run:
        raise FourPlayerErrors.CLOSED
    if not eligible(user):
        raise FourPlayerErrors.ACCOUNT
    return run


def _code(value):
    code = room_code(value)
    if code is None:
        raise FourPlayerErrors.TABLE
    return code


def _capacity(key):
    return getattr(ENGINES[key], 'MAX_PLAYERS', 4)


def _can_start(key, seats):
    minimum = getattr(ENGINES[key], 'MIN_PLAYERS', 4)
    return minimum <= len(seats) <= _capacity(key) and all(
        seat.ready and eligible(seat.user) for seat in rooms_policy.humans(seats))


def _in_round(board, seat):
    return board and seat.position < len(board['players']) and board['players'][seat.position] == seat.user_id


def _public_board(key, table, own):
    board = table.board
    if not board:
        return None
    playing = table.status == 'playing'
    same_player = _in_round(board, own)
    hand = board['hands'][own.position] if same_player else []
    common = dict(hand=hand, turn=board['turn'], winners=board['winners'], outcome=board['outcome'],
                  forfeited_position=board.get('forfeited_position'))
    if key == 'relay':
        return dict(**common, **relay.visible(board, hand))
    if key == 'holdem':
        return dict(**common, **holdem.visible(board, own.position))
    if key == 'shuangkou':
        previous = shuangkou.classify(board['last'], table.mode) if playing else None
        your_turn = playing and board['turn'] == own.position
        can_play = your_turn and not own.trustee
        suggested = shuangkou.hint(hand, previous, table.mode) if your_turn else []
        return dict(**common, last=board['last'], last_player=board['last_player'], last_pattern=board['last_pattern'],
                    can_pass=can_play and bool(board['last']), passed=board['passed'],
                    must_pass=your_turn and previous is not None and not suggested,
                    suggested=suggested if can_play else [],
                    placements=board['placements'], opening=board['opening'], contributions=board['contributions'])
    pending = board['pending']
    own_key = str(own.position)
    choices = None
    if pending and own_key in pending['offers'] and own_key not in pending['votes'] and not own.trustee:
        choices = pending['offers'][own_key]
    win = board.get('win') if table.status == 'finished' else None
    winner = win['position'] if win else None
    visible_melds = [[dict(kind=meld['kind'], tiles=(meld['tiles'] if position == winner
                      or (position == own.position and same_player)
                      or meld['kind'] != 'concealed_kong' else [None] * 4)) for meld in melds]
                     for position, melds in enumerate(board['melds'])]
    if playing and same_player and not pending and board.get('mode') == 'hongzhong':
        visible = [tile for row in board['rivers'] for tile in row]
        visible.extend(tile for row in visible_melds for group in row for tile in group['tiles'])
        common['waits'] = hongzhong.waits(hand, visible)
    return dict(**common, drawn=board['drawn'] if board['turn'] == own.position else None, dealer=board['dealer'],
                wall_count=len(board['wall']), rivers=board['rivers'], melds=visible_melds,
                last_discard=board.get('last_discard'),
                win=dict(**win, hand=board['hands'][winner]) if win else None,
                own_choices=mahjong.own_choices(board, own.position) if playing and not own.trustee else [],
                pending=dict(source=pending['source'], tile=pending['tile'], kind=pending['kind'],
                             decision=board['decision'], choices=choices) if pending else None)


def _snapshot(key, table, seats, user, now):
    from Activity.quick_voice import visible_voice
    own = next(seat for seat in seats.values() if seat.user_id == user.pk)
    board = table.board
    return dict(code=table.code, status=table.status, mode=table.mode, version=table.version, round=table.round_number,
                supported_modes=list(ENGINES[key].MODES),
                host=table.host_position, your_seat=own.position, server_now=now.timestamp(),
                quick_voice=visible_voice(table, [seat.user_id for seat in rooms_policy.humans(seats) if eligible(seat.user)], user.pk, now),
                deadline=table.deadline.timestamp() if table.deadline else None,
                can_start=table.status in BETWEEN_ROUNDS and own.position == table.host_position and _can_start(key, seats),
                swap=rooms_policy.swap_info(table, seats, now),
                practice=any(uid < 0 for uid in board.get('players', [])),
                seats=[dict(position=seat.position, member=rooms_policy.member(seat, user), ready=seat.ready, trustee=seat.trustee,
                            offline=seat.user_id > 0 and rooms_policy.offline(table, seat.user_id, now),
                            remaining=len(board['hands'][seat.position]) if _in_round(board, seat) else 0,
                            score=(board.get('totals', board['scores']) if table.status == 'finished'
                                   else board['scores'])[seat.position] if _in_round(board, seat)
                            and board['scores'] is not None else None) for seat in seats.values()],
                board=_public_board(key, table, own))


def _must_pass(key, table):
    if key != 'shuangkou' or not table.board['last']:
        return False
    board = table.board
    previous = shuangkou.classify(board['last'], table.mode)
    return not shuangkou.hint(board['hands'][board['turn']], previous, table.mode)


def _schedule(key, table, seats, now):
    board = table.board
    if board.get('pending'):
        duration = CALL
    elif seats[board['turn']].trustee:
        duration = AUTOMATIC
    elif _must_pass(key, table):
        duration = FORCED_PASS_TIME
    else:
        duration = TURN
    table.deadline = now + duration


def _resolve_move(key, table, seats, now, previous_decision=None):
    board = table.board
    if key == 'mahjong' and (pending := board.get('pending')):
        # Bots claim immediately without shortening the human response window.
        for pos, options in pending['offers'].items():
            if isinstance(seats[int(pos)], rooms_policy.BotSeat) and pos not in pending['votes']:
                mahjong.vote(board, int(pos), 0 if options else -1, board['decision'])
    if board['scores'] is not None:
        if key == 'holdem':
            survivors = holdem.survivors(board)
            if len(survivors) > 1:
                table.deadline = now + HAND_BREAK
                _touch(table)
                return
            board.update(champion=survivors[0], winners=survivors)
        table.status, table.deadline = 'finished', None
        if any(uid < 0 for uid in board['players']):
            _touch(table)
            return
        FourPlayerResult.objects.bulk_create([
            FourPlayerResult(table=table, user_id=user_id, round_number=table.round_number,
                             mode=table.mode, score=board.get('totals', board['scores'])[position],
                             won=position in board['winners'], finished_at=now)
            for position, user_id in enumerate(board['players'])
            if board['outcome'] != 'forfeit' or board['scores'][position] != 0
        ])
    elif not board.get('pending') or board['decision'] != previous_decision:
        _schedule(key, table, seats, now)
    _touch(table)


def _close(table):
    table.status, table.deadline, table.board = 'abandoned', None, {}
    _touch(table)


def _tick(key, table, seats, now):
    if table.status in BETWEEN_ROUNDS and table.updated_at <= now - WAIT:
        _close(table)
    if table.status != 'playing':
        return
    missing = set(range(len(table.board['players']))) - seats.keys()
    if key == 'holdem':
        if 'withdrawn' not in table.board:
            table.board['withdrawn'] = sorted(missing.intersection(table.board['folded']))
        missing.difference_update(table.board['withdrawn'])
    if (table.updated_at <= now - IDLE or missing
            or any(not eligible(s.user) for s in rooms_policy.humans(seats))
            or any(not _in_round(table.board, seat) for seat in seats.values())):
        _close(table)
    elif table.deadline and table.deadline <= now:
        if key == 'holdem' and table.board['scores'] is not None:
            table.board = holdem.next_hand(table.board)
            _resolve_move(key, table, seats, now)
            return
        turn = table.board['turn']
        if _must_pass(key, table):
            shuangkou.play(table.board, turn, [], table.mode)
            _resolve_move(key, table, seats, now)
            return
        if turn is not None and not seats[turn].trustee:
            seats[turn].trustee = True
            seats[turn].save(update_fields=['trustee'])
        if key == 'shuangkou':
            shuangkou.automatic(table.board, table.mode)
        elif key == 'holdem' and isinstance(seats[turn], rooms_policy.BotSeat):
            holdem.bot_turn(table.board)
        else:
            ENGINES[key].automatic(table.board)
        _resolve_move(key, table, seats, now)


def _active(run, user):
    return FourPlayerTable.objects.select_for_update().filter(run__campaign_id=run.campaign_id, seats__user=user, status__in=LIVE).first()


@transaction.atomic
def lobby(key, user, code=None):
    run = _run(key, user)
    mode = run.campaign.config['mode']
    now = timezone.now()
    if code:
        table = FourPlayerTable.objects.select_for_update().filter(run__campaign_id=run.campaign_id, seats__user=user, code=_code(code)).first()
    else:
        table = _active(run, user)
    current = None
    if table:
        seats = _seats(table)
        _tick(mode, table, seats, now)
        rooms_policy.sync_seats(table, seats, now, user.pk)
        if any(s.user_id == user.pk for s in seats.values()):
            current = _snapshot(mode, table, seats, user, now)
    rooms = []
    if not current or current['status'] == 'abandoned':
        rooms = waiting_tables(FourPlayerTable, FourPlayerSeat.objects, run, user, now,
                               _capacity(mode), include_mode=True)
    return dict(table=current, rooms=rooms)


def _join(key, run, user, code, now):
    rooms_policy.guard_entry(user, run, now, FourPlayerErrors.BUSY)
    current = _active(run, user)
    if current:
        seats = _seats(current)
        _tick(key, current, seats, now)
        rooms_policy.sync_seats(current, seats, now, user.pk)
        if current.status in LIVE and any(s.user_id == user.pk for s in seats.values()):
            if code and code != current.code:
                raise FourPlayerErrors.BUSY
            return current, seats
    table = (joinable_tables(FourPlayerTable.objects.select_for_update(), run, now).filter(code=code).first()
             if code else new_room(FourPlayerTable, run=run, mode=ENGINES[key].MODES[0]))
    if not table:
        raise FourPlayerErrors.TABLE
    seats = _seats(table)
    rooms_policy.sync_seats(table, seats, now)
    for position in [s.position for s in rooms_policy.humans(seats) if not eligible(s.user)]:
        seats.pop(position).delete()
    if (code and not rooms_policy.humans(seats)) or len(seats) >= _capacity(key):
        raise FourPlayerErrors.TABLE
    if any(same_player(user, seat.user) for seat in rooms_policy.humans(seats)):
        raise FourPlayerErrors.IDENTITY
    position = min(set(range(_capacity(key))) - set(seats))
    seats[position] = FourPlayerSeat.objects.create(table=table, user=user, position=position)
    rooms_policy.heartbeat(table, user.pk, now)
    rooms_policy.assign_host(table, seats)
    _touch(table)
    return table, seats


def _start(key, table, seats, now):
    board = table.board
    dealer = board['winners'][0] if board.get('winners') else board.get('dealer', table.host_position)
    if key in ('relay', 'holdem'):
        # Compact in order so each moved seat lands on a vacancy between rounds.
        if dealer not in seats or (board and not _in_round(board, seats[dealer])):
            dealer = table.host_position
        order = sorted(seats)
        table.host_position = order.index(table.host_position)
        if key == 'holdem' and board:
            dealer = next((s for s in order if s > board['button']), order[0])
        table.board = ENGINES[key].start(table.mode, order.index(dealer), len(order))
        for position, old in enumerate(order):
            if position != old:
                seat = seats[position] = seats.pop(old)
                seat.position = position
                if not isinstance(seat, rooms_policy.BotSeat):
                    seat.save(update_fields=['position'])
        rooms_policy.store_bots(table, seats)
    else:
        table.board = ENGINES[key].start(table.mode, dealer)
    table.board['players'] = [seats[position].user_id for position in range(len(seats))]
    table.status = 'playing'
    table.round_number += 1
    players = rooms_policy.humans(seats)
    for seat in players:
        seat.ready = seat.trustee = False
    FourPlayerSeat.objects.bulk_update(players, ['ready', 'trustee'])
    _schedule(key, table, seats, now)
    _touch(table)


@transaction.atomic
def act(key, user, data):
    run = _run(key, user, lock=True)
    key = run.campaign.config['mode']
    if not isinstance(data, dict):
        raise FourPlayerErrors.INVALID
    action = data.get('action')
    now = timezone.now()
    if action in ('create', 'join'):
        table, seats = _join(key, run, user, _code(data.get('code')) if action == 'join' else None, now)
        return dict(table=_snapshot(key, table, seats, user, now))
    table = FourPlayerTable.objects.select_for_update().filter(run__campaign_id=run.campaign_id, code=_code(data.get('code')), seats__user=user).first()
    if not table:
        raise FourPlayerErrors.TABLE
    seats = _seats(table)
    own = next(seat for seat in seats.values() if seat.user_id == user.pk)
    _tick(key, table, seats, now)
    rooms_policy.sync_seats(table, seats, now, user.pk)
    if own.pk is None:
        return dict(table=None, changed=True)
    if (table.status not in LIVE or type(data.get('version')) is not int or data.get('round') != table.round_number
            or (action == 'ready' and data.get('mode', table.mode) != table.mode)
            or (action == 'claim' and (table.status != 'playing' or not table.board.get('pending')
                                      or data.get('decision') != table.board['decision']))
            or (action not in ('claim', 'ready', 'trustee', 'leave') and data['version'] != table.version)):
        return dict(table=_snapshot(key, table, seats, user, now), changed=True)
    position = own.position
    value = data.get('value')
    if action == 'leave':
        if table.status == 'playing' and key == 'holdem':
            old_turn = table.board['turn']
            holdem.withdraw(table.board, position)
            if table.board['turn'] != old_turn or (old_turn is None and len(holdem.survivors(table.board)) == 1):
                _resolve_move(key, table, seats, now)
        elif table.status == 'playing':
            opponents = [seat for seat in seats if seat != position and (key != 'shuangkou' or seat % 2 != position % 2)]
            scores = forfeit_scores(seats, position, opponents)
            table.board.update(outcome='forfeit', forfeited_position=position, turn=None, pending=None,
                               winners=opponents, scores=[scores[seat] for seat in range(len(seats))])
            _resolve_move(key, table, seats, now)
        rooms_policy.depart(table, own)
        seats.pop(position)
        if not rooms_policy.assign_host(table, seats):
            _close(table)
        else:
            _touch(table)
        return dict(table=None)
    if table.status in BETWEEN_ROUNDS:
        if action in ('seat', 'swap', 'add_bot', 'remove_bot'):
            rooms_policy.change_seat(table, seats, own, data, _capacity(key), now, FourPlayerErrors.INVALID)
            _touch(table)
        elif action == 'ready' and type(value) is bool:
            own.ready = value
            own.save(update_fields=['ready'])
            _touch(table)
        elif action == 'start' and position == table.host_position and _can_start(key, seats):
            _start(key, table, seats, now)
        elif action == 'mode' and position == table.host_position and value in ENGINES[key].MODES:
            if table.mode != value:
                table.mode = value
                _touch(table)
        else:
            raise FourPlayerErrors.INVALID
    elif key == 'holdem' and (table.board['turn'] is None or not table.board['hands'][position]):
        raise FourPlayerErrors.TURN
    elif action == 'trustee' and type(value) is bool:
        own.trustee = value
        own.save(update_fields=['trustee'])
        if table.board['turn'] == position:
            _schedule(key, table, seats, now)
        _touch(table)
    elif own.trustee:
        raise FourPlayerErrors.TURN
    else:
        _game_action(key, table, seats, position, action, data, now)
    return dict(table=_snapshot(key, table, seats, user, now))


def _game_action(key, table, seats, position, action, data, now):
    board = table.board
    previous_decision = board.get('decision') if board.get('pending') else None
    try:
        if key == 'shuangkou' and action in ('play', 'pass'):
            cards = data.get('cards') if action == 'play' else []
            if not isinstance(cards, list) or (action == 'play' and not cards):
                raise ValueError('cards')
            shuangkou.play(board, position, cards, table.mode)
        elif key == 'holdem' and action in ('check', 'fold', 'call', 'raise'):
            holdem.move(board, position, action, data.get('amount'))
        elif key == 'relay' and action in ('relay_call', 'relay_catch'):
            relay.call(board, position, action)
            _touch(table)
            return
        elif key == 'relay' and action in ('relay_play', 'relay_draw', 'relay_pass'):
            relay.move(board, position, action, data.get('card'), data.get('lane'),
                       data.get('color'), data.get('declare'))
        elif key == 'mahjong' and action == 'discard':
            mahjong.discard(board, position, data.get('tile'))
        elif key == 'mahjong' and action == 'mahjong_action':
            mahjong.own_action(board, position, data.get('index'))
        elif key == 'mahjong' and action == 'claim':
            mahjong.vote(board, position, data.get('index'), data.get('decision'))
        else:
            raise FourPlayerErrors.INVALID
    except ValueError as error:
        raise FourPlayerErrors.TURN if str(error) == 'turn' else FourPlayerErrors.CARDS
    _resolve_move(key, table, seats, now, previous_decision)
