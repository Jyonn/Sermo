"""Verified, space-local tables. Hands and turn resolution stay on the server."""
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from smartdjango import Code, Error

from Activity.card_game import DECK_SIZE, FORCED_PASS_TIME, advance_trick, automatic_play, card_rank, distribute, next_position
from Activity.game_leaderboard import annual_rankings
from Activity.landlord_rules import beats, classify, hint
from Activity import room_lifecycle as rooms_policy
from Activity.models import LandlordRoundResult, LandlordSeat, LandlordTable
from Activity.quick_voice import visible_voice
from Activity.table_activity import ROOM_WAIT, activity_payload, activity_run, eligible, forfeit_scores, new_room, joinable_tables, room_code, same_player, waiting_tables


@Error.register
class LandlordErrors:
    CLOSED = Error(_('This space has not opened Dou Dizhu'), code=Code.Forbidden)
    ACCOUNT = Error(_('A verified account is required'), code=Code.Forbidden)
    IDENTITY = Error(_('This verified identity is already seated'), code=Code.BadRequest)
    TABLE = Error(_('This table is full or no longer available'), code=Code.BadRequest)
    BUSY = Error(_('Finish or leave your current table first'), code=Code.BadRequest)
    TURN = Error(_('It is not your turn'), code=Code.BadRequest)
    CARDS = Error(_('Choose a legal combination that beats the previous play'), code=Code.BadRequest)
    INVALID = Error(_('Invalid table action'), code=Code.BadRequest)


