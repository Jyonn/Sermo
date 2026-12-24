import json

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone

from Activity import holdem, hongzhong, mahjong, relay, shuangkou
from Activity.models import ActivityCampaign, FourPlayerResult, FourPlayerTable, SpaceActivity
from Chat.models import Chat, ChatMember, ChatMemberRoleChoice, ChatMemberStatusChoice, ChatTypeChoice
from Message.models import Message, MessageTypeChoice
from Space.models import Space
from User.models import User
from utils import auth


class TabletopRulesTests(SimpleTestCase):
    def test_red_dragon_shapes_and_waits(self):
        board = mahjong.start('hongzhong', 0)
        self.assertEqual(sorted(board['wall'] + sum(board['hands'], [])), [*range(108), *range(124, 128)])
        for hand in (
            [0, 4, 8, 36, 40, 44, 72, 73, 74, 28, 32, 124, 60, 61],  # joker before 8-9
            [0, 4, 8, 36, 40, 44, 72, 73, 74, 24, 28, 32, 60, 124],  # pair
            [0, 1, 4, 5, 36, 37, 48, 49, 72, 73, 88, 92, 124, 125],  # seven pairs
            [0, 12, 20, 28, 36, 48, 56, 68, 76, 100, 124, 125, 126, 127],
        ):
            self.assertTrue(mahjong.winning(hand, 0, 'hongzhong'))
            self.assertFalse(mahjong.winning(hand))
        self.assertFalse(mahjong.winning([32, 36, 124, 48, 49], 3, 'hongzhong'))
        self.assertTrue(mahjong.winning([28, 32, 124, 48, 49], 3, 'hongzhong'))
        self.assertFalse(mahjong.winning([0, 1, 4, 5, 12, 13, 20, 21, 36, 37, 48], 1, 'hongzhong'))
        hand = [0, 4, 8, 36, 40, 44, 72, 73, 74, 60, 61, 84, 88]
        self.assertEqual(hongzhong.waits(hand, []), {'-1': [20, 23, 31]})
        self.assertEqual(hongzhong.waits(hand + [89], [124, 125, 126, 127, None])['22'], [20, 23])

    def test_red_dragon_calls_and_robbed_upgrade(self):
        board = mahjong.start('hongzhong', 0)
        board['hands'][1] = [0, 4, 8, 36, 40, 44, 72, 73, 74, 60, 61, 84, 88]
        self.assertEqual(mahjong._claims(board, 1, 0, 80), [])  # neither chi nor discard win
        self.assertEqual(mahjong._claims(board, 1, 0, 80, kong=True), [{'kind': 'hu'}])
        board['hands'][2] = [124, 125, 126]
        self.assertEqual(mahjong._claims(board, 2, 0, 127), [])
        board['hands'][2] = [12, 13, 14]
        self.assertEqual([c['kind'] for c in mahjong._claims(board, 2, 0, 15)], ['kong', 'pong'])
        board['hands'][0] = [80]
        board['hands'][3] = []
        board['melds'][0] = [dict(kind='pong', tiles=[81, 82, 83])]
        board['wall'] = [0, 16, 32, 124, 4]
        mahjong.own_action(board, 0, 0)
        mahjong.vote(board, 1, 0, board['decision'])
        self.assertEqual(board['outcome'], 'rob_kong')
        self.assertEqual(board['win']['hits'], [124, 32, 16])
        self.assertEqual(board['win']['kongs'], [0] * 4)
        self.assertEqual(board['scores'], [-24, 24, 0, 0])

    def test_red_dragon_kongs_birds_and_draw(self):
        board = mahjong.start('hongzhong', 0)
        board['wall'] = [36, 40]
        board['hands'][0] = [0, 12, 20, 28, 36, 48, 56, 68, 76, 100, 124, 125, 126, 127]
        board['drawn'] = 127
        self.assertEqual(mahjong.own_choices(board, 0), [{'kind': 'hu'}])
        board['melds'][1] = [dict(kind='concealed_kong')]
        board['melds'][2] = [dict(kind='kong', source=1)]
        board['melds'][3] = [dict(kind='added_kong')]
        mahjong.own_action(board, 0, 0)
        self.assertEqual(board['win']['birds'], [40, 36])
        self.assertEqual(board['win']['kongs'], [-3, 2, 0, 1])
        self.assertEqual(board['scores'], [3, 0, -2, -1])
        mahjong._settle(board)
        self.assertEqual(board['scores'], [0] * 4)

    def test_holdem_rankings_kickers_and_low_ace(self):
        cards = [
            [0, 5, 10, 19, 27], [0, 1, 10, 19, 27], [0, 1, 8, 9, 27],
            [0, 1, 2, 19, 27], [44, 49, 2, 7, 8], [0, 4, 12, 20, 40],
            [0, 1, 2, 8, 9], [0, 1, 2, 3, 27], [28, 32, 36, 40, 44]]
        self.assertEqual([holdem.rank_five(c)[0] for c in cards], list(range(9)))
        self.assertEqual(holdem.rank_five(cards[4]), (4, 5))
        self.assertGreater(holdem.rank_five([0, 1, 10, 19, 44]), holdem.rank_five(cards[1]))
        self.assertEqual(holdem.best(cards[-1] + [2, 3])[0], (8, 14))

    def test_holdem_heads_up_streets_and_split(self):
        b = holdem.start('holdem', 0, 2)
        self.assertEqual((b['turn'], b['small'], b['big']), (0, 0, 1))
        with self.assertRaises(ValueError):
            holdem.move(b, 0, 'check')
        for amount in (5, 201, True, 8.5):
            with self.assertRaises(ValueError):
                holdem.move(b, 0, 'raise', amount)
        holdem.move(b, 0, 'raise', 14)
        self.assertEqual(holdem.limits(b, 1)['minimum'], 24)
        holdem.move(b, 1, 'call')
        for n in (3, 4, 5):
            self.assertEqual((b['turn'], len(b['community'])), (1, n))
            holdem.move(b, 1, 'check')
            holdem.move(b, 0, 'check')
        self.assertEqual(len(b['showdown']), 2)
        self.assertEqual(sum(b['scores']), 0)
        b = holdem.start('holdem', 0, 3)
        b.update(hands=[[0, 1], [4, 5], [8, 9]], deck=[10, 44, 11, 40, 12, 36, 32, 28, 13])
        holdem.move(b, 0, 'raise', 200)
        holdem.move(b, 1, 'fold')
        holdem.move(b, 2, 'call')
        self.assertEqual(b['scores'], [1, -2, 1])
        self.assertEqual({r['seat'] for r in b['showdown']}, {0, 2})
        self.assertIsNone(b['turn'])

    def test_holdem_short_calls_layers_and_uncalled_return(self):
        b = holdem._deal([10, 30, 60, 100], 0, 1)
        # Aces beat kings, queens and jacks on a dry board.
        b.update(hands=[[44, 45], [40, 41], [36, 37], [32, 33]],
                 deck=[25, 18, 20, 12, 10, 5, 0, 22], players=list(range(4)))
        holdem.move(b, 3, 'raise', 100)
        for s, amount in enumerate([10, 28, 56]):
            self.assertEqual(holdem.limits(b, s)['call'], amount)
            holdem.move(b, s, 'call')
        self.assertEqual([p['amount'] for p in b['pots']], [40, 60, 60])
        self.assertEqual([p['awards'][0]['seat'] for p in b['pots']], [0, 1, 2])
        self.assertEqual(b['refunds'], [0, 0, 0, 40])
        self.assertEqual(holdem.chips(b), [40, 60, 60, 40])
        self.assertEqual(holdem.next_hand(b)['stacks'], [40, 60, 60, 40])

    def test_holdem_blind_runout_keeps_final_scores(self):
        b = holdem._deal([200, 200], 0, 8)
        b.update(players=[1, 2], scores=[-198, 198], totals=[-198, 198], pots=[], refunds=[0, 0])
        new = holdem.next_hand(b)
        self.assertIsNone(new['turn'])
        self.assertEqual((new['blind'], new['paid']), (8, [2, 4]))
        self.assertEqual(new['totals'], [amount - 200 for amount in holdem.chips(new)])

    def test_holdem_dead_money_split_and_odd_chip(self):
        b = holdem._deal([5, 10, 10, 20], 0, 1)
        b.update(paid=[5, 10, 10, 8], folded=[3], community=[0, 5, 10, 15, 20],
                 hands=[[44,45], [40,41], [42,43], [36,37]])
        holdem._finish(b, [0, 1, 2])
        self.assertEqual([p['amount'] for p in b['pots']], [20, 13])
        self.assertEqual(holdem.chips(b), [20, 7, 6, 12])

    def test_holdem_short_raise_requires_response_without_reopening(self):
        b = holdem._deal([100, 13, 100], 0, 1)
        holdem.move(b, 0, 'raise', 10)
        holdem.move(b, 1, 'raise', 13)
        self.assertEqual(holdem.limits(b, 2)['minimum'], 19)
        holdem.move(b, 2, 'call')
        self.assertFalse(holdem.limits(b, 0)['can_raise'])
        with self.assertRaises(ValueError):
            holdem.move(b, 0, 'raise', 30)
        holdem.move(b, 0, 'call')
        self.assertEqual((b['street'], b['turn']), (1, 2))
        self.assertTrue(holdem.limits(b, 2)['can_raise'])
        b = holdem._deal([100, 13, 16], 0, 1)
        holdem.move(b, 0, 'raise', 10)
        holdem.move(b, 1, 'raise', 13)
        holdem.move(b, 2, 'raise', 16)
        self.assertFalse(holdem.limits(b, 0)['can_raise'])
        holdem.move(b, 0, 'call')
        self.assertEqual(len(b['community']), 5)
        self.assertIsNone(holdem._deal([200, 0, 1], 0, 1)['turn'])

    def test_relay_bridge_once_reverse_and_recycle(self):
        board = relay.start('relay', 0)
        board.update(hands=[[7, 15, 22], [16], [24], [17]], tracks=[0, 15 + 32])
        relay.move(board, 0, 'relay_play', 7, 0)
        self.assertEqual((board['turn'], board['direction'], board['bonus']), (0, -1, True))
        relay.move(board, 0, 'relay_play', 15, 1)
        self.assertEqual((board['turn'], board['direction'], board['bonus']), (1, 1, False))
        board['stock'] = []
        relay.move(board, 1, 'relay_draw')
        self.assertEqual(len(board['hands'][1]), 2)
        self.assertEqual(board['tracks'], [7, 15])
        self.assertIsNone(relay.visible(board, [])['previous']['card'])

    def test_relay_actions_follow_direction_and_prisms_never_bridge(self):
        board = relay.start('relay', 0, 3)
        board.update(hands=[[64, 12], [73, 22], [83, 19]], tracks=[0, 9], direction=-1)
        relay.move(board, 0, 'relay_play', 64, 0)
        self.assertEqual(board['turn'], 1)
        relay.move(board, 1, 'relay_play', 73, 1)
        self.assertEqual(len(board['hands'][0]), 3)
        self.assertEqual(board['turn'], 0)
        self.assertEqual(relay.lanes(83, board['tracks']), [0, 1])
        board.update(turn=2)
        relay.move(board, 2, 'relay_play', 83, 1)
        self.assertEqual(board['turn'], 1)
        self.assertEqual(relay.lanes(25, board['tracks']), [1])
        self.assertEqual(relay.lanes(65, board['tracks']), [0])
        duo = relay.start('relay', 0, 2)
        duo.update(hands=[[64, 1], [2]], tracks=[0, 9])
        relay.move(duo, 0, 'relay_play', 64, 0)
        self.assertEqual(duo['turn'], 0)
        relay.move(duo, 0, 'relay_play', 1, 0)
        self.assertEqual(duo['scores'], [1, -1])

    def test_relay_auto_keeps_all_cards_and_terminates(self):
        for count in range(2, 7):
            board = relay.start('relay', count - 1, count)
            for _ in range(relay.LIMIT):
                relay.automatic(board)
                self.assertEqual(sorted(sum(board['hands'], []) + board['stock'] + board['spent']
                                        + board['tracks']), list(range(84)))
                if board['turn'] is None:
                    break
            self.assertEqual(sum(board['scores']), 0)

    def test_single_color_choice_draw_four_and_last_call(self):
        b = relay.start('single', 0, 3)
        b.update(hands=[[84, 1, 80], [18], [24]], tracks=[0])
        self.assertNotIn(84, relay.options(b, b['hands'][0]))
        b['hands'][0].remove(1)
        for invalid in (None, True, -1, 4):
            with self.assertRaises(ValueError):
                relay.move(b, 0, 'relay_play', 84, 0, invalid)
        relay.move(b, 0, 'relay_play', 84, 0, 3)
        self.assertEqual((b['turn'], len(b['hands'][1]), b['uncalled']), (2, 5, 0))
        self.assertEqual(relay.options(b, [1, 24, 80]), {24: [0], 80: [0]})
        with self.assertRaises(ValueError):
            relay.call(b, 2, 'relay_call')
        relay.call(b, 2, 'relay_catch')
        self.assertEqual(len(b['hands'][0]), 3)
        with self.assertRaises(ValueError):
            relay.call(b, 1, 'relay_catch')
        b.update(turn=0, hands=[[80, 1], [18], [24]])
        relay.move(b, 0, 'relay_play', 80, 0, 0)
        relay.call(b, 0, 'relay_call')
        self.assertEqual(b['called'], 0)
        with self.assertRaises(ValueError):
            relay.call(b, 1, 'relay_catch')

    def test_single_draw_play_and_calls_close_on_next_action(self):
        b = relay.start('single', 0, 2)
        b.update(hands=[[11], [17, 12]], tracks=[0], stock=[7])
        relay.move(b, 0, 'relay_draw')
        self.assertEqual((b['turn'], b['drawn']), (0, 7))
        relay.move(b, 0, 'relay_play', 7, 0)
        self.assertEqual(b['turn'], 0)
        b['stock'] = [80]
        relay.move(b, 0, 'relay_draw')
        with self.assertRaises(ValueError):
            relay.call(b, 1, 'relay_catch')
        relay.move(b, 0, 'relay_pass')
        self.assertEqual(b['turn'], 1)
        b.update(tracks=[9], hands=[[11], [73, 12]])
        relay.move(b, 1, 'relay_play', 73, 0, declare=True)
        self.assertEqual((b['turn'], b['called'], len(b['hands'][0])), (1, 1, 3))

    def test_firefight_wildcards_and_star_comparison(self):
        five = [*range(4), 53]
        self.assertIsNone(shuangkou.classify(five, 'classic'))
        self.assertEqual(shuangkou.classify(five, 'firefight').stars, 5)
        chain = [card for rank in range(3) for card in range(rank * 4, rank * 4 + 4)]
        ring = shuangkou.classify(chain, 'firefight')
        three = shuangkou.classify([52, 53, 106], 'firefight')
        royal = shuangkou.classify([52, 53, 106, 107], 'firefight')
        self.assertEqual((three.stars, ring.stars, royal.stars), (6, 7, 7))
        self.assertTrue(shuangkou.beats(royal, ring))
        self.assertTrue(shuangkou.beats(ring, three))
        self.assertEqual(shuangkou.hint(five, None, 'firefight'), five)

    def test_shuangkou_partner_leads_after_a_retired_player(self):
        board = shuangkou.start('firefight', 0)
        self.assertEqual(len({card for hand in board['hands'] for card in hand}), 108)
        partner = (board['turn'] + 2) % 4
        self.assertIn((board['opening'] + 54) % 108, board['hands'][partner])
        board['hands'] = [[0], [4], [8], [12]]
        board['turn'] = 0
        shuangkou.play(board, 0, [0], 'firefight')
        for seat in (1, 2, 3):
            shuangkou.play(board, seat, [], 'firefight')
        self.assertEqual((board['turn'], board['last']), (2, []))
        shuangkou.play(board, 2, [8], 'firefight')
        self.assertEqual(board['outcome'], 'double')
        self.assertEqual(board['scores'], [4, -4, 4, -4])

    def test_mahjong_shapes_and_priority(self):
        self.assertTrue(mahjong.winning([rank * 4 + copy for rank in range(7) for copy in range(2)]))
        self.assertTrue(mahjong.winning([rank * 4 for rank in mahjong.ORPHANS] + [1]))
        board = mahjong.start('standard', 0)
        board['hands'] = [[0], [4, 8], [1, 2], [12, 16, 20, 36, 40, 44, 72, 76, 80, 108, 109, 110, 3]]
        mahjong.discard(board, 0, 0)
        pending = board['pending']
        self.assertEqual([pending['offers'][str(seat)][0]['kind'] for seat in (1, 2, 3)], ['chi', 'pong', 'hu'])
        for seat in (1, 2, 3):
            mahjong.vote(board, seat, 0, board['decision'])
        self.assertEqual(board['outcome'], 'discard_win')
        self.assertEqual(board['scores'], [-3, 0, 0, 3])
        self.assertEqual(board['last_discard'], dict(source=0, tile=0))
        self.assertEqual(board['win'], dict(position=3, source=0, tile=0))
        self.assertIn(0, board['hands'][3])

    def test_self_draw_retains_the_exact_tile_that_won(self):
        board = mahjong.start('standard', 0)
        board['hands'][0] = [rank * 4 + copy for rank in range(7) for copy in range(2)]
        board['drawn'] = 25
        mahjong.own_action(board, 0, 0)
        self.assertEqual(board['outcome'], 'self_draw')
        self.assertEqual(board['win'], dict(position=0, source=None, tile=25))

    def test_classic_bomb_does_not_multiply_the_round_score(self):
        board = shuangkou.start('classic', 0)
        board.update(hands=[[0, 1, 2, 3, 54], [4], [8], [12]], turn=0)
        shuangkou.play(board, 0, board['hands'][0], 'classic')
        for seat in (1, 2, 3):
            shuangkou.play(board, seat, [], 'classic')
        shuangkou.play(board, 2, [8], 'classic')
        self.assertEqual(board['scores'], [3, -3, 3, -3])


class TabletopRoomTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='Tabletop', slug='tabletop', email='tabletop@example.test')
        self.players = [User.create(self.space, name, verified=True) for name in ('East', 'South', 'West', 'North')]
        self.basic = User.create(self.space, 'Visitor')

    def header(self, user):
        return {'HTTP_AUTHORIZATION': 'Bearer ' + auth.get_login_token(user)['auth']}

    def act(self, user, game, action, state=None, expected=200, **fields):
        if state:
            fields = dict(code=state['code'], version=state['version'], round=state['round'], **fields)
        reply = self.client.post(f'/activities/{game}/table', dict(action=action, **fields),
                                 content_type='application/json', **self.header(user))
        self.assertEqual(reply.status_code, expected, reply.content)
        return reply.json()['body']

    def claim(self, game):
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + auth.get_space_login_token(self.space)['auth']}
        reply = self.client.post(f'/activities/admin/{game}/claim', **headers)
        self.assertEqual(reply.status_code, 200, reply.content)
        campaign = ActivityCampaign.objects.get(key=game)
        self.assertEqual(campaign.assignment_mode, 'manual')
        self.assertIsNone(campaign.duration_seconds)

    def setup_room(self, game, mode=None):
        self.claim(game)
        self.act(self.basic, game, 'create', expected=403)
        state = self.act(self.players[0], game, 'create')['table']
        for user in self.players[1:]:
            state = self.act(user, game, 'join', code=state['code'])['table']
        if mode:
            self.act(self.players[1], game, 'mode', state, expected=400, value=mode)
            state = self.act(self.players[0], game, 'mode', state, value=mode)['table']
        for user in self.players:
            state = self.act(user, game, 'ready', state, value=True)['table']
        return self.act(self.players[0], game, 'start', state)['table']

    def test_relay_two_to_six_reseats_and_keeps_old_hands_private(self):
        self.claim('relay')
        host, second, third, *others = self.players + [
            User.create(self.space, name, verified=True) for name in ('Five', 'Six', 'Seven', 'Eight')]
        state = self.act(host, 'relay', 'create')['table']
        state = self.act(host, 'relay', 'ready', state, value=True)['table']
        self.assertFalse(state['can_start'])
        self.act(host, 'relay', 'start', state, expected=400)
        for user in [second, third]:
            state = self.act(user, 'relay', 'join', code=state['code'])['table']
        self.act(host, 'relay', 'leave', state)
        state = self.client.get('/activities/relay/table', **self.header(second)).json()['body']['table']
        for user in [third, second]:
            state = self.act(user, 'relay', 'ready', state, value=True)['table']
        self.assertTrue(state['can_start'])
        state = self.act(second, 'relay', 'start', state)['table']
        self.assertEqual((state['host'], state['your_seat'], state['board']['turn']), (0, 0, 0))
        self.act(third, 'relay', 'leave', state)
        for user in others:
            state = self.act(user, 'relay', 'join', code=state['code'])['table']
            self.assertEqual(state['board']['hand'], [])
            self.assertIsNone(state['seats'][-1]['score'])
        self.act(host, 'relay', 'join', code=state['code'], expected=400)
        for user in others + [second]:
            state = self.act(user, 'relay', 'ready', state, value=True)['table']
        state = self.act(second, 'relay', 'start', state)['table']
        self.assertEqual([seat['remaining'] for seat in state['seats']], [6] * 6)
        self.act(others[-1], 'relay', 'leave', state)
        scores = FourPlayerResult.objects.filter(table__code=state['code'], round_number=2)
        self.assertEqual(sorted(scores.values_list('score', flat=True)), [-5, 1, 1, 1, 1, 1])

    def test_relay_private_hands_validation_and_idempotent_settlement(self):
        state = self.setup_room('relay', 'relay')
        self.assertEqual(len(state['board']['hand']), 6)
        self.assertTrue({'hands', 'stock', 'spent', 'players'}.isdisjoint(state['board']))
        table = FourPlayerTable.objects.get(code=state['code'])
        table.board.update(hands=[[1], [2], [3], [4]], tracks=[0, 15], turn=0)
        table.save(update_fields=['board'])
        for seat, card, lane in [(0, 1, 1), (1, 2, 0), (0, 2, 0), (0, True, 0), (0, 1, -1)]:
            self.act(self.players[seat], 'relay', 'relay_play', state, expected=400, card=card, lane=lane)
        self.act(self.players[0], 'relay', 'relay_draw', state, expected=400)
        play = lambda: self.act(self.players[0], 'relay', 'relay_play', state, card=1, lane=0)
        final = play()['table']
        self.assertEqual(final['status'], 'finished')
        self.assertEqual(final['board']['tracks'], [1, 15])
        self.assertEqual([seat['score'] for seat in final['seats']], [3, -1, -1, -1])
        self.assertTrue(play()['changed'])
        self.assertEqual(FourPlayerResult.objects.filter(table=table).count(), 4)

    def test_firefight_room_masks_cards_and_persists_game_results(self):
        self.players[2] = self.space.ensure_official_user()
        self.act(self.players[0], 'shuangkou', 'create', expected=403)
        self.assertFalse(SpaceActivity.objects.filter(space=self.space).exists())
        state = self.setup_room('shuangkou', 'firefight')
        self.assertEqual(state['mode'], 'firefight')
        self.assertEqual(len(state['board']['hand']), 27)
        self.assertNotIn('hands', state['board'])
        table = FourPlayerTable.objects.get(code=state['code'])
        table.board['hands'] = [[0], [4], [8], [12]]
        table.board['turn'] = 0
        table.save(update_fields=['board'])
        self.act(self.players[1], 'shuangkou', 'play', state, expected=400, cards=[4])
        state = self.act(self.players[0], 'shuangkou', 'play', state, cards=[0])['table']
        for index in (1, 2, 3):
            state = self.act(self.players[index], 'shuangkou', 'pass', state)['table']
        state = self.act(self.players[2], 'shuangkou', 'play', state, cards=[8])['table']
        self.assertEqual(state['status'], 'finished')
        self.assertEqual(FourPlayerResult.objects.filter(table=table, mode='firefight').count(), 4)
        state = self.act(self.players[0], 'shuangkou', 'ready', state, value=True)['table']
        state = self.act(self.players[0], 'shuangkou', 'mode', state, value='classic')['table']
        self.assertTrue(state['seats'][0]['ready'])

    def test_firefight_short_clock_only_without_a_legal_response(self):
        from datetime import timedelta
        from unittest.mock import patch
        from Activity.four_player import lobby

        game = 'shuangkou'
        state = self.setup_room(game, 'firefight')
        table = FourPlayerTable.objects.get(code=state['code'])
        table.board.update(hands=[[107, 20], [8, 13], [4, 5, 6, 53, 11], [10, 14]], turn=0)
        table.save(update_fields=['board'])
        self.act(self.players[0], game, 'play', state, cards=[107])
        waiting = lobby(game, self.players[1], table.code)['table']
        self.assertTrue(waiting['board']['must_pass'])
        self.assertTrue(waiting['board']['can_pass'])
        self.assertAlmostEqual(waiting['deadline'] - waiting['server_now'], 5, delta=.25)
        with patch('Activity.four_player.timezone.now', return_value=timezone.now() + timedelta(seconds=6)):
            following = lobby(game, self.players[2], table.code)['table']
            self.assertEqual(following['board']['turn'], 2)
            self.assertIn(1, following['board']['passed'])
            self.assertFalse(following['seats'][1]['trustee'])
            self.assertFalse(following['board']['must_pass'])
            self.assertEqual(set(following['board']['suggested']), {4, 5, 6, 53})
            self.assertEqual(following['deadline'] - following['server_now'], 35)

    def invited_room(self, game):
        self.claim(game)
        host = self.players[0] = self.space.ensure_official_user()
        details = self.client.get(f'/activities/{game}', **self.header(host)).json()['body']
        self.assertTrue(details['verified'])
        self.assertEqual(details['theme'], game)
        self.assertIsNone(details['ends_at'])
        state = self.act(host, game, 'create')['table']
        group = Chat.objects.create(space=self.space, chat_type=ChatTypeChoice.GROUP, created_by=host)
        for user in self.players:
            ChatMember.objects.create(chat=group, user=user, role=ChatMemberRoleChoice.MEMBER,
                                      status=ChatMemberStatusChoice.ACTIVE, joined_at=timezone.now())
        message = Message.create(group, host, MessageTypeChoice.ACTIVITY, json.dumps({
            'kind': 'table_room', 'activity_key': game, 'room_code': state['code'],
        }))
        reader = RequestFactory().get('/')
        reader.user = self.players[1]
        self.assertEqual(message._payload_for_type(reader)['table_room_code'], state['code'])
        for user in self.players[1:]:
            state = self.act(user, game, 'join', code=state['code'])['table']
        for user in self.players:
            state = self.act(user, game, 'ready', state, value=True)['table']
        return self.act(host, game, 'start', state)['table']

    def test_relay_invitation_and_timeout_resume(self):
        state = self.invited_room('relay')
        self.assertEqual(state['mode'], 'single')
        self.assertEqual(len(state['board']['tracks']), 1)
        table = FourPlayerTable.objects.get(code=state['code'])
        table.deadline = timezone.now()
        table.save(update_fields=['deadline'])
        reply = self.client.get('/activities/relay/table', {'code': table.code}, **self.header(self.players[1]))
        resumed = reply.json()['body']['table']
        self.assertEqual(resumed['board']['moves'], 1)
        self.assertTrue(resumed['seats'][0]['trustee'])
        table.refresh_from_db()
        self.assertEqual(resumed['board']['hand'], table.board['hands'][1])

    def test_single_call_race_preserves_deadline_and_penalizes_once(self):
        state = self.setup_room('relay')
        table = FourPlayerTable.objects.get(code=state['code'])
        table.board.update(hands=[[84, 12], [2], [9], [11]], tracks=[0], turn=0)
        table.save(update_fields=['board'])
        state = self.act(self.players[0], 'relay', 'relay_play', state, card=84, color=2, lane=0)['table']
        self.assertEqual((state['board']['turn'], state['board']['uncalled']), (2, 0))
        self.assertEqual(state['seats'][1]['remaining'], 5)
        caught = self.act(self.players[3], 'relay', 'relay_catch', state)['table']
        self.assertEqual(caught['deadline'], state['deadline'])
        self.assertEqual(caught['seats'][0]['remaining'], 3)
        self.assertTrue(self.act(self.players[0], 'relay', 'relay_call', state)['changed'])
        self.act(self.players[2], 'relay', 'relay_catch', caught, expected=400)

    def test_holdem_private_cards_exit_timeout_and_button_rotation(self):
        state = self.invited_room('holdem')
        self.assertEqual(state['board']['turn'], 3)
        self.assertEqual(len(state['board']['hand']), 2)
        self.assertEqual(state['board']['showdown'], [])
        self.assertTrue({'deck', 'players', 'hands'}.isdisjoint(state['board']))
        self.act(self.players[0], 'holdem', 'call', state, expected=400)
        deadline = state['deadline']
        self.act(self.players[1], 'holdem', 'leave', state)
        state = self.client.get('/activities/holdem/table', **self.header(self.players[3])).json()['body']['table']
        self.assertEqual(state['deadline'], deadline)
        state = self.act(self.players[3], 'holdem', 'fold', state)['table']
        table = FourPlayerTable.objects.get(code=state['code'])
        table.deadline = timezone.now()
        table.save(update_fields=['deadline'])
        state = self.client.get('/activities/holdem/table', **self.header(self.players[0])).json()['body']['table']
        self.assertEqual(state['board']['winners'], [2])
        self.assertEqual(state['board']['showdown'], [])
        self.assertEqual(state['status'], 'playing')
        self.assertFalse(FourPlayerResult.objects.filter(table=table).exists())
        self.act(self.players[1], 'holdem', 'join', code=state['code'], expected=400)
        self.act(self.players[2], 'holdem', 'check', state, expected=400)
        FourPlayerTable.objects.filter(pk=table.pk).update(deadline=timezone.now())
        stale = self.act(self.players[2], 'holdem', 'fold', state)
        self.assertTrue(stale['changed'])
        state = self.client.get('/activities/holdem/table', **self.header(self.players[2])).json()['body']['table']
        self.assertEqual(state['board']['hand_no'], 2)
        self.assertEqual(state['board']['button'], 0)
        self.assertEqual(state['board']['paid'], [0, 0, 2, 4])
        self.assertEqual(state['board']['chips'], [200, 0, 200, 196])
        self.assertNotIn('hands', state['board']['previous'])
        self.assertEqual(state['round'], 1)

    def test_holdem_elimination_spectating_and_one_champion(self):
        state = self.invited_room('holdem')
        table = FourPlayerTable.objects.get(code=state['code'])
        table.board.update(hands=[[44, 45], [40, 41], [36, 37], [32, 33]],
                           deck=[25, 18, 20, 12, 10, 5, 0, 22])
        table.save(update_fields=['board'])
        for i, action in [(3, 'raise'), (0, 'call'), (1, 'fold'), (2, 'fold')]:
            state = self.act(self.players[i], 'holdem', action, state, amount=200)['table']
        self.assertEqual(state['board']['eliminated'], [3])
        self.assertEqual(state['board']['chips'], [406, 198, 196, 0])
        FourPlayerTable.objects.filter(pk=table.pk).update(deadline=timezone.now())
        state = self.client.get('/activities/holdem/table', **self.header(self.players[3])).json()['body']['table']
        self.assertEqual(state['board']['hand'], [])
        self.assertIsNone(state['board']['limits'])
        self.act(self.players[3], 'holdem', 'trustee', state, value=True, expected=400)
        self.act(self.players[3], 'holdem', 'leave', state)
        table.refresh_from_db()
        table.board.update(hands=[[44, 45], [40, 41], [36, 37], []],
                           deck=[25, 18, 20, 12, 10, 5, 0, 22])
        table.save(update_fields=['board'])
        state = self.client.get('/activities/holdem/table', **self.header(self.players[1])).json()['body']['table']
        for i, action in [(1, 'raise'), (2, 'call'), (0, 'call')]:
            before = state
            state = self.act(self.players[i], 'holdem', action, state, amount=198)['table']
        self.assertEqual(state['status'], 'finished')
        self.assertEqual(state['board']['champion'], 0)
        self.assertEqual(state['board']['chips'], [800, 0, 0, 0])
        self.assertTrue(self.act(self.players[0], 'holdem', 'call', before)['changed'])
        results = FourPlayerResult.objects.filter(table=table)
        self.assertEqual(sorted(results.values_list('score', flat=True)), [-200, -200, -200, 600])
        self.assertEqual(results.get(won=True).user_id, self.players[0].pk)

    def test_mahjong_mode_persists_readiness_and_locks_during_play(self):
        game = 'mahjong'
        self.claim(game)
        host = self.players[0]
        state = self.act(host, game, 'create')['table']
        self.assertEqual(state['mode'], 'standard')
        self.assertEqual(state['supported_modes'], ['standard', 'hongzhong'])
        for user in self.players[1:]:
            state = self.act(user, game, 'join', code=state['code'])['table']
        for user in self.players:
            state = self.act(user, game, 'ready', state, value=True)['table']
        self.act(self.players[1], game, 'mode', state, expected=400, value='hongzhong')
        self.act(host, game, 'mode', state, expected=400, value='firefight')
        state = self.act(host, game, 'mode', state, value='hongzhong')['table']
        self.assertTrue(state['can_start'])
        self.assertTrue(all(seat['ready'] for seat in state['seats']))
        state = self.act(host, game, 'start', state)['table']
        self.assertEqual(state['mode'], 'hongzhong')
        self.assertEqual(state['board']['wall_count'], 59)
        self.assertNotIn('wall', state['board'])
        self.assertEqual(state['board']['waits'], hongzhong.waits(state['board']['hand'], []))
        self.act(host, game, 'mode', state, expected=400, value='standard')
        table = FourPlayerTable.objects.get(code=state['code'])
        table.board['hands'][0] = [0, 4, 8, 36, 40, 44, 72, 73, 74, 28, 32, 124, 60, 61]
        table.board.update(drawn=124, wall=[16, 8, 4, 32])
        table.save()
        state = self.act(host, game, 'mahjong_action', state, index=0)['table']
        self.assertEqual(state['board']['win']['unit'], 3)
        self.assertEqual([s['score'] for s in state['seats']], [9, -3, -3, -3])
        self.assertEqual(FourPlayerResult.objects.filter(table=table, mode='hongzhong').count(), 4)
        state = self.act(host, game, 'mode', state, value='standard')['table']
        self.assertEqual(state['mode'], 'standard')
        self.assertEqual(state['board']['win']['unit'], 3)

    def test_mahjong_keeps_the_wall_private_and_invites_keep_the_room(self):
        state = self.invited_room('mahjong')
        self.assertEqual(len(state['board']['hand']), 14)
        self.assertEqual(state['board']['wall_count'], 83)
        self.assertNotIn('wall', state['board'])
        self.assertNotIn('hands', state['board'])
        self.act(self.players[0], 'mahjong', 'discard', state, tile=state['board']['hand'][0])

    def test_forfeit_charges_the_quitter_and_leaves_the_partner_neutral(self):
        for game, scores in (('shuangkou', {0: -2, 1: 1, 3: 1}), ('mahjong', {0: -3, 1: 1, 2: 1, 3: 1}),
                             ('relay', {0: -3, 1: 1, 2: 1, 3: 1})):
            with self.subTest(game=game):
                state = self.setup_room(game)
                self.assertIsNone(self.act(self.players[0], game, 'leave', state)['table'])
                table = FourPlayerTable.objects.get(code=state['code'])
                self.assertEqual((table.status, table.host_position), ('finished', 1))
                self.assertEqual(table.seats.count(), 3)
                self.assertEqual(table.board['outcome'], 'forfeit')
                self.assertEqual(dict(table.results.values_list('user_id','score')),
                                 {self.players[position].pk: score for position, score in scores.items()})
                for player in self.players[1:]:
                    self.act(player, game, 'leave', state)
