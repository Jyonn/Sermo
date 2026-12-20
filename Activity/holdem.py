"""One hand per round. All seats start with the same non-transferable stack."""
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
    deck = list(range(52))
    SystemRandom().shuffle(deck)
    small = dealer if count == 2 else (dealer + 1) % count
    big = (small + 1) % count
    bets = [0] * count
    bets[small], bets[big] = BLIND // 2, BLIND
    return dict(hands=[deck[i:i+2] for i in range(0, count*2, 2)], deck=deck[count*2:],
                button=dealer, small=small, big=big, turn=(big+1) % count,
                street=0, community=[], bets=bets, paid=bets.copy(), raise_by=BLIND,
                folded=[], acted=[], log=[], showdown=[], moves=0, scores=None, winners=[], outcome=None)


def _active(b):
    return [s for s in range(len(b['hands'])) if s not in b['folded']]


def limits(b, seat):
    if b['turn'] != seat or b['scores'] is not None:
        return None
    high = max(b['bets'])
    cap = STACK - b['paid'][seat] + b['bets'][seat]
    return dict(call=high - b['bets'][seat], minimum=min(high + b['raise_by'], cap),
                maximum=cap, can_raise=cap > high)


def visible(b, seat):
    # Never expose the deck, mucked hands or opponents' current hand strength.
    result = {key: b[key] for key in ('street', 'button', 'small', 'big', 'community', 'bets',
                                      'paid', 'folded', 'log', 'showdown', 'moves')}
    result.update(stack=STACK, pot=sum(b['paid']), limits=limits(b, seat))
    return result


def _finish(b, active):
    if len(active) == 1:
        winners = active
        b['outcome'] = 'uncontested'
    else:
        ranks = {}
        for s in active:
            rank, five = best(b['community'] + b['hands'][s])
            ranks[s] = rank
            b['showdown'].append(dict(seat=s, cards=b['hands'][s], five=list(five), level=rank[0]))
        winners = [s for s in active if ranks[s] == max(ranks.values())]
        b['outcome'] = 'showdown'
    # Equal starting stacks and no rebuys imply all non-folded players cover every bet.
    order = sorted(winners, key=lambda s: (s - b['button'] - 1) % len(b['hands']))
    share, odd = divmod(sum(b['paid']), len(order))
    scores = [-paid for paid in b['paid']]
    for i, s in enumerate(order):
        scores[s] += share + int(i < odd)
    b.update(turn=None, winners=order, scores=scores)


def _advance(b):
    active = _active(b)
    if len(active) == 1:
        _finish(b, active)
        return
    count = len(b['hands'])
    after = b['turn']
    while True:
        for offset in range(1, count + 1):
            s = (after + offset) % count
            if s in active and s not in b['acted'] and b['paid'][s] < STACK:
                b['turn'] = s
                return
        if b['street'] == 3:
            _finish(b, active)
            return
        b['street'] += 1
        b['deck'].pop()
        b['community'].extend(b['deck'].pop() for _ in range(3 if b['street'] == 1 else 1))
        b.update(bets=[0] * count, acted=[], raise_by=BLIND)
        after = b['button']


def move(b, seat, action, amount=None, *, leaving=False):
    if b['scores'] is not None or (seat != b['turn'] and not leaving):
        raise ValueError('turn')
    if seat in b['folded']:
        if leaving:
            return
        raise ValueError('turn')
    high = max(b['bets'])
    due = high - b['bets'][seat]
    paid = 0
    if action == 'fold':
        b['folded'].append(seat)
    elif action == 'check' and due == 0:
        pass
    elif action == 'call' and due > 0:
        paid = due
    elif action == 'raise':
        legal = limits(b, seat)
        if (type(amount) is not int or not legal['can_raise']
                or not legal['minimum'] <= amount <= legal['maximum']):
            raise ValueError('cards')
        paid = amount - b['bets'][seat]
        b.update(acted=[], raise_by=amount - high)
    else:
        raise ValueError('cards')
    b['paid'][seat] += paid
    b['bets'][seat] += paid
    b['acted'].append(seat)
    b['moves'] += 1
    b['log'].append(dict(seat=seat, street=b['street'], action=action, amount=paid,
                         total=b['bets'][seat], all_in=b['paid'][seat] == STACK and paid > 0))
    if b['turn'] == seat or len(_active(b)) == 1:
        _advance(b)


def automatic(board):
    seat = board['turn']
    move(board, seat, 'fold' if limits(board, seat)['call'] else 'check')
