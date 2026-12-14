import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from Chat import tests_research as fixtures
from Chat.management.commands.remind_research_deadlines import schedule
from Chat.models import ChatMember, ChatMemberStatusChoice, ChatUserPreference, ResearchProject
from Chat.research_notifications import deliverable, destination
from Chat.research_workflow import today
from User.models import NotificationDelivery, NotificationEvent
from utils import auth
from utils.webpush import notification_payload


class CollaborationTests(TestCase):
    call = fixtures.ResearchTests.call
    create = fixtures.ResearchTests.create
    member = fixtures.ResearchTests.member
    update = fixtures.ResearchTests.update

    def setUp(self):
        fixtures.ResearchTests.setUp(self)
        patch.object(NotificationEvent, '_enqueue_deliveries_after_commit').start()
        self.p = self.create()
        self.member(self.p, self.student)
        self.member(self.p, self.other)
        self.data = dict(action='task', title='Compare runs', body='Private instructions',
                         assignees=[self.student.pk], reporting={'daily': {'amount': 0}},
                         start=today().isoformat(), end=today().isoformat(), deadline_alert=True,
                         steps=[{'title': 'Verify sources'}, {'title': 'Run baseline'}])
        self.change(self.data)
        self.task = self.p['tasks'][0]
        self.task_id = self.task['id']

    def change(self, body, user=None, expected=200):
        response = self.update(self.p, body, user)
        self.assertEqual(response.status_code, expected, response.content)
        if expected == 200:
            self.p = response.json()['body']

    def inbox(self, user, body=None, query='', expected=200):
        path = '/research/inbox/' + query
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + auth.get_login_token(user)['auth']}
        response = (self.client.get(path, **headers) if body is None else
                    self.client.post(path, json.dumps(body), content_type='application/json', **headers))
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()['body']

    def test_visible_workbench_detects_changes_without_new_notifications(self):
        def watch():
            return self.inbox(self.owner, query='?brief=1&watch=1')
        first = watch()
        self.assertEqual(first, watch())
        self.assertEqual(set(first), {'unread', 'latest', 'change_token', 'invitations'})
        self.assertEqual(first['invitations'], 0)
        self.assertNotIn('change_token', self.inbox(self.owner, query='?brief=1'))
        self.change(dict(action='settings', title='New title', description='Private'))
        next_state = watch()
        self.assertNotEqual(first['change_token'], next_state['change_token'])
        self.assertEqual(first['latest'], next_state['latest'])
        with patch('Chat.research_workflow.today', return_value=today()+timedelta(days=1)):
            self.assertNotEqual(next_state['change_token'], watch()['change_token'])

    def test_private_handoff_review_revisions_and_stale_pushes(self):
        submit = dict(action='submit_delivery', task_id=self.task_id, body='Private protocol link')
        self.change(submit, self.student, 403)
        self.change(dict(self.data, action='task_edit', task_id=self.task_id, requires_review=True,
                         assignees=[self.student.pk, self.other.pk]))
        self.change(submit, self.owner, 403)
        schedule(self.p['id'], today())
        due = NotificationEvent.objects.get(payload__notice='deadline', user=self.student)
        self.assertTrue(deliverable(due))
        self.change(submit, self.student)
        self.assertFalse(deliverable(due))
        self.change(submit, self.student, 409)
        record = self.p['tasks'][0]['deliveries'][0]
        self.assertEqual(record['status'], 'pending')
        self.assertEqual(self.call(self.other, id=self.p['id']).json()['body']['tasks'][0]['deliveries'], [])
        event = NotificationEvent.objects.get(payload__notice='submit_delivery')
        self.assertTrue(deliverable(event))
        self.assertEqual(event.user, self.owner)
        self.assertNotIn(submit['body'], str(event.payload))
        self.assertEqual(self.inbox(self.owner)['items'][0]['delivery_id'], record['id'])
        mentor = self.call(self.owner, id=self.p['id']).json()['body']
        self.assertEqual(mentor['workflow']['todos'][0]['kind'], 'review')
        self.assertEqual(mentor['workflow']['todos'][0]['id'], record['id'])
        review = dict(action='review_delivery', task_id=self.task_id, delivery_id=record['id'], result='changes')
        self.change(review, self.student, 403)
        self.change(review, self.other, 403)
        self.change(review, self.owner, 400)
        event.refresh_from_db()
        self.assertFalse(event.is_read)
        self.change(dict(review, note='Correct the source'))
        event.refresh_from_db()
        self.assertTrue(event.is_read)
        self.assertFalse(deliverable(event))
        changed = NotificationEvent.objects.get(payload__notice='changes')
        self.assertTrue(deliverable(changed))
        self.assertEqual(changed.user, self.student)
        self.assertNotIn('Correct the source', str(changed.payload))
        self.assertNotIn('Correct the source', str(self.call(self.other, id=self.p['id']).json()))
        student = self.call(self.student, id=self.p['id']).json()['body']
        self.assertEqual(student['workflow']['todos'][0]['kind'], 'revise')
        self.change(dict(submit, body='Revised'), self.student)
        changed.refresh_from_db()
        self.assertTrue(changed.is_read)
        self.assertFalse(deliverable(changed))
        self.change(dict(review, result='accepted'), self.owner, 409)
        current = self.p['tasks'][0]['deliveries'][0]
        self.change(dict(review, result='accepted', delivery_id=current['id']))
        self.assertEqual([e['status'] for e in self.p['tasks'][0]['deliveries']], ['accepted', 'changes'])
        self.assertTrue(deliverable(NotificationEvent.objects.get(payload__notice='accepted')))
        self.assertEqual(self.p['workflow']['todos'], [])
        self.change(submit, self.student, 409)
        self.assertEqual([r['kind'] for r in self.call(self.student, id=self.p['id']).json()['body']['workflow']['todos']], ['daily'])

    @patch('Chat.research_resources.sign_private_download_url', return_value='https://example.test/temporary')
    def test_handoff_files_and_feedback_stay_with_the_version_and_participants(self, sign):
        from Message.models import MediaAsset, MediaResource
        from Chat.models import ResearchEvidence, ResearchResource
        def upload(member, name):
            asset = MediaAsset.objects.create(source_key=name, source_uri='https://example.test/' + name,
                                               kind=MediaAsset.KIND_FILE, status=MediaAsset.STATUS_READY, file_size=512)
            return MediaResource.acquire(member, asset, MediaAsset.KIND_FILE, name).pk

        original = upload(self.student, 'trial.pdf')
        corrected = upload(self.student, 'revised.pdf')
        annotated = upload(self.owner, 'comments.pdf')
        self.change(dict(self.data, action='task_edit', task_id=self.task_id, requires_review=True,
                         assignees=[self.student.pk, self.other.pk]))
        submit = dict(action='submit_delivery', task_id=self.task_id, body='Summary')
        for invalid in [[original, original], [original] * 7, [annotated], [True], 'invalid']:
            self.change(dict(submit, files=invalid), self.student, 400)
        self.assertFalse(ResearchEvidence.objects.exists())
        self.change(dict(submit, files=[original]), self.student)
        entry = self.p['tasks'][0]['deliveries'][0]
        self.assertEqual(entry['files'], [dict(id=original, name='trial.pdf', size=512)])
        self.change(dict(action='review_delivery', task_id=self.task_id, delivery_id=entry['id'],
                         result='changes', note='Check table 2', files=[annotated]))
        self.change(dict(submit, files=[corrected]), self.student)
        latest, earlier = self.p['tasks'][0]['deliveries']
        self.assertEqual(earlier['feedback'][0]['id'], annotated)
        self.assertNotIn('feedback', latest)
        self.assertNotIn('trial.pdf', str(self.call(self.other, id=self.p['id']).json()))
        self.assertEqual(ResearchEvidence.objects.count(), 3)
        self.assertFalse(ResearchResource.objects.exists())

        def preview(viewer, file_id, version=entry):
            return self.client.post(f"/research/{self.p['id']}/resources/",
                                    json.dumps(dict(action='open_delivery', task_id=self.task_id,
                                                    delivery_id=version['id'], resource_id=file_id)),
                                    content_type='application/json',
                                    HTTP_AUTHORIZATION='Bearer ' + auth.get_login_token(viewer)['auth'])

        self.assertEqual(preview(self.student, original, latest).status_code, 404)
        self.assertEqual(preview(self.other, original).status_code, 404)
        self.assertEqual(preview(self.other, annotated).status_code, 404)
        sign.assert_not_called()
        self.assertEqual(preview(self.owner, original).json()['body']['name'], 'trial.pdf')
        self.assertEqual(preview(self.student, annotated).json()['body']['name'], 'comments.pdf')
        self.assertEqual(preview(self.owner, corrected, latest).status_code, 200)
        ChatMember.objects.filter(chat_id=self.p['chat_id'], user=self.student).update(status=ChatMemberStatusChoice.LEFT)
        self.assertEqual(preview(self.student, annotated).status_code, 404)

    def test_handoff_rechecks_membership_reassignment_archiving_and_versions(self):
        enable = dict(self.data, action='task_edit', task_id=self.task_id, requires_review=True)
        submit = dict(action='submit_delivery', task_id=self.task_id, body='Private draft')
        self.change(enable)
        self.change(submit, self.other, 403)
        before = self.p
        self.change(submit, self.student)
        self.assertEqual(self.update(before, submit, self.student).status_code, 409)
        event = NotificationEvent.objects.get(payload__notice='submit_delivery')
        self.change(dict(enable, assignees=[self.other.pk]))
        self.assertFalse(deliverable(event))
        self.assertEqual(self.p['workflow']['todos'], [])
        self.change(enable)
        self.change(dict(action='task_status', task_id=self.task_id, status='archived'))
        self.change(submit, self.student, 403)
        self.change(dict(action='task_status', task_id=self.task_id, status='active'))
        self.change(submit, self.student)
        self.change(dict(action='remove', user_id=self.student.pk))
        self.assertEqual(self.p['workflow']['todos'], [])
        self.assertFalse(deliverable(NotificationEvent.objects.filter(payload__notice='submit_delivery').latest('pk')))

    def test_feed_read_cursor_is_scoped_and_does_not_consume_new_arrivals(self):
        first = self.inbox(self.student)
        self.assertEqual(first['unread'], 1)
        self.assertEqual(first['items'][0]['actor']['name'], 'Owner')
        self.assertNotIn('Private instructions', str(first))
        self.assertEqual(self.inbox(self.other)['items'], [])
        self.change(dict(action='progress', task_id=self.task_id, body='Private note', response_to=self.student.pk))
        event = NotificationEvent.objects.get(payload__notice='request')
        self.assertNotIn('Private note', str(event.payload))
        self.assertEqual(self.inbox(self.other, {'id': event.id})['unread'], 0)
        self.assertEqual(self.inbox(self.student, {'through': first['latest']})['unread'], 1)
        only = self.inbox(self.student, query='?unread=1')
        self.assertEqual([x['id'] for x in only['items']], [event.id])
        self.assertEqual(only['items'][0]['progress_id'], self.p['tasks'][0]['progress'][0]['id'])
        self.assertEqual(self.inbox(self.student, {'id': event.id})['unread'], 0)
        self.assertEqual(self.inbox(self.student, {'id': event.id})['unread'], 0)
        self.assertFalse(deliverable(event))
        self.inbox(self.student, {}, expected=400)
        self.inbox(self.student, {'id': True}, expected=400)
        self.inbox(self.student, query='?before=-4', expected=400)

    def test_discussion_receipts_exclude_assignments_other_users_and_newer_replies(self):
        assignment = self.inbox(self.student)['latest']
        self.change(dict(action='progress', task_id=self.task_id, body='Question', response_to=self.student.pk))
        question = self.p['tasks'][0]['progress'][0]
        query = '?discussion=' + self.task_id
        items = self.inbox(self.student, query=query)['entries']
        self.assertEqual(items, [dict(progress_id=question['id'], id=self.inbox(self.student)['latest'])])
        self.assertEqual(self.inbox(self.other, query=query)['entries'], [])
        self.change(dict(action='progress', task_id=self.task_id, body='Follow up', response_to=self.student.pk))
        ack = {'discussion_ids': [assignment, items[0]['id']]}
        self.inbox(self.other, ack)
        self.assertEqual(len(self.inbox(self.student, query=query)['entries']), 2)
        self.assertEqual(self.inbox(self.student, ack)['unread'], 2)
        self.assertEqual(self.inbox(self.student, ack)['unread'], 2)
        self.assertEqual(len(self.inbox(self.student, query=query)['entries']), 1)
        self.assertFalse(deliverable(NotificationEvent.objects.get(pk=items[0]['id'])))
        for invalid in [[], True, [0], [True], [1] * 21, ['3']]:
            self.inbox(self.student, {'discussion_ids': invalid}, expected=400)

    def test_filter_and_mark_only_one_project_at_a_stable_cursor(self):
        other = self.create()
        self.member(other, self.student)
        self.assertEqual(self.update(other, self.data).status_code, 200)
        response = self.inbox(self.student, query='?unread=1&project=' + str(other['id']))
        self.assertEqual((response['unread'], response['project_unread']), (2, 1))
        self.assertEqual([row['project_id'] for row in response['items']], [other['id']])
        self.change(dict(action='progress', task_id=self.task_id, body='After the cursor', response_to=self.student.pk))
        marked = self.inbox(self.student, dict(project=self.p['id'], through=response['latest']))
        self.assertEqual(marked['unread'], 2)
        self.assertEqual(self.inbox(self.student, query='?project=' + str(other['id']))['project_unread'], 1)
        self.assertEqual(self.inbox(self.student, query='?project=1234567')['items'], [])
        self.inbox(self.student, query='?project=invalid', expected=400)
        for invalid in (False, 0, -5, None, 'not-an-id'):
            self.inbox(self.student, dict(through=response['latest'], project=invalid), expected=400)
        self.assertEqual(self.inbox(self.student)['unread'], 2)

    def test_milestone_links_follow_changes_and_retired_records_do_not_send(self):
        self.change(dict(action='milestone', date=today().isoformat(), title='Presentation', body='Private details'))
        entry = self.inbox(self.student)['items'][0]
        key = self.p['workflow']['milestones'][0]['id']
        self.assertEqual(entry['milestone_id'], key)
        event = NotificationEvent.objects.get(pk=entry['id'])
        self.assertIn('milestone=' + key, destination(event.payload, event.pk))
        self.assertNotIn('Private details', str(entry))
        self.assertTrue(deliverable(event))
        self.change(dict(action='milestone', id=key, delete=True))
        self.assertFalse(deliverable(event))
        self.change(dict(action='milestone', delete=True), expected=400)

    def test_pagination_only_shows_recent_research_events(self):
        original = NotificationEvent.objects.get(user=self.student, payload__notice='task')
        NotificationEvent.objects.filter(id=original.id).update(created_at=timezone.now()-timedelta(days=32))
        NotificationEvent.objects.bulk_create([
            NotificationEvent(user=self.student, space=self.space, event_type=4, payload=original.payload)
            for _ in range(32)])
        unrelated = NotificationEvent.objects.create(user=self.student, space=self.space, event_type=4, payload={'kind':'peer_online'})
        page = self.inbox(self.student)
        self.assertEqual((len(page['items']), page['unread'], page['more']), (30, 32, True))
        last = self.inbox(self.student, query='?before=' + str(page['items'][-1]['id']))
        self.assertEqual((len(last['items']), last['more']), (2, False))
        self.inbox(self.student, {'through': page['latest']})
        unrelated.refresh_from_db()
        self.assertFalse(unrelated.is_read)

    def test_privacy_and_delivery_after_mute_and_removal(self):
        event = NotificationEvent.objects.get(user=self.student, payload__notice='task')
        self.assertTrue(deliverable(event))
        ChatUserPreference.objects.create(chat_id=self.p['chat_id'], user=self.student, notifications_muted=True)
        self.assertFalse(deliverable(event))
        self.change(dict(action='progress', task_id=self.task_id, body='Message'))
        self.assertEqual(self.inbox(self.student)['unread'], 1)
        ChatMember.objects.filter(chat_id=self.p['chat_id'], user=self.student).update(status=ChatMemberStatusChoice.LEFT)
        self.assertEqual(self.inbox(self.student)['items'], [])
        self.space.research_enabled = False
        self.space.save()
        self.inbox(self.owner, expected=403)

    def test_reports_replies_and_exact_push_destinations(self):
        self.change(dict(action='progress', task_id=self.task_id, report_kind='daily', body='Private report'), self.student)
        report = self.p['tasks'][0]['progress'][0]
        event = NotificationEvent.objects.get(user=self.owner, payload__notice='report')
        self.assertEqual(event.payload['notice'], 'report')
        self.assertFalse(NotificationEvent.objects.filter(user=self.other, payload__notification_category='research').exists())
        delivery = NotificationDelivery(event=event)
        url = delivery._email_event_action_url()
        self.assertIn('&progress=' + report['id'], url)
        self.assertIn('&notice=' + str(event.pk), url)
        visible = ' '.join(event.render_delivery_message())
        self.assertIn('Compare runs', visible)
        self.assertNotIn('Private report', visible)
        self.assertNotIn('Compare runs', str(event.render_delivery_message(True)))
        encoded = notification_payload('title', 'body', {'research_query':url.split('?')[1]})
        self.assertEqual(json.loads(encoded)['research_query'], url.split('?')[1])
        self.change(dict(action='progress', task_id=self.task_id, body='Reply', reply_to=report['id']))
        self.assertEqual(self.inbox(self.student)['items'][0]['notice'], 'reply')

    def test_checklist_permissions_archive_and_merge(self):
        first, second = self.task['steps']
        step = dict(action='task_step', step_id=first['id'], task_id=self.task_id, done=True)
        self.change(step, self.other, 403)
        self.change(dict(step, done='yes'), self.student, 400)
        self.change(step, self.student)
        before = self.p['revision']
        self.change(step, self.student)
        self.assertEqual(self.p['revision'], before)
        edit = dict(self.data, action='task_edit', task_id=self.task_id)
        self.change(dict(edit, steps=[first]), expected=400)
        self.change(dict(edit, steps=[dict(id=s['id'], title=s['title']) for s in (second, first)]))
        self.assertEqual(self.p['tasks'][0]['steps'][1]['changed_by'], self.student.pk)
        self.change(dict(step, step_id=second['id']), self.student)
        self.assertEqual(self.inbox(self.owner)['items'][0]['notice'], 'steps_done')
        self.change(dict(action='task_status', task_id=self.task_id, status='archived'))
        self.change(dict(step,done=False), self.student, 403)

    def test_queued_assignment_follows_current_membership_and_task_state(self):
        assigned = NotificationEvent.objects.get(user=self.student, payload__notice='task')
        self.assertTrue(deliverable(assigned))
        edit = dict(self.data, action='task_edit', task_id=self.task_id)
        self.change({**edit, 'assignees': [self.other.pk]})
        removed = NotificationEvent.objects.get(user=self.student, payload__notice='unassigned')
        self.assertFalse(deliverable(assigned))
        self.assertTrue(deliverable(removed))
        self.change(edit)
        self.assertFalse(deliverable(removed))
        self.change(dict(action='task_status', task_id=self.task_id, status='archived'))
        archived = NotificationEvent.objects.get(user=self.student, payload__notice='archive')
        self.assertTrue(deliverable(archived))
        self.assertFalse(deliverable(assigned))
        self.change(dict(action='task_status', task_id=self.task_id, status='active'))
        self.assertFalse(deliverable(archived))

    def test_only_outstanding_reporters_once_per_day(self):
        edit = dict(self.data, action='task_edit', task_id=self.task_id, assignees=[self.student.pk, self.other.pk])
        self.change(edit)
        self.change(dict(action='progress', task_id=self.task_id, report_kind='daily', body='Report'), self.student)
        self.change(dict(action='progress_delete', task_id=self.task_id, progress_id=self.p['tasks'][0]['progress'][0]['id']), self.student)
        reminder = dict(action='report_reminder', task_id=self.task_id)
        self.change(reminder, self.student, 403)
        self.change(reminder)
        self.change(reminder, expected=409)
        event = NotificationEvent.objects.get(payload__notice='report_reminder')
        self.assertEqual(event.user_id, self.other.pk)
        self.assertIn('report=daily&period=' + today().isoformat(),
                      NotificationDelivery(event=event)._email_event_action_url())
        self.assertTrue(deliverable(event))
        self.change(dict(action='progress', task_id=self.task_id, report_kind='daily', body='Done'), self.other)
        self.assertFalse(deliverable(event))

    def test_due_date_opt_in_is_idempotent_and_does_not_invalidate_edits(self):
        self.assertEqual(schedule(self.p['id'], today(), True), [self.task_id])
        self.assertEqual(schedule(self.p['id'], today()+timedelta(days=1)), [])
        self.assertEqual(len(schedule(self.p['id'], today())), 1)
        self.assertEqual(schedule(self.p['id'], today()), [])
        self.assertEqual(ResearchProject.objects.get(pk=self.p['id']).revision, self.p['revision'])
        event = NotificationEvent.objects.get(payload__notice='deadline')
        self.assertIsNone(event.actor_id)
        self.assertTrue(deliverable(event))
        self.change(dict(self.data, action='task_edit', task_id=self.task_id, deadline_alert=False))
        self.assertFalse(deliverable(event))

    def test_directory_uses_the_same_pending_work_without_discussion_bodies(self):
        self.change(dict(action='progress', task_id=self.task_id, body='Unshared question', response_to=self.other.pk))
        def desk(user):
            header = {'HTTP_AUTHORIZATION': 'Bearer ' + auth.get_login_token(user)['auth']}
            return self.client.get('/research/?desk=1', **header).json()['body'][0]
        self.assertTrue(desk(self.owner)['owner'])
        self.assertFalse(desk(self.student)['owner'])
        self.assertEqual(desk(self.student)['pending'][0]['kind'], 'daily')
        self.assertEqual(desk(self.other)['active_tasks'], 0)
        self.assertEqual(desk(self.other)['pending'][0]['kind'], 'response')
        self.assertNotIn('Unshared question', str(desk(self.other)))
        self.assertNotIn('pending', self.call(self.student).json()['body'][0])
        self.change(dict(action='progress', task_id=self.task_id, body='My reply',
                         reply_to=self.p['tasks'][0]['progress'][0]['id']), self.other)
        self.assertEqual(desk(self.other)['todo_count'], 0)
        self.assertFalse(deliverable(NotificationEvent.objects.get(payload__notice='request')))

    def test_regular_feed_loses_project_access_when_member_leaves(self):
        event = NotificationEvent.objects.get(user=self.student, payload__notice='task')
        def visible():
            return NotificationEvent.visible_for(self.student).filter(pk=event.pk).exists()
        self.assertTrue(visible())
        ChatMember.objects.filter(chat_id=self.p['chat_id'], user=self.student).update(status=ChatMemberStatusChoice.LEFT)
        self.assertFalse(visible())
        self.assertFalse(deliverable(event))

    def test_withdrawn_and_archived_discussion_does_not_trigger_delayed_delivery(self):
        self.change(dict(action='progress', task_id=self.task_id, body='Question'), self.student)
        event = NotificationEvent.objects.get(user=self.owner, payload__notice='progress')
        self.assertTrue(deliverable(event))
        self.change(dict(action='task_status', task_id=self.task_id, status='archived'))
        self.assertFalse(deliverable(event))

    def test_refresh_is_lightweight_but_rechecks_period_revision_and_membership(self):
        path = '/research/%s/?revision=%s&day=' % (self.p['id'], self.p['revision'])
        def refresh(day):
            return self.client.get(path + day.isoformat(), HTTP_AUTHORIZATION='Bearer ' + auth.get_login_token(self.student)['auth'])
        self.assertEqual(refresh(today()).json()['body'], {'unchanged': True})
        self.assertIn('tasks', refresh(today()-timedelta(days=1)).json()['body'])
        self.change(dict(action='progress', task_id=self.task_id, body='Update'))
        self.assertEqual(refresh(today()).json()['body']['revision'], self.p['revision'])
        ChatMember.objects.filter(chat_id=self.p['chat_id'], user=self.student).update(status=ChatMemberStatusChoice.LEFT)
        self.assertEqual(refresh(today()).status_code, 404)

    @patch("User.models.notificator")
    @patch("User.models.send_reviewable_mail", return_value={"request_id": "test-lab"})
    def test_offline_channels_receive_the_same_link_without_content(self, email, instant):
        from User.models import (NotificationPreference, UserNotificationChoice as Channel,
                                 NotificationDeliveryStatusChoice as Status, InstantNotificationEndpoint)
        user = self.student
        user.email = 'sample@example.test'
        user.email_verified_at = timezone.now()
        user.last_heartbeat = timezone.now() - timedelta(hours=2)
        user.save(update_fields=['email', 'email_verified_at', 'last_heartbeat'])
        InstantNotificationEndpoint.objects.create(user=user, provider='bark', target='https://example.test/mock',
                                                   verified_at=timezone.now())
        pref = NotificationPreference.set_preference(user, Channel.EMAIL, enabled=True)
        bark = NotificationPreference.set_preference(user, Channel.BARK, enabled=True, open_chat_on_tap=True)
        self.change(dict(action='progress', task_id=self.task_id, body='Confidential', response_to=user.pk))
        event = NotificationEvent.objects.get(payload__notice='request')
        delivery, _ = NotificationDelivery.get_or_create_for_route(event, Channel.EMAIL)
        delivery._attempt_send(pref)
        self.assertEqual(delivery.status, Status.SENT, delivery.detail)
        pushes = NotificationDelivery.enqueue_instant_for_event(event, [bark])
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0].status, Status.SENT, pushes[0].detail)
        url = email.call_args.kwargs['action_url']
        self.assertEqual(instant.bark.call_args.kwargs['url'], url)
        self.assertIn('progress=' + event.payload['progress_id'], url)
        self.assertNotIn('Confidential', str(email.call_args))
        self.assertNotIn('Confidential', str(instant.bark.call_args))

    @patch("User.models.send_reviewable_mail", return_value={"request_id": "test-lab"})
    def test_cancelled_research_mail_does_not_block_newer_events(self, email):
        from User.models import NotificationPreference, UserNotificationChoice as Channel, NotificationDeliveryStatusChoice as Status
        user = self.student
        user.email = 'sample@example.test'
        user.email_verified_at = timezone.now()
        user.last_heartbeat = timezone.now() - timedelta(hours=2)
        user.save(update_fields=['email', 'email_verified_at', 'last_heartbeat'])
        pref = NotificationPreference.set_preference(user, Channel.EMAIL, enabled=True)
        first = NotificationEvent.objects.get(payload__notice='task')
        queued, _ = NotificationDelivery.get_or_create_for_route(first, Channel.EMAIL)
        self.inbox(user, {'id': first.id})
        queued.refresh_from_db()
        self.assertEqual(queued.status, Status.SKIPPED)
        # Also exercise a delivery already claimed when its discussion became unavailable.
        self.change(dict(action='progress', task_id=self.task_id, body='A', response_to=user.pk))
        question = NotificationEvent.objects.get(payload__notice='request')
        cancelled, _ = NotificationDelivery.get_or_create_for_route(question, Channel.EMAIL)
        self.change(dict(action='progress', task_id=self.task_id, body='Answered', reply_to=question.payload['progress_id']), user)
        cancelled._attempt_send(pref)
        self.assertEqual(cancelled.status, Status.SKIPPED)
        self.assertFalse(NotificationDelivery._email_cooldown_active(user, pref))
        self.change(dict(action='progress', task_id=self.task_id, body='New question', response_to=user.pk))
        latest = NotificationEvent.objects.filter(payload__notice='request').latest('pk')
        NotificationDelivery.get_or_create_for_route(latest, Channel.EMAIL)
        NotificationDelivery.process_pending(user)
        email.assert_called_once()
        self.assertIn(latest.payload['progress_id'], email.call_args.kwargs['action_url'])
        self.assertTrue(NotificationDelivery._email_cooldown_active(user, pref))

    def test_non_recurring_meeting_reminders_stop_when_meeting_ends_or_is_restricted(self):
        from uuid import uuid4
        from Chat.models import ResearchMeeting
        from Chat.research_notifications import notify_research
        project = ResearchProject.objects.get(pk=self.p['id'])
        invitation = uuid4()
        meeting = ResearchMeeting.objects.create(
            project=project, creator=self.owner, status='invited', invitation_id=invitation,
            payload={'members': [self.owner.pk, self.student.pk], 'end': (timezone.now() + timedelta(hours=1)).isoformat()},
        )
        ids = notify_research(project, self.owner, 'meeting', {'meeting_id': str(invitation)}, targets=meeting.payload['members'])
        self.assertEqual(len(ids), 1)
        event = NotificationEvent.objects.get(pk=ids[0])
        self.assertTrue(deliverable(event))
        meeting.payload['end'] = timezone.now().isoformat()
        meeting.save()
        self.assertFalse(deliverable(event))
        meeting.payload['recurrence'] = {'frequency': 'weekly'}
        meeting.save()
        self.assertTrue(deliverable(event))
        meeting.payload['members'] = [self.owner.pk]
        meeting.save()
        self.assertFalse(deliverable(event))

    @patch("User.models.send_reviewable_mail")
    def test_mark_read_cancels_queued_email(self, email):
        from User.models import NotificationPreference, UserNotificationChoice as Channel, NotificationDeliveryStatusChoice
        event = NotificationEvent.objects.get(payload__notice='task')
        pref = NotificationPreference.set_preference(event.user, Channel.EMAIL, enabled=True)
        delivery, _ = NotificationDelivery.get_or_create_for_route(event, Channel.EMAIL)
        self.inbox(self.student, {'id': event.pk})
        delivery._attempt_send(pref)
        self.assertEqual(delivery.status, NotificationDeliveryStatusChoice.SKIPPED)
        self.assertEqual(delivery.detail, 'research_read_or_unavailable')
        email.assert_not_called()
