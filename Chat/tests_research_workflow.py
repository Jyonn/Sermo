from datetime import date
from unittest.mock import patch
from django.test import TestCase
from Chat.tests_research import ResearchTests
from Chat.models import ResearchProject, ResearchEvidence
from Message.models import MediaAsset, MediaResource


class WorkflowTests(TestCase):
    setUp = ResearchTests.setUp
    create = ResearchTests.create
    call = ResearchTests.call
    member = ResearchTests.member
    update = ResearchTests.update

    def project(self):
        p = self.create()
        self.member(p, self.student)
        self.member(p, self.other)
        return self.update(p, dict(action='task', title='Research task', body='Evidence', start='2026-10-01', assignees=[self.student.pk], reporting={'daily':dict(amount=2, reward_type='silver')})).json()['body']

    def report(self, p, kind='daily', **fields):
        return self.update(p, dict(action='progress', task_id=p['tasks'][0]['id'], body='Report', report_kind=kind, **fields), self.student)

    @patch('Chat.research_workflow.today', return_value=date(2026, 11, 5))
    def test_edit_and_delete_report_preserve_rewards_and_other_peoples_replies(self, _):
        from Message.shared_references import payload as reference_payload

        p = self.project()
        task_id = p['tasks'][0]['id']
        p = self.report(p, ai_slots=3).json()['body']
        report = p['tasks'][0]['progress'][0]
        edit = dict(action='progress_edit', task_id=task_id, progress_id=report['id'], body='Updated report')
        remove = dict(action='progress_delete', task_id=task_id, progress_id=report['id'])
        self.assertTrue(report['can_edit'])
        self.assertEqual(self.update(p, edit, self.owner).status_code, 403)
        self.assertEqual(self.update(p, remove, self.other).status_code, 403)
        edited = self.update(p, edit, self.student).json()['body']
        item = edited['tasks'][0]['progress'][0]
        self.assertEqual(item['body'], 'Updated report')
        self.assertEqual(item['created_at'], report['created_at'])
        self.assertEqual(item['ai_slots'], 3)
        self.assertIn('edited_at', item)
        self.assertEqual(self.update(p, remove, self.student).status_code, 409)
        p = self.update(edited, dict(action='progress', task_id=task_id, body='Mentor reply', reply_to=report['id'])).json()['body']
        removed = self.update(p, remove, self.student).json()['body']
        self.assertEqual([entry['body'] for entry in removed['tasks'][0]['progress']], ['Mentor reply'])
        self.assertEqual(removed['tasks'][0]['removed_report_submissions'], [dict(
            user_id=self.student.pk, report_kind='daily', period_start='2026-11-05',
        )])
        self.assertEqual(len(removed['workflow']['ledger']), 1)
        self.assertEqual(self.report(removed).status_code, 400)
        self.assertTrue(reference_payload(17, dict(project_id=p['id'], task_id=task_id, progress_id=report['id']), self.owner)['unavailable'])
        self.assertEqual(self.update(removed, dict(action='progress', task_id=task_id, body='Late reply', reply_to=report['id'])).status_code, 400)

    def test_deleting_the_answer_reopens_the_request(self):
        p = self.project()
        task_id = p['tasks'][0]['id']
        p = self.update(p, dict(action='progress', task_id=task_id, body='Question', response_to=self.owner.pk), self.student).json()['body']
        question = p['tasks'][0]['progress'][0]
        p = self.update(p, dict(action='progress', task_id=task_id, body='Answer', reply_to=question['id'])).json()['body']
        answer = p['tasks'][0]['progress'][0]
        p = self.update(p, dict(action='progress_delete', task_id=task_id, progress_id=answer['id'])).json()['body']
        self.assertEqual([todo['progress_id'] for todo in p['workflow']['todos']], [question['id']])
        self.assertNotIn('resolved_at', p['tasks'][0]['progress'][0])

    @patch('Chat.research_workflow.today', return_value=date(2026, 11, 5))
    def test_required_reports_rewards_duplicate_and_waiver(self, _):
        p = self.project()
        snapshot = self.call(self.student, id=p['id']).json()['body']
        self.assertEqual({r['kind'] for r in snapshot['workflow']['todos']}, {'daily'})
        p = self.report(p, ai_slots=3, thinking_slots=5).json()['body']
        self.assertEqual(p['tasks'][0]['progress'][0]['thinking_slots'], 5)
        self.assertEqual(len(p['workflow']['todos']), 0)
        self.assertEqual(p['workflow']['ledger'][0]['amount'], 2)
        self.assertEqual(self.report(p).status_code, 400)
        self.assertEqual(len(ResearchProject.objects.get(pk=p['id']).workflow['ledger']), 1)
        self.assertEqual(self.report(p, kind='weekly').status_code,400)
        task=p['tasks'][0]
        p=self.update(p,dict(action='task_edit',task_id=task['id'],title=task['title'],body=task['body'],start=task['start'],assignees=task['assignees'],reporting={'weekly':dict(amount=2,reward_type='silver')})).json()['body']
        p = self.report(p, kind='weekly', waive_reward=True).json()['body']
        self.assertEqual(len(p['workflow']['ledger']), 1)
        self.assertTrue(p['tasks'][0]['progress'][0]['waive_reward'])

    @patch('Chat.research_workflow.today', return_value=date(2026, 11, 5))
    def test_report_permissions_time_and_period_rollover(self, day):
        p = self.project()
        for fields in [dict(ai_slots=1.5), dict(ai_slots=-1), dict(ai_slots=30, thinking_slots=30), dict(waive_reward='false')]:
            self.assertEqual(self.report(p, **fields).status_code, 400)
        body=dict(action='progress',task_id=p['tasks'][0]['id'],body='Report',report_kind='daily')
        self.assertEqual(self.update(p,body,self.other).status_code,400)
        self.assertEqual(self.update(p,body).status_code,400)
        p = self.report(p).json()['body']
        day.return_value = date(2026,11,6)
        self.assertIn('daily', {r['kind'] for r in self.call(self.student,id=p['id']).json()['body']['workflow']['todos']})
        p = self.report(p).json()['body']
        self.assertEqual(len(p['workflow']['ledger']), 2)

    def test_flag_targets_resolution_and_owner_only_configuration(self):
        p=self.project(); task_id=p['tasks'][0]['id']
        p=self.update(p,dict(action='progress',task_id=task_id,body='Question',response_to=self.owner.pk),self.student).json()['body']
        question=p['tasks'][0]['progress'][0]['id']
        self.assertEqual(self.update(p,dict(action='resolve_request',id=question),self.student).status_code,400)
        self.assertEqual(self.update(p,dict(action='resolve_request',id=question)).status_code,400)
        self.assertFalse(ResearchProject.objects.get(pk=p['id']).tasks[0]['progress'][0].get('resolved_at'))
        self.assertEqual(self.call(self.owner,id=p['id']).json()['body']['workflow']['todos'][0]['id'],question)
        self.assertEqual(self.update(p,dict(action='resolve_request',id=question),self.other).status_code,400)
        p=self.update(p,dict(action='progress',task_id=task_id,body='Unrelated update')).json()['body']
        self.assertTrue(any(item['id']==question for item in p['workflow']['todos']))
        p=self.update(p,dict(action='progress',task_id=task_id,body='More detail',reply_to=question),self.student).json()['body']
        self.assertFalse(next(item for item in p['tasks'][0]['progress'] if item['id']==question).get('resolved_at'))
        p=self.update(p,dict(action='progress',task_id=task_id,body='Answer',reply_to=question)).json()['body']
        answer=p['tasks'][0]['progress'][0]
        resolved=next(item for item in p['tasks'][0]['progress'] if item['id']==question)
        self.assertEqual(resolved['resolved_reply_id'],answer['id'])
        self.assertEqual(resolved['resolved_by'],self.owner.pk)
        self.assertEqual(self.call(self.owner,id=p['id']).json()['body']['workflow']['todos'],[])
        self.assertEqual(self.update(p,dict(action='award',user_id=self.student.pk,reward_type='gold',amount=2,reason='Review'),self.student).status_code,403)
        p=self.update(p,dict(action='award',user_id=self.student.pk,reward_type='gold',amount=2,reason='Helpful comment')).json()['body']
        self.assertEqual(p['workflow']['ledger'][0]['reward_type'],'gold')
        self.assertEqual(self.call(self.other,id=p['id']).json()['body']['workflow']['ledger'],[])

    def test_legacy_manual_resolution_does_not_count_as_an_answer(self):
        p=self.project();task_id=p['tasks'][0]['id']
        p=self.update(p,dict(action='progress',task_id=task_id,body='Needs actual reply',response_to=self.owner.pk),self.student).json()['body']
        project=ResearchProject.objects.get(pk=p['id'])
        project.tasks[0]['progress'][0]['resolved_at']='2026-11-05T10:00:00Z'
        project.save(update_fields=['tasks'])
        snapshot=self.call(self.owner,id=p['id']).json()['body']
        self.assertFalse(snapshot['tasks'][0]['progress'][0].get('resolved_at'))
        self.assertTrue(any(todo['kind']=='response' for todo in snapshot['workflow']['todos']))

    def test_task_edit_and_milestone_bounds(self):
        p=self.project();task=p['tasks'][0]
        body=dict(action='task_edit',task_id=task['id'],title='Revised',body='Revised instructions',start='2026-11-01',end='2026-12-01',assignees=[self.other.pk],reporting={})
        self.assertEqual(self.update(p,body,self.student).status_code,403)
        p=self.update(p,body).json()['body']
        self.assertEqual(p['tasks'][0]['title'],'Revised')
        self.assertEqual(p['tasks'][0]['assignees'],[self.other.pk])
        self.assertEqual(self.update(p,dict(action='milestone',date='2020-01-01',title='No')).status_code,400)
        p=self.update(p,dict(action='milestone',date='2026-12-01',title='Paper deadline')).json()['body']
        self.assertEqual(len(p['workflow']['milestones']),1)
        self.assertEqual(self.update(p,dict(action='milestone',date='2026-12-01',title='No'),self.student).status_code,403)
        p=self.update(p,dict(action='settings',title='New title')).json()['body']
        self.assertEqual(p['title'],'New title')

    def test_period_boundaries_and_invalid_reward_rules(self):
        from Chat.research_workflow import period_start
        self.assertEqual(period_start('weekly',date(2026,11,1)),date(2026,10,26))
        self.assertEqual(period_start('monthly',date(2026,11,30)),date(2026,11,1))
        p=self.project();task=p['tasks'][0]
        body=dict(action='task_edit',task_id=task['id'],title=task['title'],body=task['body'],start=task['start'],assignees=task['assignees'])
        for reporting in ({'daily':{'amount':0},'weekly':{'amount':0}},{'yearly':{}},{'daily':{'amount':-1}},{'daily':{'amount':1.5}},{'daily':{'amount':1,'reward_type':'missing'}}):
            self.assertEqual(self.update(p,dict(body,reporting=reporting)).status_code,400)

    def test_comment_bonus_edit_audit_and_student_source_visibility(self):
        p=self.project();task_id=p['tasks'][0]['id']
        p=self.update(p,dict(action='progress',task_id=task_id,body='Useful observation'),self.student).json()['body']
        source=p['tasks'][0]['progress'][0]['id']
        p=self.update(p,dict(action='award',user_id=self.student.pk,source_id=source,reward_type='silver',amount=2,reason='Good evidence')).json()['body']
        award=p['workflow']['ledger'][0]
        edit=dict(action='award_edit',id=award['id'],reward_type='gold',amount=3,reason='Revised award')
        self.assertEqual(self.update(p,edit,self.student).status_code,403)
        self.assertEqual(self.update(p,dict(edit,amount=-1)).status_code,400)
        p=self.update(p,edit).json()['body']
        self.assertEqual(len(p['workflow']['ledger']),1)
        self.assertEqual(p['workflow']['ledger'][0]['amount'],3)
        self.assertEqual(len(ResearchProject.objects.get(pk=p['id']).workflow['ledger'][0]['history']),1)
        student=self.call(self.student,id=p['id']).json()['body']['workflow']
        self.assertEqual(student['ledger'][0]['source_id'],source)
        self.assertEqual(student['ledger'][0]['task_id'],task_id)
        self.assertFalse(student['ledger'][0]['editable'])
        other=self.call(self.other,id=p['id']).json()['body']['workflow']
        self.assertEqual(other['ledger'],[])
        self.assertEqual(other['comment_awards'][0]['amount'],3)
        self.assertNotIn('history',other['comment_awards'][0])

    @patch('Chat.research_workflow.today', return_value=date(2026,11,5))
    def test_report_rewards_cannot_be_manually_edited(self,_):
        p=self.project();p=self.report(p).json()['body']
        award=p['workflow']['ledger'][0]
        self.assertEqual(self.update(p,dict(action='award_edit',id=award['id'],reward_type='silver',amount=9,reason='No')).status_code,400)

    @patch('Chat.research_workflow.today', return_value=date(2026, 11, 5))
    def test_previous_day_draft_does_not_consume_current_period(self, _):
        p = self.project()
        self.assertEqual(self.report(p, period_start='2026-11-04').status_code, 400)
        self.assertEqual(self.report(p, period_start='2026-11-05').status_code, 200)

    def evidence(self, owner, key):
        asset=MediaAsset.objects.create(source_key='research-test/'+key,kind=MediaAsset.KIND_FILE,source_uri='https://example.com/'+key,file_size=500,status=MediaAsset.STATUS_READY)
        return MediaResource.acquire(owner,asset,MediaAsset.KIND_FILE,key)

    def test_reimbursement_required_documents_private_access_and_retention(self):
        p=self.project()
        payment=self.evidence(self.student,'payment.pdf');invoice=self.evidence(self.student,'invoice.pdf')
        item=dict(title='Registration',amount='100.25',currency='CNY',payment_id=payment.pk,invoice_id=invoice.pk)
        body=dict(action='reimbursement',title='Conference',start='2026-11-01',end='2026-11-05',items=[item])
        self.assertEqual(self.update(p,dict(body,items=[dict(item,invoice_id=None)]),self.student).status_code,400)
        self.assertEqual(self.update(p,body,self.other).status_code,400)
        p=self.update(p,body,self.student).json()['body']
        row=p['workflow']['reimbursements'][0]
        self.assertEqual(self.call(self.other,id=p['id']).json()['body']['workflow']['reimbursements'],[])
        self.assertEqual(ResearchEvidence.objects.filter(project_id=p['id']).count(),2)
        self.assertEqual(payment.recalculate_reference_count(),1)
        open_body=dict(action='reimbursement_open',id=row['id'],resource_id=payment.pk)
        self.assertEqual(self.update(p,open_body,self.other).status_code,400)
        with patch('Chat.research_resources.sign_private_download_url',return_value='https://signed.example/document'):
            self.assertEqual(self.update(p,open_body,self.student).json()['body']['url'],'https://signed.example/document')
        self.assertEqual(self.update(p,dict(action='reimbursement_review',id=row['id'],status='reviewed'),self.student).status_code,403)
        p=self.update(p,dict(action='reimbursement_review',id=row['id'],status='needs_info',notes='Please explain the amount')).json()['body']
        self.assertTrue(any(item['kind']=='reimbursement' for item in self.call(self.student,id=p['id']).json()['body']['workflow']['todos']))
        self.assertEqual(self.update(p,dict(action='reimbursement_resubmit',id=row['id'],notes='No access'),self.other).status_code,400)
        p=self.update(p,dict(action='reimbursement_resubmit',id=row['id'],notes='Includes registration fee'),self.student).json()['body']
        self.assertEqual(p['workflow']['reimbursements'][0]['status'],'submitted')
        p=self.update(p,dict(action='reimbursement_review',id=row['id'],status='reviewed',notes='Checked')).json()['body']
        self.assertEqual(p['workflow']['reimbursements'][0]['status'],'reviewed')
        p=self.update(p,dict(action='settings',status='archived')).json()['body']
        with patch('Chat.research_resources.sign_private_download_url',return_value='https://signed.example/document'):
            self.assertEqual(self.update(p,open_body,self.student).status_code,200)

    def test_claim_rounds_keep_feedback_and_only_latest_notice_is_deliverable(self):
        from Chat.research_notifications import deliverable
        from User.models import NotificationEvent

        p = self.project()
        payment, invoice, extra = [self.evidence(self.student, key) for key in ('payment.pdf', 'inv.pdf', 'extra.pdf')]
        foreign = self.evidence(self.other, 'private.pdf')
        item = dict(title='Fee', amount='9.23', currency='CNY', payment_id=payment.pk, invoice_id=invoice.pk)
        p = self.update(p, dict(action='reimbursement', title='Trip', start='2026-10-04', end='2026-10-05',
                                notes='Trip notes', items=[item]), self.student).json()['body']
        initial = NotificationEvent.objects.order_by('-pk').first()
        self.assertTrue(deliverable(initial))
        claim_id = p['workflow']['reimbursements'][0]['id']
        review = dict(action='reimbursement_review', id=claim_id, status='needs_info')
        self.assertEqual(self.update(p, review).status_code, 400)
        p = self.update(p, dict(review, notes='Ticket missing')).json()['body']
        first_review = NotificationEvent.objects.order_by('-pk').first()
        self.assertTrue(deliverable(first_review))
        initial.refresh_from_db()
        self.assertTrue(initial.is_read)
        resubmit = dict(action='reimbursement_resubmit', id=claim_id, notes='')
        for invalid in ([], [foreign.pk], [True], [invoice.pk], [extra.pk, extra.pk], [extra.pk] * 7):
            self.assertEqual(self.update(p, dict(resubmit, evidence=invalid), self.student).status_code, 400)
        first_review.refresh_from_db()
        self.assertFalse(first_review.is_read)
        p = self.update(p, dict(resubmit, evidence=[extra.pk]), self.student).json()['body']
        first_review.refresh_from_db()
        self.assertTrue(first_review.is_read)
        self.assertFalse(deliverable(initial))
        self.assertTrue(deliverable(NotificationEvent.objects.order_by('-pk').first()))
        self.assertEqual(extra.recalculate_reference_count(), 1)
        request = dict(action='reimbursement_open', id=claim_id, resource_id=extra.pk)
        self.assertEqual(self.update(p, request, self.other).status_code, 400)
        with patch('Chat.research_resources.sign_private_download_url', return_value='https://signed.example/extra'):
            self.assertEqual(self.update(p, request).status_code, 200)
        p = self.update(p, dict(review, status='reviewed', notes='Correct')).json()['body']
        self.assertFalse(deliverable(first_review))
        row = p['workflow']['reimbursements'][0]
        self.assertEqual(row['notes'], 'Trip notes')
        self.assertEqual([entry['notes'] for entry in row['history']], ['Ticket missing', '', 'Correct'])
        self.assertEqual(row['history'][1]['evidence'], [extra.pk])
        self.assertEqual(self.call(self.other, id=p['id']).json()['body']['workflow']['reimbursements'], [])

    def test_multi_item_fx_calculation_precision_and_period_validation(self):
        p=self.project()
        payment=self.evidence(self.student,'payment.pdf');invoice=self.evidence(self.student,'invoice.pdf')
        item=dict(title='Train',amount='12.34',currency='CNY',payment_id=payment.pk,invoice_id=invoice.pk)
        foreign=dict(item,title='Registration',amount='100.00',currency='USD',exchange_rate='712.34')
        body=dict(action='reimbursement',title='Research trip',start='2026-11-01',end='2026-11-05',notes='Overall notes',items=[item,foreign],amount='999999.99')
        for bad in [dict(foreign,exchange_rate=''),dict(foreign,exchange_rate='712.345'),dict(item,amount='1.234'),dict(foreign,currency='UNKNOWN')]:
            self.assertEqual(self.update(p,dict(body,items=[bad]),self.student).status_code,400)
        self.assertEqual(self.update(p,dict(body,start='2026-12-01'),self.student).status_code,400)
        self.assertEqual(self.update(p,dict(body,items=[]),self.student).status_code,400)
        p=self.update(p,body,self.student).json()['body']
        row=p['workflow']['reimbursements'][0]
        self.assertEqual(row['amount'],'724.68')
        self.assertEqual(row['items'][1]['exchange_rate_basis'],100)
        self.assertEqual(row['items'][1]['cny_amount'],'712.34')
        self.assertEqual(row['items'][0]['exchange_rate'],'100.00')
        self.assertEqual(row['notes'],'Overall notes')
        self.assertEqual(ResearchEvidence.objects.filter(project_id=p['id']).count(),2)
        half_up=dict(item,currency='USD',amount='1.00',exchange_rate='100.50')
        p=self.update(p,dict(body,items=[half_up]),self.student).json()['body']
        self.assertEqual(p['workflow']['reimbursements'][0]['amount'],'1.01')
