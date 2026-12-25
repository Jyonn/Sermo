from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from Activity import four_player
from Activity.landlord import LandlordService, LandlordErrors
from Activity.four_player import FourPlayerErrors
from Activity.number_duel import DuelErrors
from Activity.models import (ActivityCampaign, SpaceActivity, LandlordTable, LandlordRoundResult,
                             FourPlayerTable, FourPlayerResult, NumberDuelReward)
from Activity.number_duel import NumberDuelService
from Activity.quick_voice import GAME_PHRASES, QuickVoiceErrors, send_voice
from Activity.table_activity import TABLE_MODES
from Space.models import Space
from User.models import User


class CrossSpaceGamesTests(TestCase):
    def setUp(self):
        self.local = Space.objects.create(name='Hidden local name', slug='local-room-test', email='local@example.test')
        self.foreign = Space.objects.create(name='Hidden foreign name', slug='foreign-room-test', email='foreign@example.test')
        self.host = User.create(self.local, 'Host', verified=True)
        self.guest = User.create(self.foreign, 'Guest', verified=True)
        self.observer = User.create(self.foreign, 'Observer', verified=True)
        self.basic = User.create(self.foreign, 'Basic')
        self.runs = {}
        for mode in (*TABLE_MODES, 'number_duel'):
            campaign, _ = ActivityCampaign.objects.get_or_create(key=mode, defaults={
                'title': mode, 'config': {'mode': mode},
            })
            self.runs[mode] = [SpaceActivity.objects.create(campaign=campaign, space=space)
                               for space in (self.local, self.foreign)]

    def move(self, mode, table, action, value=None, user=None):
        service = LandlordService if mode == 'landlord' else four_player
        return service.act(mode, user or self.host, dict(code=table['code'], action=action, value=value,
                                                         version=table['version'], round=table['round']))['table']

    def test_bot_seat_lifecycle(self):
        mode = 'mahjong'
        empty = four_player.act(mode, self.host, dict(action='create'))['table']
        room = self.move(mode, empty, 'add_bot', 1)
        self.assertEqual(len(self.move(mode, empty, 'add_bot', 2)['seats']), 2)  # stale
        summary, = four_player.lobby(mode, self.guest)['rooms']
        self.assertEqual((summary['count'], summary['bots']), (2, 1))
        for action, value in [('add_bot', 1), ('add_bot', True), ('add_bot', 4), ('seat', 1), ('remove_bot', 0)]:
            with self.assertRaises(type(FourPlayerErrors.INVALID)):
                self.move(mode, room, action, value)
        guest = four_player.act(mode, self.guest, dict(action='join', code=room['code']))['table']
        self.assertEqual(guest['your_seat'], 2)
        self.move(mode, guest, 'leave')
        guest = four_player.lobby(mode, self.guest)['table']
        self.assertEqual(guest['host'], 2)
        self.assertFalse(guest['seats'][0]['offline'])
        guest = self.move(mode, guest, 'remove_bot', 1, self.guest)
        self.assertEqual(len(guest['seats']), 1)
        guest = self.move(mode, guest, 'add_bot', 0, self.guest)
        self.move(mode, guest, 'leave', user=self.guest)
        self.assertEqual(FourPlayerTable.objects.get(code=room['code']).status, 'abandoned')

    def test_bot_tables_play_unranked_and_rematch(self):
        for mode in TABLE_MODES:
            with self.subTest(mode=mode):
                landlord = mode == 'landlord'
                service = LandlordService if landlord else four_player
                model = LandlordTable if landlord else FourPlayerTable
                room = service.act(mode, self.host, dict(action='create'))['table']
                for pos in ([1, 2] if landlord else [3] if mode in ('relay', 'holdem') else [1, 2, 3]):
                    room = self.move(mode, room, 'add_bot', pos)
                if not landlord:
                    room = self.move(mode, room, 'ready', True)
                    self.assertTrue(room['can_start'])
                    room = self.move(mode, room, 'start')
                self.assertTrue(room['practice'])
                self.assertNotIn('hand', room['seats'][1])
                self.assertTrue(room['seats'][1]['member']['bot'])
                self.assertTrue(room['seats'][1]['trustee'])
                self.assertEqual(model.objects.get(code=room['code']).seats.count(), 1)
                room = self.move(mode, room, 'trustee', True)
                for _ in range(900):
                    if room['status'] == 'finished':
                        break
                    model.objects.filter(code=room['code']).update(deadline=timezone.now())
                    room = service.lobby(mode, self.host)['table']
                self.assertEqual(room['status'], 'finished')
                room = self.move(mode, room, 'ready', True)
                room = self.move(mode, room, 'start')
                self.assertTrue(room['seats'][1]['trustee'])
                self.move(mode, room, 'leave')
                self.assertFalse(FourPlayerResult.objects.exists())
                self.assertFalse(LandlordRoundResult.objects.exists())

    def test_duel_bot_practice(self):
        def act(action, **kwargs):
            return NumberDuelService.act('number_duel', self.host, dict(action=action, **kwargs))
        room = act('create', room_flow=2)
        duel = act('add_bot', id=room['id'])
        self.assertTrue(duel['opponent']['bot'])
        self.assertIsNone(duel['opponent_secret'])
        self.assertFalse(duel['funded'])
        self.assertFalse(NumberDuelService.lobby('number_duel', self.guest)['rooms'])
        duel = act('secret', id=room['id'], value='1234')
        for i in range(1, 31):
            duel = act('guess', id=room['id'], round=i, value='1111')
            self.assertEqual(len(duel['guesses']), 2 * i)
            if duel['status'] == 'finished':
                break
        self.assertEqual(duel['status'], 'finished')
        self.assertFalse(NumberDuelReward.objects.exists())
        self.assertEqual(NumberDuelService.lobby('number_duel', self.host)['daily']['matches'], 0)

    def test_waiting_tables_are_discoverable_across_spaces_with_reconnect_and_voice(self):
        from Activity.room_lifecycle import playing_game
        for mode in TABLE_MODES:
            with self.subTest(mode=mode):
                service = LandlordService if mode == 'landlord' else four_player
                room = service.act(mode, self.host, {'action': 'create'})['table']
                self.assertEqual(playing_game(self.host.pk, timezone.now())['key'], mode)
                code = room['code']
                waiting, = service.lobby(mode, self.guest)['rooms']
                self.assertEqual(waiting['code'], code)
                self.assertEqual(waiting['count'], 1)
                self.assertTrue(waiting['host']['other_space'])
                self.assertNotIn('space_id', waiting['host'])
                self.assertNotIn('Hidden', str(waiting))
                self.assertNotIn('seats', waiting)
                self.assertFalse(service.lobby(mode, self.host)['rooms'])
                self.assertIsNone(service.lobby(mode, self.observer, code)['table'])
                with self.assertRaises(type(LandlordErrors.ACCOUNT if mode == 'landlord' else FourPlayerErrors.ACCOUNT)):
                    service.act(mode, self.basic, {'action': 'join', 'code': code})
                guest = service.act(mode, self.guest, {'action': 'join', 'code': code})['table']
                host = service.lobby(mode, self.host)['table']
                for snapshot, viewer in ((guest, self.guest), (host, self.host)):
                    by_id = {s['member']['user_id']: s['member'] for s in snapshot['seats']}
                    self.assertFalse(by_id[viewer.pk]['other_space'])
                    other = self.host if viewer.pk == self.guest.pk else self.guest
                    self.assertTrue(by_id[other.pk]['other_space'])
                    self.assertNotIn('space_id', by_id[other.pk])
                    self.assertNotIn('Hidden', str(snapshot))
                preset = GAME_PHRASES[mode][0]
                with self.assertRaises(type(QuickVoiceErrors.INVALID)):
                    send_voice(mode, self.guest, {'code': code, 'phrase': GAME_PHRASES['number_duel'][0]})
                with self.assertRaises(type(QuickVoiceErrors.UNAVAILABLE)):
                    send_voice(mode, self.observer, {'code':code, 'phrase':preset})
                sent = send_voice(mode, self.guest, {'code':code, 'phrase':preset})
                self.assertEqual(service.lobby(mode, self.host, code)['table']['quick_voice']['messages'], sent['messages'])
                for member in (self.host, self.guest):
                    current = service.lobby(mode, member)['table']
                    service.act(mode, member, dict(action='leave', version=current['version'], code=code,
                                                   round=current['round']))

    def test_number_duel_code_join_and_member_only_match(self):
        from Activity.room_lifecycle import playing_game
        game = NumberDuelService
        room = game.act('number_duel', self.host, {'action':'create','room_flow':2})
        self.assertEqual(playing_game(self.host.pk, timezone.now())['key'], 'number_duel')
        code = room['code']
        waiting, = game.lobby('number_duel', self.guest)['rooms']
        self.assertTrue(waiting['host']['other_space'])
        self.assertEqual(waiting['code'], code)
        self.assertFalse(game.lobby('number_duel', self.basic)['rooms'])
        preview = game.lobby('number_duel', self.guest, room_code=code)
        self.assertTrue(preview['room']['other_space'])
        self.assertIsNone(preview['match'])
        guest = game.act('number_duel', self.guest, {'action':'join','room_flow':2,'code':code})
        self.assertTrue(guest['opponent']['other_space'])
        self.assertFalse(game.lobby('number_duel', self.observer)['rooms'])
        host = game.lobby('number_duel', self.host)['match']
        self.assertTrue(host['opponent']['other_space'])
        self.assertEqual(game.lobby('number_duel', self.guest)['current_code'], code)
        with self.assertRaises(type(DuelErrors.FORBIDDEN)):
            game.lobby('number_duel', self.observer, match_id=room['id'])
        with self.assertRaises(type(DuelErrors.CLOSED)):
            game.lobby('number_duel', self.observer, room_code=code)
        sent = send_voice('number_duel', self.guest, {'code':code, 'phrase':'duel_good_deduction'})
        self.assertEqual(game.lobby('number_duel', self.host)['match']['quick_voice']['messages'], sent['messages'])

    def test_cross_space_target_run_must_be_active(self):
        room = LandlordService.act('landlord', self.host, {'action':'create'})['table']
        run = self.runs['landlord'][0]
        run.ends_at = timezone.now() - timedelta(seconds=1)
        run.save(update_fields=['ends_at'])
        self.assertFalse(LandlordService.lobby('landlord', self.guest)['rooms'])
        with self.assertRaises(type(LandlordErrors.TABLE)):
            LandlordService.act('landlord', self.guest, {'action':'join','code':room['code']})

    def test_local_rankings_include_away_result_and_exclude_foreign_players(self):
        table = LandlordTable.objects.create(run=self.runs['landlord'][0], code='ABCDEFGH', status='finished')
        for person, score in ((self.host, -2), (self.guest, 2)):
            LandlordRoundResult.objects.create(table=table, user=person, round_number=1,
                                               score=score, won=score > 0, finished_at=timezone.now())
        for person in (self.guest, self.host):
            rank = LandlordService.leaderboard('landlord', person, None)
            self.assertEqual(rank['mine']['games'], 1)
            self.assertEqual([row['member']['user_id'] for row in rank['rows']], [person.pk])

    def test_http_cross_space_reconnect_and_ready_action(self):
        from utils.auth import get_login_token
        def headers(person):
            return {'HTTP_AUTHORIZATION':'Bearer ' + get_login_token(person)['auth']}
        def act(person, **data):
            reply = self.client.post('/activities/relay/table', data, content_type='application/json',
                                     **headers(person))
            self.assertEqual(reply.status_code, 200, reply.content)
            return reply.json()['body']['table']
        room = act(self.host, action='create')
        preview = self.client.get('/activities/relay/table', **headers(self.guest))
        entry, = preview.json()['body']['rooms']
        self.assertEqual(entry['code'], room['code'])
        guest = act(self.guest, action='join', code=entry['code'])
        ready = act(self.guest, action='ready', code=room['code'], round=guest['round'],
                    version=guest['version'], value=True)
        self.assertTrue(ready['seats'][ready['your_seat']]['ready'])
        reply = self.client.get('/activities/relay/table', **headers(self.guest))
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json()['body']['table']['code'], room['code'])

    def test_duel_daily_quota_follows_member_and_not_host_space(self):
        from Activity.models import NumberDuel, NumberDuelReward
        duel = NumberDuel.objects.create(run=self.runs['number_duel'][0], host=self.host, guest=self.guest,
            code='ABCDEFGH', status='finished', deadline=timezone.now(), finished_at=timezone.now())
        NumberDuelReward.objects.create(duel=duel, user=self.guest, opponent=self.host,
                                        date=NumberDuelService.day(), points=10, reason='rewarded', counted=True)
        daily = NumberDuelService.daily(self.guest, self.runs['number_duel'][1])
        self.assertEqual((daily['matches'], daily['points']), (1, 10))
        lobby = NumberDuelService.lobby('number_duel', self.guest)
        self.assertTrue(lobby['history'][0]['other_space'])
        self.assertEqual(lobby['leaders'][0]['user_id'], self.guest.pk)
        self.assertEqual(NumberDuelService.lobby('number_duel', self.host)['leaders'], [])

    def test_same_verified_email_cannot_take_a_second_seat(self):
        for user in (self.host, self.guest):
            user.email = 'same@example.test'
            user.email_verified_at = timezone.now()
            user.save(update_fields=['email', 'email_verified_at'])
        for key, game, errors in (('landlord', LandlordService, LandlordErrors),
                                  ('relay', four_player, FourPlayerErrors),
                                  ('number_duel', NumberDuelService, DuelErrors)):
            data = game.act(key, self.host, {'action': 'create', 'room_flow': 2})
            code = data.get('table', data)['code']
            self.assertFalse(game.lobby(key, self.guest)['rooms'])
            with self.assertRaises(type(errors.IDENTITY)) as raised:
                game.act(key, self.guest, {'action': 'join', 'code': code, 'room_flow': 2})
            self.assertIs(raised.exception, errors.IDENTITY)
            if key != 'number_duel':
                game.act(key, self.host, dict(action='leave', code=code, version=data['table']['version'],
                                              round=data['table']['round']))

    def test_phone_admission_across_campaigns_and_reentry(self):
        for person, phone in ((self.host, '13800000000'), (self.guest, '+8613800000000')):
            person.phone, person.phone_verified_at = phone, timezone.now()
            person.save(update_fields=['phone', 'phone_verified_at'])
        room = four_player.act('relay', self.host, dict(action='create'))['table']
        self.assertEqual(four_player.act('relay', self.host, dict(action='create'))['table']['code'], room['code'])
        for key, game, error in [('landlord', LandlordService, LandlordErrors.BUSY),
                                 ('holdem', four_player, FourPlayerErrors.BUSY),
                                 ('number_duel', NumberDuelService, DuelErrors.BUSY)]:
            for member in (self.guest, self.host):
                with self.assertRaises(type(error)) as raised:
                    game.act(key, member, dict(action='create', room_flow=2))
                self.assertIs(raised.exception, error)
        four_player.act('relay', self.host, dict(action='leave', round=0, version=room['version'], code=room['code']))
        NumberDuelService.act('number_duel', self.guest, dict(action='create', room_flow=2))
        with self.assertRaises(type(LandlordErrors.BUSY)):
            LandlordService.act('landlord', self.host, dict(action='create'))

    def test_swap_consent_host_and_ready_follow_player(self):
        game = 'shuangkou'
        room = four_player.act(game, self.host, dict(action='create'))['table']
        code = room['code']
        four_player.act(game, self.guest, dict(action='join', code=code))

        def send(user, action, value):
            current = four_player.lobby(game, user)['table']
            return four_player.act(game, user, dict(action=action, value=value, code=code,
                                                     version=current['version'], round=0))['table']

        send(self.host, 'ready', True)
        self.assertEqual(send(self.host, 'seat', 3)['host'], 3)
        self.assertEqual(send(self.host, 'seat', 1)['swap'], dict(source=3, target=1))
        with self.assertRaises(type(FourPlayerErrors.INVALID)):
            send(self.host, 'swap', True)
        self.assertIsNone(send(self.guest, 'swap', False)['swap'])
        send(self.host, 'seat', 1)
        result = send(self.guest, 'swap', True)
        self.assertEqual((result['host'], result['your_seat']), (1, 3))
        self.assertTrue(next(s['ready'] for s in result['seats'] if s['position'] == 1))
        with self.assertRaises(type(FourPlayerErrors.INVALID)):
            send(self.guest, 'swap', True)

    def test_swap_expires_and_old_request_cannot_transfer_a_new_seat(self):
        from Activity.models import FourPlayerTable
        key = 'relay'
        code = four_player.act(key, self.host, dict(action='create'))['table']['code']
        guest = four_player.act(key, self.guest, dict(action='join', code=code))['table']
        offered = four_player.act(key, self.host, dict(action='seat', value=1, round=0,
                                                        version=guest['version'], code=code))['table']
        table = FourPlayerTable.objects.get(code=code)
        table.room_state['swap']['until'] = timezone.now().timestamp() - 1
        table.save(update_fields=['room_state'])
        with self.assertRaises(type(FourPlayerErrors.INVALID)):
            four_player.act(key, self.guest, dict(action='swap', value=True, round=0,
                                                   version=offered['version'], code=code))
        self.assertIsNone(four_player.lobby(key, self.guest)['table']['swap'])
        table.room_state[str(self.host.pk)] = timezone.now().timestamp() - 45
        table.save(update_fields=['room_state'])
        LandlordService.act('landlord', self.host, dict(action='create'))
        self.assertFalse(table.seats.filter(user=self.host).exists())
        table.refresh_from_db()
        self.assertEqual(table.host_position, 1)

    def test_room_timeout_and_presence(self):
        from Activity.room_lifecycle import playing_game
        from User.presence import public_presence
        from django.core.management import call_command
        game = 'landlord'
        room = LandlordService.act(game, self.host, dict(action='create'))['table']
        self.assertEqual(playing_game(self.host.pk, timezone.now())['key'], game)
        self.assertIsNone(playing_game(self.guest.pk, timezone.now()))
        code = room['code']
        LandlordService.act(game, self.guest, dict(action='join', code=code))
        self.assertEqual(playing_game(self.guest.pk, timezone.now())['key'], game)
        row = LandlordTable.objects.get(code=code)

        def absent(seconds):
            row.room_state[str(self.host.pk)] = timezone.now().timestamp() - seconds
            row.save(update_fields=['room_state'])

        absent(11)
        self.assertTrue(LandlordService.lobby(game, self.guest)['table']['seats'][0]['offline'])
        absent(41)
        self.assertIsNone(playing_game(self.host.pk, timezone.now()))
        call_command('tick_game_rooms')
        self.assertIsNone(LandlordService.lobby(game, self.host)['table'])
        self.assertEqual(LandlordService.lobby(game, self.guest)['table']['host'], 1)
        for user in (self.host, self.observer):
            LandlordService.act(game, user, dict(action='join', code=code))
        self.host.interface_preferences = dict(presence_mode='busy')
        self.assertEqual(public_presence(self.host)['presence_status'], 'busy')
        self.assertEqual(playing_game(self.host.pk, timezone.now())['key'], game)
        row.refresh_from_db()
        absent(41)
        call_command('tick_game_rooms')
        self.assertTrue(row.seats.get(user=self.host).trustee)
        self.assertEqual(row.seats.count(), 3)

    def test_only_open_seats_in_the_matching_game_are_listed(self):
        from Activity.models import FourPlayerTable
        room = four_player.act('mahjong', self.host, {'action': 'create'})['table']
        self.assertFalse(four_player.lobby('relay', self.guest)['rooms'])
        table = FourPlayerTable.objects.filter(code=room['code'])
        table.update(status='playing')
        self.assertFalse(four_player.lobby('mahjong', self.guest)['rooms'])
        table.update(status='waiting', updated_at=timezone.now() - timedelta(minutes=31))
        self.assertFalse(four_player.lobby('mahjong', self.guest)['rooms'])
        with self.assertRaises(type(FourPlayerErrors.TABLE)):
            four_player.act('mahjong', self.guest, {'action': 'join', 'code': room['code']})

        room = LandlordService.act('landlord', self.host, {'action': 'create'})['table']
        for user in (self.guest, self.observer):
            LandlordService.act('landlord', user, {'action': 'join', 'code': room['code']})
        fourth = User.create(self.local, 'Fourth', verified=True)
        self.assertFalse(LandlordService.lobby('landlord', fourth)['rooms'])
