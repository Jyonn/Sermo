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

    def test_tables_admit_code_only_mark_members_reconnect_and_voice(self):
        for mode in TABLE_MODES:
            with self.subTest(mode=mode):
                service = LandlordService if mode == 'landlord' else four_player
                room = service.act(mode, self.host, {'action': 'create'})['table']
                code = room['code']
                self.assertEqual(service.lobby(mode, self.guest)['rooms'], [])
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
        preview = game.lobby('number_duel', self.guest, room_code=code)
        self.assertTrue(preview['room']['other_space'])
        self.assertIsNone(preview['match'])
        guest = game.act('number_duel', self.guest, {'action':'join','room_flow':2,'code':code})
        self.assertTrue(guest['opponent']['other_space'])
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
