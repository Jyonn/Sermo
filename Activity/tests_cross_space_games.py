from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from Activity import four_player
from Activity.landlord import LandlordService, LandlordErrors
from Activity.four_player import FourPlayerErrors
from Activity.number_duel import DuelErrors
from Activity.models import ActivityCampaign, SpaceActivity, LandlordTable, LandlordRoundResult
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

    def test_waiting_tables_are_discoverable_across_spaces_with_reconnect_and_voice(self):
        for mode in TABLE_MODES:
            with self.subTest(mode=mode):
                service = LandlordService if mode == 'landlord' else four_player
                room = service.act(mode, self.host, {'action': 'create'})['table']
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

    def test_number_duel_code_join_and_member_only_match(self):
        game = NumberDuelService
        room = game.act('number_duel', self.host, {'action':'create','room_flow':2})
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
