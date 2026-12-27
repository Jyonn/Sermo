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

    def test_waitlist_owner_duplicate_and_scope(self):
        a,b,c,d = self.team
        data=dict(action='create',at=int(timezone.now().timestamp()+600),key='landlord',capacity=99)
        self.assertTrue(self.call(a,**data))
        self.assertTrue(self.call(a,**data))
        record, = self.call(a)['fixtures']
        self.assertEqual(record['capacity'],3)
        fid=record['id']
        self.assertEqual(self.call(self.outside)['fixtures'],[])
        self.assertIsNone(self.call(self.outside,action='join',id=fid))
        for player in (b,b,c,d):
            self.assertTrue(self.call(player,action='join',id=fid))
        self.assertEqual(self.call(d)['fixtures'][0]['position'],3)
        self.assertIsNone(self.call(b,action='cancel',id=fid))
        self.call(b,action='leave',id=fid)
        self.assertEqual(self.call(d)['fixtures'][0]['position'],2)
        self.call(a,action='cancel',id=fid)
        self.assertEqual(self.call(d)['fixtures'],[])
        self.assertIsNone(self.call(d,action='join',id=fid))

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
