"""Twin-track relay: two copies of each of four suits numbered 1 to 8."""
from secrets import SystemRandom

MODES = ('relay',)
LIMIT = 160


def start(mode, dealer):
    deck = list(range(64))
    SystemRandom().shuffle(deck)
    return dict(hands=[sorted(deck[i:i+6], key=lambda c: c % 32) for i in range(0, 24, 6)],
                tracks=deck[24:26], stock=deck[26:], spent=[], turn=dealer, direction=1,
                bonus=False, previous=None, moves=0, winners=[], scores=None, outcome=None)


def lanes(card, tracks):
    return [i for i, top in enumerate(tracks)
            if card % 8 == top % 8 or card % 32 // 8 == top % 32 // 8]


def options(board, hand):
    return {card: legal for card in hand if (legal := lanes(card, board['tracks']))}


def visible(board, hand):
    return dict(tracks=board['tracks'], direction=board['direction'], bonus=board['bonus'],
                previous=board['previous'], moves=board['moves'], stock_count=len(board['stock']),
                options=options(board, hand))


def move(board, seat, action, card=None, lane=None):
    if board['turn'] != seat or board['scores'] is not None:
        raise ValueError('turn')
    hand = board['hands'][seat]
    legal = options(board, hand)
    bonus = False
    if action == 'relay_play':
        if type(card) is not int or type(lane) is not int or lane not in legal.get(card, ()):
            raise ValueError('cards')
        bonus = len(legal[card]) == 2 and not board['bonus'] and len(hand) > 1
        hand.remove(card)
        board['spent'].append(board['tracks'][lane])
        board['tracks'][lane] = card
        if card % 8 == 7:
            board['direction'] *= -1
        board['previous'] = dict(seat=seat, lane=lane, card=card)
    elif action == 'relay_draw' and not legal:
        if not board['stock']:
            board['stock'], board['spent'] = board['spent'], []
            SystemRandom().shuffle(board['stock'])
        if board['stock']:
            hand.append(board['stock'].pop())
            hand.sort(key=lambda c: c % 32)
        board['previous'] = dict(seat=seat, lane=None, card=None)
    else:
        raise ValueError('cards')
    board['moves'] += 1
    board['bonus'] = bonus
    if not hand:
        board.update(turn=None, winners=[seat], outcome='relay_finish',
                     scores=[3 if i == seat else -1 for i in range(4)])
    elif board['moves'] >= LIMIT:
        board.update(turn=None, scores=[0] * 4, winners=[], outcome='draw', bonus=False)
    elif not bonus:
        board['turn'] = (seat + board['direction']) % 4


def automatic(board):
    seat = board['turn']
    hand = board['hands'][seat]
    legal = options(board, hand)
    if not legal:
        move(board, seat, 'relay_draw')
        return
    # Prefer a bridge and leave playable colours for the next turn.
    def rank(choice):
        card, lane = choice
        tracks = board['tracks'].copy()
        tracks[lane] = card
        return (len(legal[card]), sum(bool(lanes(c, tracks)) for c in hand if c != card))
    best = max(((c, i) for c in legal for i in legal[c]), key=rank)
    move(board, seat, 'relay_play', *best)
