import json
from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from Activity.models import ActivityCampaign, SpaceActivity, LandlordTable, LandlordRoundResult
from Space.models import Space
from User.models import User
from utils.auth import get_login_token


class ClubTests(TestCase):
    def setUp(self):
        space = Space.objects.create(name='Home',slug='here',email='home@example.org')
        other = Space.objects.create(name='Other',slug='there',email='there@example.org')
        self.team = [User.create(space,name,verified=True) for name in 'ABCD']
        self.outside = User.create(other,'E',verified=True)
        self.game = SpaceActivity.objects.create(space=space,campaign=ActivityCampaign.objects.get(key='landlord'),
            claimed_at=timezone.now()-timedelta(days=1))
        self.url = '/activities/club/space'

    def call(self, user, query='', **payload):
        headers=dict(HTTP_AUTHORIZATION='Bearer '+get_login_token(user)['auth'])
        result = self.client.post(self.url, data=json.dumps(payload),content_type='application/json', **headers) if payload else self.client.get(self.url+query,**headers)
        return result.json()['body']

    def test_retired_reservations_do_not_accept_legacy_clients(self):
        from Activity.models import ClubFixture
        user = self.team[0]
        self.assertEqual(self.call(user)['fixtures'], [])
        self.assertIsNone(self.call(user, action='create', at=int(timezone.now().timestamp()+600),
                                    key='landlord', capacity=3))
        self.assertFalse(ClubFixture.objects.exists())
        for action in ('join', 'cancel', 'leave'):
            self.assertIsNone(self.call(user, action=action, id=1))

    def test_ended_round_can_reopen_but_full_or_stale_tables_do_not_prompt(self):
        from Activity.models import LandlordSeat
        from Friendship.actions import invitation_rooms
        table=LandlordTable.objects.create(run=self.game,code='K2234567',status='finished')
        LandlordSeat.objects.create(table=table,user=self.team[0],position=0)
        ref=dict(activity_key='landlord',room_code=table.code)
        def status():
            return dict(invitation_rooms(self.team[1],[ref])).get(('landlord',table.code))
        self.assertEqual(status(),'open')
        table.room_state={'bots':[{},{}]}
        table.save()
        self.assertIsNone(status())
        LandlordTable.objects.filter(pk=table.pk).update(room_state=None,updated_at=timezone.now()-timedelta(minutes=3))
        self.assertIsNone(status())

    def test_scores_private_history(self):
        table=LandlordTable.objects.create(run=self.game,code='K2234567')
        for player in [self.team[0],self.outside]:
            LandlordRoundResult.objects.create(table=table,user=player,round_number=1,score=9,won=True,finished_at=timezone.now())
        record=self.call(self.team[0],'?key=landlord')
        self.assertEqual(record['mine']['wins'],1)
        self.assertTrue(record['recent'][0]['won'])
        self.assertEqual(len(record['weekly']),1)
        self.assertNotIn(table.code,str(record))
        self.assertEqual(self.call(self.team[1],'?key=landlord')['recent'],[])
        self.assertIsNone(self.call(self.outside,'?key=landlord'))
