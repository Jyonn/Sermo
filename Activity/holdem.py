"""No-limit tournament with stable seats and per-hand pot settlement."""
from collections import Counter
from itertools import combinations
from secrets import SystemRandom

MODES = ('holdem',)
MIN_PLAYERS, MAX_PLAYERS = 2, 6
STACK, BLIND = 200, 4


def rank_five(cards):
    # Shared playing-card ids run from threes through aces, then twos.
    values = [2 if c // 4 == 12 else 3 + c // 4 for c in cards]
    counts = Counter(values)
    ordered = sorted(counts, key=lambda v: (counts[v], v), reverse=True)
    groups = sorted(counts.values(), reverse=True)
    flush = len({c % 4 for c in cards}) == 1
    if len(ordered) == 5:
        high = 5 if ordered == [14, 5, 4, 3, 2] else ordered[0] if ordered[0] - ordered[-1] == 4 else 0
        if high:
            return (8 if flush else 4, high)
    if flush:
        return (5, *ordered)
    level = {(4, 1): 7, (3, 2): 6, (3, 1, 1): 3, (2, 2, 1): 2, (2, 1, 1, 1): 1}
    return (level.get(tuple(groups), 0), *ordered)


def best(cards):
    return max((rank_five(hand), hand) for hand in combinations(cards, 5))


def start(mode, dealer, count):
    if not MIN_PLAYERS <= count <= MAX_PLAYERS or not 0 <= dealer < count:
        raise ValueError('players')
    return _deal([STACK] * count, dealer, 1)


def _deal(stacks, dealer, hand_no, totals=None):
    occupied = [i for i, chips in enumerate(stacks) if chips]
    deck = list(range(52))
    SystemRandom().shuffle(deck)
    hands = [[deck.pop(), deck.pop()] if stack else [] for stack in stacks]
    sb = occupied.index(dealer) + int(len(occupied) > 2)
    small, big = occupied[sb % len(occupied)], occupied[(sb + 1) % len(occupied)]
    blind = BLIND * 2 ** min(9, (hand_no - 1) // 8)
    bets = [0] * len(stacks)
    bets[small], bets[big] = min(stacks[small], blind // 2), min(stacks[big], blind)
    board = dict(hands=hands, deck=deck, stacks=stacks, hand_no=hand_no, blind=blind,
                 button=dealer, small=small, big=big, turn=big,
                 street=0, community=[], bets=bets, paid=bets.copy(), raise_by=blind,
                 folded=[], acted=[], log=[], showdown=[], moves=0, scores=None, winners=[], outcome=None)
    # Forced blinds alone can send this hand straight to showdown.
    if totals is not None:
        board['totals'] = totals
    _advance(board)
    return board


def _stacks(b):
    # Tables in play during the upgrade started with equal stacks.
    return b.get('stacks') or [STACK] * len(b['hands'])


def chips(b):
    return [start + (b['scores'][i] if b['scores'] is not None else -b['paid'][i])
            for i, start in enumerate(_stacks(b))]


def survivors(b):
    return [s for s, amount in enumerate(chips(b)) if amount and s not in b.get('withdrawn', [])]


def next_hand(b):
    live = survivors(b)
    # Advance the big blind past empty seats, including the transition to heads-up.
    big = next((i for i in live if i > b['big']), live[0])
    button = live[live.index(big) - (1 if len(live) == 2 else 2)]
    stacks = [value if i in live else 0 for i, value in enumerate(chips(b))]
    new = _deal(stacks, button, b.get('hand_no', 1) + 1, b['totals'])
    new.update(players=b['players'], withdrawn=b.get('withdrawn', []), previous=dict(
        hand_no=b.get('hand_no', 1), pots=b['pots'], refunds=b['refunds'], showdown=b['showdown'],
        community=b['community'], scores=b['scores']))
    return new


def _active(b):
    return [s for s, stack in enumerate(_stacks(b)) if stack and s not in b['folded']]


def _betting(b):
    acting = [s for s in _active(b) if _stacks(b)[s] > b['paid'][s]]
    high = max(b['bets'])
    # A short big blind does not lower the bring-in for other deep stacks.
    if not b['street'] and len(acting) > 1:
        high = max(high, b.get('blind', BLIND))
    return acting, high


def limits(b, seat):
    if b['turn'] != seat or b['scores'] is not None:
        return None
    acting, high = _betting(b)
    bet = b['bets'][seat]
    cap = _stacks(b)[seat] - b['paid'][seat] + bet
    reopened = seat not in b['acted'] or high - bet >= b['raise_by']
    return dict(call=min(high, cap) - bet, minimum=min(high + b['raise_by'], cap),
                maximum=cap, can_raise=len(acting) > 1 and cap > high and reopened)


def _pots(b, active, settled):
    paid = b['paid']
    refunds = [0] * len(paid)
    # During betting, only an all-in locks a layer. A raise awaiting a call is
    # still in play, not an uncalled refund.
    levels = set(paid) if settled else {paid[s] for s in active if paid[s] == _stacks(b)[s]}
    levels.add(max(paid))
    previous = 0
    pots = []
    for cap in sorted(levels - {0}):
        amount = sum(max(0, min(p, cap) - previous) for p in paid)
        contributors = [s for s, p in enumerate(paid) if p > previous]
        eligible = [s for s in active if paid[s] > previous]
        previous = cap
        if settled and len(contributors) == 1:
            refunds[contributors[0]] += amount
        elif pots and (not eligible or eligible == pots[-1]['eligible']):
            pots[-1]['amount'] += amount
        else:
            pots.append(dict(amount=amount, eligible=eligible or active, awards=[]))
    return pots, refunds


def visible(b, seat):
    # Never expose the deck, mucked hands or opponents' current hand strength.
    result = {key: b[key] for key in ('street', 'button', 'small', 'big', 'community', 'bets',
                                      'paid', 'folded', 'log', 'showdown', 'moves')}
    if 'pots' in b:
        pots, refunds = b['pots'], b['refunds']
    else:
        pots, refunds = _pots(b, _active(b), False)
    balances = chips(b)
    eliminated = [s for s, amount in enumerate(balances if b['scores'] is not None else _stacks(b))
                  if not amount or s in b.get('withdrawn', [])]
    result.update(stack=STACK, chips=balances, eliminated=eliminated, champion=b.get('champion'),
                  previous=b.get('previous'), hand_no=b.get('hand_no', 1), blind=b.get('blind', BLIND),
                  pot=sum(p['amount'] for p in pots), pots=pots, refunds=refunds, limits=limits(b, seat))
    return result


def _finish(b, active):
    ranks = {}
    for s in active:
        if len(active) == 1:
            ranks[s] = ()
        else:
            rank, five = best(b['community'] + b['hands'][s])
            ranks[s] = rank
            b['showdown'].append(dict(seat=s, cards=b['hands'][s], five=list(five), level=rank[0]))
    pots, refunds = _pots(b, active, True)
    scores = [refund - paid for refund, paid in zip(refunds, b['paid'])]
    winners = []
    for pot in pots:
        top = max(ranks[s] for s in pot['eligible'])
        tied = [s for s in pot['eligible'] if ranks[s] == top]
        tied.sort(key=lambda s: (s - b['button'] - 1) % len(scores))
        share, odd = divmod(pot['amount'], len(tied))
        for i, s in enumerate(tied):
            amount = share + int(i < odd)
            scores[s] += amount
            pot['awards'].append(dict(seat=s, amount=amount))
            if s not in winners:
                winners.append(s)
    totals = [prev + net for prev, net in zip(b.get('totals', [0] * len(scores)), scores)]
    b.update(turn=None, totals=totals, winners=winners, scores=scores, pots=pots, refunds=refunds,
             outcome='uncontested' if len(active) == 1 else 'showdown')


def _advance(b):
    active = _active(b)
    if len(active) == 1:
        _finish(b, active)
        return
    count = len(b['hands'])
    after = b['turn']
    while True:
        acting, high = _betting(b)
        for offset in range(1, count + 1):
            s = (after + offset) % count
            if s in acting and (b['bets'][s] < high or (len(acting) > 1 and s not in b['acted'])):
                b['turn'] = s
                return
        if b['street'] == 3:
            _finish(b, active)
            return
        b['street'] += 1
        b['deck'].pop()
        b['community'].extend(b['deck'].pop() for _ in range(3 if b['street'] == 1 else 1))
        b.update(bets=[0] * count, acted=[], raise_by=b.get('blind', BLIND))
        after = b['button']


def withdraw(b, seat):
    b.setdefault('withdrawn', []).append(seat)
    if b['scores'] is None and seat in _active(b):
        move(b, seat, 'fold', leaving=True)


def move(b, seat, action, amount=None, *, leaving=False):
    if b['scores'] is not None or seat not in _active(b) or (seat != b['turn'] and not leaving):
        raise ValueError('turn')
    legal = limits(b, seat)
    paid = 0
    if action == 'fold':
        b['folded'].append(seat)
    elif action == 'check' and legal['call'] == 0:
        pass
    elif action == 'call' and legal['call'] > 0:
        paid = legal['call']
    elif action == 'raise':
        if (type(amount) is not int or not legal['can_raise']
                or not legal['minimum'] <= amount <= legal['maximum']):
            raise ValueError('cards')
        paid = amount - b['bets'][seat]
        increment = amount - _betting(b)[1]
        if increment >= b['raise_by']:
            b.update(acted=[], raise_by=increment)
    else:
        raise ValueError('cards')
    b['paid'][seat] += paid
    b['bets'][seat] += paid
    b['acted'].append(seat)
    b['moves'] += 1
    b['log'].append(dict(seat=seat, street=b['street'], action=action, amount=paid,
                         total=b['bets'][seat], all_in=b['paid'][seat] == _stacks(b)[seat] and paid > 0))
    if b['turn'] == seat:
        _advance(b)
    elif leaving:
        b['turn'] = (b['turn'] - 1) % len(b['hands'])
        _advance(b)


def automatic(board):
    seat = board['turn']
    move(board, seat, 'fold' if limits(board, seat)['call'] else 'check')


def bot_turn(board):
    """Play only from hole cards, visible board and betting information."""
    seat = board['turn']
    legal = limits(board, seat)
    hand = board['hands'][seat]
    if board['community']:
        strength = best(hand + board['community'])[0][0]
    else:
        ranks = [2 if c // 4 == 12 else 3 + c // 4 for c in hand]
        strength = 2 if ranks[0] == ranks[1] else int(max(ranks) >= 12 or hand[0] % 4 == hand[1] % 4)
    blind = board['blind']
    if legal['can_raise'] and strength >= 2 and max(board['bets']) <= blind:
        return move(board, seat, 'raise', legal['minimum'])
    if not legal['call']:
        return move(board, seat, 'check')
    budget = max(blind, sum(board['paid']) * (strength + 1) // 4)
    move(board, seat, 'call' if strength >= 3 or legal['call'] <= budget else 'fold')