class LandlordService:
    KEY = 'landlord'
    MODE = 'landlord'
    STATUS = LandlordTable.Status
    BETWEEN_ROUNDS = (STATUS.WAITING, STATUS.FINISHED)
    IN_ROUND = (STATUS.BIDDING, STATUS.DOUBLING, STATUS.PLAYING)
    LIVE = (*BETWEEN_ROUNDS, *IN_ROUND)
    WAIT_LIMIT = timedelta(seconds=ROOM_WAIT)
    IDLE_LIMIT = timedelta(minutes=15)
    BID_TIME = timedelta(seconds=30)
    DOUBLE_TIME = timedelta(seconds=12)
    PLAY_TIME = timedelta(seconds=45)
    TRUSTEE_TIME = timedelta(seconds=2)
    MODES = ('classic', 'no_shuffle')

    eligible = staticmethod(eligible)
    activity_payload = staticmethod(activity_payload)

    @classmethod
    def run(cls, key, user, lock=False):
        run = activity_run(key, user, (cls.MODE,), lock=lock)
        if run is None:
            raise LandlordErrors.CLOSED
        return run

    @staticmethod
    def _seats(table):
        return rooms_policy.load_seats(table)

    @staticmethod
    def _save_seats(table, seats, fields):
        LandlordSeat.objects.bulk_update(rooms_policy.humans(seats), fields)
        rooms_policy.store_bots(table, seats)

    @classmethod
    def _table_payload(cls, table, seats, user, now):
        own = next(seat for seat in seats.values() if seat.user_id == user.pk)
        your_turn = own.position == table.turn
        your_play = your_turn and table.status == cls.STATUS.PLAYING
        suggested = hint(own.hand, table.last_cards) if your_play else []
        best_bid = max((bid for bid in table.bids if bid is not None), default=0)
        return dict(
            code=table.code, status=table.status, version=table.version, your_seat=own.position,
            host=table.host_position, round=table.round_number,
            mode=table.mode, practice=bool((table.room_state or {}).get('practice_round')),
            turn=table.turn, landlord=table.landlord, winner=table.winner, hand=own.hand,
            forfeited_position=table.forfeited_position, last_cards=table.last_cards,
            swap=rooms_policy.swap_info(table, seats, now),
            ready_count=len(seats), seats=[
                dict(position=position, member=rooms_policy.member(seat, user), remaining=len(seat.hand), won=seat.won,
                     offline=seat.user_id > 0 and rooms_policy.offline(table, seat.user_id, now),
                     doubled=seat.doubled, trustee=seat.trustee, score=seat.score, ready=seat.ready)
                for position, seat in seats.items()
            ],
            bottom_cards=table.bottom_cards if table.landlord is not None else [],
            bids=table.bids, moves=table.moves, last_player=table.last_player,
            deadline=table.deadline.timestamp() if table.deadline else None,
            server_now=now.timestamp(),
            quick_voice=visible_voice(table, [seat.user_id for seat in rooms_policy.humans(seats) if cls.eligible(seat.user)], user.pk, now),
            can_start=table.status == cls.STATUS.FINISHED and own.position == table.host_position
            and len(seats) == 3 and all(seat.ready for seat in seats.values()),
            base=best_bid, multiplier=table.multiplier, spring=table.spring,
            bid_options=[0, *range(best_bid + 1, 4)] if your_turn and table.status == cls.STATUS.BIDDING else [],
            can_pass=your_play and bool(table.last_cards),
            must_pass=your_play and bool(table.last_cards) and not suggested,
            suggested_cards=suggested,
        )

    @classmethod
    def _touch(cls, table):
        table.version += 1
        table.save()

    @classmethod
    def _set_turn(cls, table, position, seats, now, duration):
        table.turn = position
        seat = seats[position]
        if seat.trustee:
            duration = cls.TRUSTEE_TIME
        elif cls._must_pass(table, seat):
            duration = FORCED_PASS_TIME
        table.deadline = now + duration

    @classmethod
    def _must_pass(cls, table, seat):
        return table.status == cls.STATUS.PLAYING and bool(table.last_cards) and not hint(seat.hand, table.last_cards)

    @classmethod
    def _deal(cls, table, seats, first_bidder, now, *, rematch=False):
        previous = table.deck_order or []
        if table.mode == 'no_shuffle' and len(previous) == DECK_SIZE:
            cut = 1 + secrets.SystemRandom().randrange(DECK_SIZE - 1)
            deck = previous[cut:] + previous[:cut]
        else:
            deck = list(range(DECK_SIZE))
            secrets.SystemRandom().shuffle(deck)
        table.deck_order = deck
        hands, bottom = distribute(deck, 3, 17)
        for position, seat in seats.items():
            seat.hand = hands[position]
            bot = isinstance(seat, rooms_policy.BotSeat)
            seat.ready, seat.won = bot, False
            seat.doubled = False if bot else None
            seat.score = seat.plays = 0
            if rematch:
                seat.trustee = bot
        table.room_state = {**(table.room_state or {}), 'practice_round': any(s.user_id < 0 for s in seats.values())}
        cls._save_seats(table, seats, ['hand', 'ready', 'won', 'doubled', 'score', 'plays', 'trustee'])
        if rematch:
            table.round_number += 1
        table.status = cls.STATUS.BIDDING
        table.first_bidder = first_bidder
        table.bottom_cards = bottom
        table.bids = [None, None, None]
        table.moves = [None, None, None]
        table.last_cards = []
        table.landlord = table.winner = table.last_player = table.finished_at = None
        table.forfeited_position = None
        table.multiplier, table.spring = 1, False
        cls._set_turn(table, first_bidder, seats, now, cls.BID_TIME)
        cls._touch(table)

    @classmethod
    def _bid(cls, table, seats, value, now):
        table.bids[table.turn] = value
        best = max(bid for bid in table.bids if bid is not None)
        if best == 3 or None not in table.bids:
            if best == 0:
                if all(seat.trustee for seat in seats.values()):
                    cls._abandon(table, now)
                else:
                    cls._deal(table, seats, next_position(table.first_bidder, 3), now)
                return
            table.landlord = table.bids.index(best)
            landlord = seats[table.landlord]
            landlord.hand = sorted([*landlord.hand, *table.bottom_cards], key=card_rank)
            if isinstance(landlord, rooms_policy.BotSeat):
                rooms_policy.store_bots(table, seats)
            else:
                landlord.save(update_fields=['hand'])
            table.status, table.turn = cls.STATUS.DOUBLING, None
            table.deadline = now + cls.DOUBLE_TIME
        else:
            cls._set_turn(table, next_position(table.turn, 3), seats, now, cls.BID_TIME)
        cls._touch(table)

    @classmethod
    def _finish_doubling(cls, table, seats, now):
        pending = [seat for seat in seats.values() if seat.doubled is None]
        for seat in pending:
            seat.doubled = False
        if pending:
            LandlordSeat.objects.bulk_update(pending, ['doubled'])
        table.status = cls.STATUS.PLAYING
        cls._set_turn(table, table.landlord, seats, now, cls.PLAY_TIME)
        cls._touch(table)

    @classmethod
    def _settle(cls, table, seats, winner, now):
        table.status, table.winner, table.finished_at = cls.STATUS.FINISHED, winner, now
        table.turn = table.deadline = None
        landlord = seats[table.landlord]
        farmers = [seat for seat in seats.values() if seat.position != table.landlord]
        landlord.won = landlord.position == winner
        table.spring = (all(seat.plays == 0 for seat in farmers) if landlord.won else landlord.plays == 1)
        if table.spring:
            table.multiplier *= 2
        base = (max((bid for bid in table.bids if bid is not None), default=1) or 1) * table.multiplier
        for farmer in farmers:
            farmer.won = not landlord.won
            farmer.score = base * (2 if landlord.doubled else 1) * (2 if farmer.doubled else 1) * (1 if farmer.won else -1)
        landlord.score = -sum(farmer.score for farmer in farmers)
        cls._record_result(table, seats, now)

    @staticmethod
    def _record_result(table, seats, now):
        LandlordService._save_seats(table, seats, ['won', 'score'])
        if (table.room_state or {}).get('practice_round') or any(s.user_id < 0 for s in seats.values()):
            return
        LandlordRoundResult.objects.bulk_create([
            LandlordRoundResult(table=table, user_id=seat.user_id, round_number=table.round_number,
                                score=seat.score, won=seat.won, finished_at=now)
            for seat in seats.values() if table.forfeited_position is None or seat.score != 0
        ])

    @classmethod
    def _forfeit(cls, table, seats, quitter, now):
        opponents = [position for position in seats if position != quitter and
                     (table.landlord is None or table.landlord in (quitter, position))]
        scores = forfeit_scores(seats, quitter, opponents)
        table.status, table.finished_at = cls.STATUS.FINISHED, now
        table.turn = table.deadline = None
        table.winner, table.forfeited_position = opponents[0], quitter
        for position, seat in seats.items():
            seat.score, seat.won = scores[position], position in opponents
        cls._record_result(table, seats, now)

    @staticmethod
    def _bomb(cards):
        combination = classify(cards)
        return combination is not None and combination.kind in ('bomb', 'rocket')

    @classmethod
    def _play(cls, table, seats, cards, now, automatic=False):
        seat = seats[table.turn]
        if cards:
            chosen = set(cards)
            if table.deck_order:
                table.deck_order = [card for card in table.deck_order if card not in chosen] + cards
            seat.hand = [card for card in seat.hand if card not in chosen]
            seat.plays += 1
            if isinstance(seat, rooms_policy.BotSeat):
                rooms_policy.store_bots(table, seats)
            else:
                seat.save(update_fields=['hand', 'plays'])
            if cls._bomb(cards):
                table.multiplier *= 2
            table.last_cards, table.last_player = cards, seat.position
        table.moves[seat.position] = dict(cards=cards, automatic=automatic)
        if not seat.hand:
            cls._settle(table, seats, seat.position, now)
        else:
            following, resets = advance_trick(seat.position, table.last_player, 3)
            if resets:
                table.last_cards, table.last_player = [], None
                table.moves = [None, None, None]
            cls._set_turn(table, following, seats, now, cls.PLAY_TIME)
        cls._touch(table)

    @classmethod
    def _abandon(cls, table, now):
        table.status, table.finished_at = cls.STATUS.ABANDONED, now
        table.turn = table.deadline = None
        cls._touch(table)

    @classmethod
    def _advance(cls, table, seats, now):
        if table.status not in cls.LIVE:
            return
        if table.status in cls.BETWEEN_ROUNDS:
            if table.updated_at <= now - cls.WAIT_LIMIT:
                cls._abandon(table, now)
            return
        if len(seats) != 3 or any(not cls.eligible(seat.user) for seat in rooms_policy.humans(seats)) or table.updated_at <= now - cls.IDLE_LIMIT:
            cls._abandon(table, now)
        elif table.deadline and table.deadline <= now:
            if table.status == cls.STATUS.DOUBLING:
                cls._finish_doubling(table, seats, now)
                return
            seat = seats[table.turn]
            if cls._must_pass(table, seat):
                cls._play(table, seats, [], now, automatic=True)
                return
            if not seat.trustee:
                seat.trustee = True
                seat.save(update_fields=['trustee'])
            if table.status == cls.STATUS.BIDDING:
                bid = 0
                if isinstance(seat, rooms_policy.BotSeat):
                    # Open at one so a practice table cannot loop through all-pass deals.
                    strength = sum(card_rank(card) >= 12 for card in seat.hand)
                    offer = 3 if strength >= 4 else 2 if strength >= 3 else 1
                    if offer > max((b or 0 for b in table.bids), default=0):
                        bid = offer
                cls._bid(table, seats, bid, now)
                return
            teammate_leads = table.last_player is not None and table.landlord not in (seat.position, table.last_player)
            cards = automatic_play(seat.hand, table.last_cards, hint, teammate_leads=teammate_leads, save=cls._bomb)
            cls._play(table, seats, cards, now, automatic=True)

    @classmethod
    def _active(cls, run, user):
        return LandlordTable.objects.select_for_update().filter(run__campaign_id=run.campaign_id, seats__user=user, status__in=cls.LIVE).first()

    @classmethod
    def _code(cls, value):
        code = room_code(value)
        if not code:
            raise LandlordErrors.TABLE
        return code

    @classmethod
    def _new_table(cls, run):
        return new_room(LandlordTable, run=run)

    @classmethod
    @transaction.atomic
    def lobby(cls, key, user, code=None):
        run = cls.run(key, user)
        if not cls.eligible(user):
            raise LandlordErrors.ACCOUNT
        now = timezone.now()
        tables = LandlordTable.objects.select_for_update().filter(run__campaign_id=run.campaign_id, seats__user=user)
        table = tables.filter(code=cls._code(code)).first() if code else tables.filter(status__in=cls.LIVE).first()
        current = None
        if table:
            seats = cls._seats(table)
            cls._advance(table, seats, now)
            rooms_policy.sync_seats(table, seats, now, user.pk)
            if any(s.user_id == user.pk for s in seats.values()):
                current = cls._table_payload(table, seats, user, now)
        rooms = []
        if not current or current['status'] == 'abandoned':
            rooms = waiting_tables(LandlordTable, LandlordSeat.objects.defer('hand'), run, user, now, 3)
        return dict(table=current, rooms=rooms)

    @classmethod
    @transaction.atomic
    def act(cls, key, user, data):
        if not isinstance(data, dict):
            raise LandlordErrors.INVALID
        run = cls.run(key, user, lock=True)
        if not cls.eligible(user):
            raise LandlordErrors.ACCOUNT
        action = data.get('action')
        now = timezone.now()
        if action in ('create', 'join'):
            code = cls._code(data.get('code')) if action == 'join' else None
            rooms_policy.guard_entry(user, run, now, LandlordErrors.BUSY)
            current = cls._active(run, user)
            if current:
                seats = cls._seats(current)
                cls._advance(current, seats, now)
                rooms_policy.sync_seats(current, seats, now, user.pk)
                if current.status in cls.LIVE and any(s.user_id == user.pk for s in seats.values()):
                    if code and code != current.code:
                        raise LandlordErrors.BUSY
                    return dict(table=cls._table_payload(current, seats, user, now))
            table = (joinable_tables(LandlordTable.objects.select_for_update(), run, now).filter(code=code).first()
                     if code else cls._new_table(run))
            if table is None:
                raise LandlordErrors.TABLE
            seats = cls._seats(table)
            rooms_policy.sync_seats(table, seats, now)
            for position in [s.position for s in rooms_policy.humans(seats) if not cls.eligible(s.user)]:
                seats.pop(position).delete()
            if (code and not rooms_policy.humans(seats)) or len(seats) >= 3:
                raise LandlordErrors.TABLE
            if any(same_player(user, seat.user) for seat in rooms_policy.humans(seats)):
                raise LandlordErrors.IDENTITY
            position = min(set(range(3)) - set(seats))
            seats[position] = LandlordSeat.objects.create(table=table, user=user, position=position)
            rooms_policy.heartbeat(table, user.pk, now)
            rooms_policy.assign_host(table, seats)
            if len(seats) == 3 and table.status == cls.STATUS.WAITING:
                cls._deal(table, seats, secrets.randbelow(3), now)
            else:
                cls._touch(table)
            return dict(table=cls._table_payload(table, seats, user, now))
        if action not in ('bid', 'double', 'trustee', 'play', 'pass', 'leave', 'ready', 'start', 'mode', 'seat', 'swap', 'add_bot', 'remove_bot'):
            raise LandlordErrors.INVALID
        table = LandlordTable.objects.select_for_update().filter(run__campaign_id=run.campaign_id, seats__user=user, code=cls._code(data.get('code'))).first()
        if table is None:
            raise LandlordErrors.TABLE
        seats = cls._seats(table)
        own = next(seat for seat in seats.values() if seat.user_id == user.pk)
        cls._advance(table, seats, now)
        rooms_policy.sync_seats(table, seats, now, user.pk)
        if own.pk is None:
            return dict(table=None, changed=True)
        if (type(data.get('version')) is not int or table.status not in cls.LIVE
                or (action == 'leave' and data.get('round', table.round_number) != table.round_number)
                or (action not in ('double', 'trustee', 'ready', 'leave') and table.version != data['version'])):
            return dict(table=cls._table_payload(table, seats, user, now), changed=True)
        if action in ('seat', 'swap', 'add_bot', 'remove_bot'):
            rooms_policy.change_seat(table, seats, own, data, 3, now, LandlordErrors.INVALID)
            if action == 'add_bot' and len(seats) == 3 and table.status == cls.STATUS.WAITING:
                cls._deal(table, seats, secrets.randbelow(3), now)
            else:
                cls._touch(table)
            return dict(table=cls._table_payload(table, seats, user, now))
        if action == 'mode':
            value = data.get('value')
            if (value not in cls.MODES or own.position != table.host_position or table.status not in cls.BETWEEN_ROUNDS):
                raise LandlordErrors.INVALID
            if table.mode != value:
                table.mode = value
                cls._touch(table)
            return dict(table=cls._table_payload(table, seats, user, now))
        if action in ('ready', 'start'):
            if (table.status != cls.STATUS.FINISHED or data.get('round') != table.round_number
                    or (action == 'ready' and data.get('mode', table.mode) != table.mode)):
                return dict(table=cls._table_payload(table, seats, user, now), changed=True)
            if action == 'ready':
                value = data.get('value')
                if type(value) is not bool:
                    raise LandlordErrors.INVALID
                if own.ready != value:
                    own.ready = value
                    own.save(update_fields=['ready'])
                    cls._touch(table)
            else:
                if own.position != table.host_position or len(seats) != 3 or not all(
                        seat.ready and cls.eligible(seat.user) for seat in rooms_policy.humans(seats)):
                    raise LandlordErrors.INVALID
                cls._deal(table, seats, next_position(table.first_bidder, 3), now, rematch=True)
            return dict(table=cls._table_payload(table, seats, user, now))
        if action == 'double' and table.status == cls.STATUS.DOUBLING:
            value = data.get('value')
            if type(value) is not bool:
                raise LandlordErrors.INVALID
            if own.doubled is None:
                own.doubled = value
                own.save(update_fields=['doubled'])
                if all(seat.doubled is not None for seat in seats.values()):
                    cls._finish_doubling(table, seats, now)
                else:
                    cls._touch(table)
            return dict(table=cls._table_payload(table, seats, user, now))
        if action == 'trustee' and table.status in cls.IN_ROUND:
            value = data.get('value')
            if type(value) is not bool:
                raise LandlordErrors.INVALID
            if own.trustee != value:
                own.trustee = value
                own.save(update_fields=['trustee'])
                if table.turn == own.position:
                    cls._set_turn(table, own.position, seats, now, cls.BID_TIME if table.status == cls.STATUS.BIDDING else cls.PLAY_TIME)
                cls._touch(table)
            return dict(table=cls._table_payload(table, seats, user, now))
        if action == 'leave':
            if table.status in cls.IN_ROUND:
                cls._forfeit(table, seats, own.position, now)
            rooms_policy.depart(table, own)
            seats.pop(own.position)
            if not rooms_policy.assign_host(table, seats):
                cls._abandon(table, now)
            else:
                cls._touch(table)
            return dict(table=None)
        if table.turn != own.position or own.trustee:
            raise LandlordErrors.TURN
        if action == 'bid' and table.status == cls.STATUS.BIDDING:
            value = data.get('value')
            high = max((bid for bid in table.bids if bid is not None), default=0)
            if type(value) is not int or (value != 0 and not high < value <= 3):
                raise LandlordErrors.INVALID
            cls._bid(table, seats, value, now)
        elif action == 'pass' and table.status == cls.STATUS.PLAYING and table.last_cards:
            cls._play(table, seats, [], now)
        elif action == 'play' and table.status == cls.STATUS.PLAYING:
            cards = data.get('cards')
            if (not isinstance(cards, list) or not beats(classify(cards), classify(table.last_cards))
                    or not set(cards).issubset(own.hand)):
                raise LandlordErrors.CARDS
            cls._play(table, seats, sorted(cards), now)
        else:
            raise LandlordErrors.INVALID
        return dict(table=cls._table_payload(table, seats, user, now))

    @classmethod
    def leaderboard(cls, key, user, year, metric='points'):
        return annual_rankings(cls.run(key, user), user, year, metric)
