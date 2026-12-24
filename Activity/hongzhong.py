"""Red Dragon Mahjong. Tile identities use the same atlas as classic Mahjong."""
from functools import lru_cache


RED = 31
FACES = (*range(27), RED)


@lru_cache(maxsize=16384)
def _groups(counts, wild):
    first = next((i for i, n in enumerate(counts) if n), None)
    if first is None:
        return wild % 3 == 0
    # If a real tile is available, using it preserves a more flexible joker.
    take = min(3, counts[first])
    if take + wild >= 3:
        rest = list(counts)
        rest[first] -= take
        if _groups(tuple(rest), wild - (3 - take)):
            return True
    # A joker can also go BEFORE the first tile, e.g. red, 8, 9.
    suit = first // 9 * 9
    for start in range(max(suit, first - 2), min(first, suit + 6) + 1):
        rest = list(counts)
        left = wild
        for i in range(start, start + 3):
            if rest[i]:
                rest[i] -= 1
            else:
                left -= 1
        if left >= 0 and _groups(tuple(rest), left):
            return True
    return False


@lru_cache(maxsize=16384)
def _complete(counts, wild):
    if wild == 4:
        return True
    if sum(counts) + wild == 14 and sum(n % 2 for n in counts) <= wild:
        return True
    if wild >= 2 and _groups(counts, wild - 2):
        return True
    for i, n in enumerate(counts):
        if n and n + wild >= 2:
            rest = list(counts)
            take = min(n, 2)
            rest[i] -= take
            if _groups(tuple(rest), wild - (2 - take)):
                return True
    return False


def winning(counts):
    return all(rank in FACES for rank in counts) and _complete(
        tuple(counts[i] for i in range(27)), counts[RED])


@lru_cache(maxsize=4096)
def _draws(numbers, wild):
    result = []
    for rank in FACES:
        if rank == RED:
            if wild < 4 and _complete(numbers, wild + 1):
                result.append(rank)
        elif numbers[rank] < 4:
            after = list(numbers)
            after[rank] += 1
            if _complete(tuple(after), wild):
                result.append(rank)
    return tuple(result)


def waits(hand, visible):
    """Use only this seat's own hand and public tiles, never the wall."""
    counts = [0] * 32
    for tile in hand:
        counts[tile // 4] += 1
    known = counts.copy()
    for tile in visible:
        if tile is not None:
            known[tile // 4] += 1
    hints = {}
    discards = [rank for rank in FACES if counts[rank]] if len(hand) % 3 == 2 else [-1]
    for discard in discards:
        if discard >= 0:
            counts[discard] -= 1
        draws = [i for i in _draws(tuple(counts[:27]), counts[RED]) if known[i] < 4]
        if draws:
            hints[str(discard)] = draws
        if discard >= 0:
            counts[discard] += 1
    return hints


def settle(board, winner, source):
    birds = [board['wall'].pop() for _ in range(min(4, len(board['wall'])))]
    hits = [tile for tile in birds if tile // 4 == RED or (tile // 4) % 9 in (0, 4, 8)]
    reds = sum(tile // 4 == RED for tile in board['hands'][winner])
    unit = (1 + len(hits)) * (1 if reds else 2)
    # Only completed kongs score. An interrupted upgrade is still a pong.
    kongs = [0] * 4
    for seat, groups in enumerate(board['melds']):
        for group in groups:
            if group['kind'] == 'kong':
                kongs[group['source']] -= 3
                kongs[seat] += 3
            elif group['kind'] in ('concealed_kong', 'added_kong'):
                price = 2 if group['kind'] == 'concealed_kong' else 1
                for i in range(4):
                    kongs[i] -= price
                kongs[seat] += price * 4
    scores = kongs.copy()
    for seat in range(4):
        if seat != winner:
            scores[source if source is not None else seat] -= unit
            scores[winner] += unit
    board['win'].update(birds=birds, hits=hits, reds=reds, unit=unit, kongs=kongs)
    board['scores'] = scores
