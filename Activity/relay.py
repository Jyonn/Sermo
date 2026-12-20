"""Twin Tracks. Each suit has two sets of 1–8, two skips, two +2 and one prism."""
from secrets import SystemRandom

MODES = ('single', 'relay')
LIMIT = 160
MIN_PLAYERS, MAX_PLAYERS = 2, 6
SKIP, DRAW_TWO, PRISM = 9, 10, 11


def face(card):
    if card < 64:
        return (card % 32) // 8, card % 8 + 1
    return card % 4, SKIP + (card - 64) // 8


def start(mode, dealer, count=4):
    if not MIN_PLAYERS <= count <= MAX_PLAYERS or not 0 <= dealer < count:
        raise ValueError('players')
    rng = SystemRandom()
    single = mode == 'single'
    tracks = rng.sample(range(64), 1 if single else 2)
    deck = [card for card in range(88 if single else 84) if card not in tracks]
    rng.shuffle(deck)
    return dict(hands=[sorted(deck[i:i+6], key=face) for i in range(0, 6 * count, 6)],
                tracks=tracks, stock=deck[6 * count:], spent=[], turn=dealer, direction=1,
                color=None, drawn=None, uncalled=None, called=None, caught=None,
                bonus=False, previous=None, moves=0, winners=[], scores=None, outcome=None)


def lanes(card, tracks):
    suit, rank = face(card)
    return [i for i, (color, number) in enumerate(map(face, tracks))
            if rank == PRISM or suit == color or rank == number]


def options(board, hand):
    if len(board['tracks']) == 1:
        suit, rank = face(board['tracks'][0])
        color = board.get('color')
        active = suit if color is None else color
        has_color = any(c < 80 and face(c)[0] == active for c in hand)
        def playable(c):
            if c >= 80:
                return c < 84 or not has_color
            return face(c)[0] == active or face(c)[1] == rank
        return {c: [0] for c in hand if board.get('drawn') in (None, c) and playable(c)}
    return {card: legal for card in hand if (legal := lanes(card, board['tracks']))}


def visible(board, hand):
    return dict(tracks=board['tracks'], direction=board['direction'], bonus=board['bonus'],
                previous=board['previous'], moves=board['moves'], stock_count=len(board['stock']),
                color=board.get('color'), just_drew=board.get('drawn') in hand,
                uncalled=board.get('uncalled'), called=board.get('called'), caught=board.get('caught'),
                options=options(board, hand))


def _draw(board, hand, count):
    last = None
    for _ in range(count):
        if not board['stock']:
            board['stock'], board['spent'] = board['spent'], []
            SystemRandom().shuffle(board['stock'])
        if not board['stock']:
            break
        last = board['stock'].pop()
        hand.append(last)
    hand.sort(key=face)
    return last


def call(board, seat, action):
    target = board.get('uncalled')
    if (target is None or board['scores'] is not None or len(board['hands'][target]) != 1
            or (action == 'relay_call') != (seat == target)):
        raise ValueError('cards')
    if seat == target:
        board['called'] = target
    else:
        _draw(board, board['hands'][target], 2)
        board['caught'] = target
    board['uncalled'] = None


def move(board, seat, action, card=None, lane=None, color=None, declare=False):
    if board['turn'] != seat or board['scores'] is not None:
        raise ValueError('turn')
    hand = board['hands'][seat]
    legal = options(board, hand)
    bonus = False
    count = len(board['hands'])
    steps = 1
    single = len(board['tracks']) == 1
    drawn = None
    if action == 'relay_play':
        if type(card) is not int or type(lane) is not int or lane not in legal.get(card, ()):
            raise ValueError('cards')
        rank = face(card)[1]
        wild = single and card >= 80
        if wild and (type(color) is not int or color not in range(4)):
            raise ValueError('cards')
        board['color'] = color if wild else None
        bonus = rank <= 8 and len(legal[card]) == 2 and not board['bonus'] and len(hand) > 1
        hand.remove(card)
        board['spent'].append(board['tracks'][lane])
        board['tracks'][lane] = card
        if rank == 8:
            board['direction'] *= -1
            if single and count == 2:
                steps = 2
        elif rank == SKIP:
            steps = 2
        elif rank == DRAW_TWO or card >= 84:
            _draw(board, board['hands'][(seat + board['direction']) % count], 4 if card >= 84 else 2)
            if single:
                steps = 2
        board['previous'] = dict(seat=seat, lane=lane, card=card)
    elif action == 'relay_draw' and not legal and board.get('drawn') is None:
        new = _draw(board, hand, 1)
        if single and new in options(board, hand):
            drawn = new
        board['previous'] = dict(seat=seat, lane=None, card=None)
    elif action == 'relay_pass' and single and board.get('drawn') is not None:
        board['previous'] = dict(seat=seat, lane=None, card=None)
    else:
        raise ValueError('cards')
    board.update(drawn=drawn, called=None, caught=None, uncalled=None)
    if single and action == 'relay_play' and len(hand) == 1:
        board['called' if declare is True else 'uncalled'] = seat
    board['moves'] += 1
    board['bonus'] = bonus
    if not hand:
        board.update(turn=None, winners=[seat], outcome='relay_finish',
                     scores=[count - 1 if i == seat else -1 for i in range(count)])
    elif board['moves'] >= LIMIT:
        board.update(turn=None, scores=[0] * count, winners=[], outcome='draw', bonus=False)
    elif not bonus and drawn is None:
        board['turn'] = (seat + steps * board['direction']) % count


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
        bridge = card < 64 and len(legal[card]) == 2 and not board['bonus']
        return (bridge, face(card)[1] != PRISM, sum(bool(lanes(c, tracks)) for c in hand if c != card))
    best = max(((c, i) for c in legal for i in legal[c]), key=rank)
    color = max(range(4), key=lambda s: sum(c < 80 and face(c)[0] == s for c in hand))
    move(board, seat, 'relay_play', *best, color=color, declare=True)
