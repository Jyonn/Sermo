import json
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from Activity.experience import activity_catalog_item, activity_experience
from Activity.models import ActivityCampaign, ActivityService
from Space.models import Space
from User.models import User
from utils import auth


class ActivityPageContractTests(SimpleTestCase):
    def test_revision_covers_approved_content_only(self):
        config = {'experience': {'schema': 1, 'sections': [{'kind': 'text', 'body': 'Morning', 'html': '<script>'}]}}
        original = activity_experience(config)
        self.assertEqual(original['sections'], [{'kind': 'text', 'body': 'Morning'}])
        self.assertEqual(activity_experience({**config, 'internal': 'private'}), original)
        config['experience']['sections'][0]['body'] = 'Evening'
        self.assertNotEqual(activity_experience(config)['revision'], original['revision'])

    def test_rejects_unsupported_actions_and_images(self):
        for content in ({'actions': ['https://example.com']}, {'actions': ['contribute', 'contribute']},
                        {'sections': [{'kind': 'image', 'url': 'javascript:alert(1)'}]}, {'schema': 2}):
            with self.subTest(content=content):
                self.assertIsNone(activity_experience({'experience': {'schema': 1, **content}}))

    def test_catalog_excludes_activity_code_and_user_media(self):
        payload = {
            'key': 'pack', 'experience': {'schema': 1}, 'official_user': {'name': 'Admin'},
            'bgm': {'tracks': [{'owned': True, 'uri': 'private'}]},
            'record_shop': {'points': 7, 'thresholds': [10, 20], 'albums': {'a': []}},
        }
        self.assertEqual(activity_catalog_item(payload), {
            'key': 'pack', 'bgm': {'tracks': [{'owned': True}]}, 'record_shop': {'points': 7, 'thresholds': [10, 20]},
        })


class ActivityPagePublicationTests(TestCase):
    def test_publish_update_and_claim_on_same_activity_key(self):
        space = Space.objects.create(name='Space', slug='activity-package', email='owner@example.com',
                                     group_square_enabled=True, admin_phone_verified_at=timezone.now())
        member = User.create(space, 'Member', verified=True)
        headers = {'HTTP_AUTHORIZATION': f'Bearer {auth.get_login_token(member)["auth"]}'}
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / 'page.json'
            manifest = {'schema': 1, 'sections': [{'kind': 'text', 'body': 'First'}], 'actions': ['claim_personal']}
            file.write_text(json.dumps(manifest))
            call_command('configure_activity_experience', 'pack', file, create=True, title='Pack', days=7, personal_target=1,
                         personal_reward='bubble:bubble.activity-pack:baxian-lv')
            campaign = ActivityCampaign.objects.get(key='pack')
            ActivityService.claim_for_space(campaign, space)
            ActivityService.record_event(member, campaign.event_key, 'fixture-post')

            catalog = self.client.get('/activities/active?view=catalog', **headers)
            row = next(item for item in catalog.json()['body'] if item['key'] == 'pack')
            self.assertNotIn('experience', row)
            self.assertTrue(row['newly_claimed'])
            previous = self.client.get('/activities/pack', **headers)
            self.assertEqual(previous.headers['Cache-Control'], 'private, no-store')
            self.assertTrue(previous.json()['body']['personal_reward_claimable'])

            manifest['sections'][0]['body'] = 'Second'
            file.write_text(json.dumps(manifest))
            call_command('configure_activity_experience', 'pack', file)
            result = self.client.post('/activities/pack/personal-reward/claim', **headers)
            self.assertEqual(result.status_code, 200, result.content)
            detail = result.json()['body']
            self.assertEqual(detail['personal_reward']['reward_id'], 'bubble.activity-pack')
            self.assertEqual(detail['experience']['sections'][0]['body'], 'Second')
            self.assertNotEqual(detail['experience']['revision'], previous.json()['body']['experience']['revision'])

            file.write_text(json.dumps({'schema': 1, 'actions': ['unsupported']}))
            with self.assertRaises(CommandError):
                call_command('configure_activity_experience', 'pack', file)
            campaign.refresh_from_db()
            self.assertEqual(activity_experience(campaign.config), detail['experience'])
