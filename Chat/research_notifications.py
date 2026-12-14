"""Translate workflow changes to scoped, actionable events, shared by all channels."""
from datetime import date
from urllib.parse import urlencode

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _, gettext_noop

from Chat.models import ChatMemberRoleChoice, ChatUserPreference
from User.models import NotificationEvent, NotificationEventTypeChoice


TITLES = {
    'task': gettext_noop('New assignment'),
    'task_edit': gettext_noop('Task details changed'),
    'unassigned': gettext_noop('Assignment removed'),
    'task_dates': gettext_noop('Task dates changed'),
    'archive': gettext_noop('Task archived'),
    'restore': gettext_noop('Task reopened'),
    'submit_delivery': gettext_noop('Work ready for review'),
    'review_delivery': gettext_noop('Submission reviewed'),
    'accepted': gettext_noop('Submission accepted'),
    'changes': gettext_noop('Revisions requested'),
    'steps_done': gettext_noop('Checklist completed'),
    'report_reminder': gettext_noop('Report requested'),
    'deadline': gettext_noop('Task due today'),
    'progress': gettext_noop('New discussion'),
    'reply': gettext_noop('New reply'),
    'request': gettext_noop('Your reply is requested'),
    'report': gettext_noop('Report submitted'),
    'settings': gettext_noop('Project settings changed'),
    'transfer': gettext_noop('Project lead changed'),
    'leave': gettext_noop('Member left'),
    'remove': gettext_noop('Membership changed'),
    'join': gettext_noop('New team member'),
    'milestone': gettext_noop('Milestone updated'),
    'award': gettext_noop('New research reward'),
    'award_edit': gettext_noop('Research reward updated'),
    'reimbursement': gettext_noop('Reimbursement submitted'),
    'reimbursement_review': gettext_noop('Reimbursement reviewed'),
    'needs_info': gettext_noop('Receipt information needed'),
    'rejected': gettext_noop('Reimbursement declined'),
    'reimbursement_resubmit': gettext_noop('Reimbursement updated'),
    'resource': gettext_noop('New research material'),
    'meeting': gettext_noop('Research meeting invitation'),
    'update': gettext_noop('Research update'),
}


def notification_text(payload, actor, hidden):
    if hidden:
        return str(_('Research update')), str(_('Open the research inbox to view this update.'))
    code = payload.get('notice') or payload.get('action')
    title = _(TITLES.get(code, TITLES['update']))
    context = ' · '.join(value for value in (
        actor, payload.get('project_title'), payload.get('task_title')
    ) if value)
    return str(title), context or str(title)


def destination(payload, event_id):
    params = {'project': payload['project_id'], 'notice': event_id}
    for key, field in (('task', 'task_id'), ('progress', 'progress_id'), ('claim', 'claim_id'), ('resource', 'resource_id'),
                       ('delivery', 'delivery_id')):
        if payload.get(field):
            params[key] = payload[field]
    action = payload.get('action')
    if action == 'report_reminder' and payload.get('report_kind') and payload.get('period_start'):
        params.update(report=payload['report_kind'], period=payload['period_start'])
    elif action == 'milestone':
        params['calendar'] = '1'
        if payload.get('milestone_id'):
            params['milestone'] = payload['milestone_id']
    elif action == 'meeting':
        params['calendar'] = '1'
        params['meeting'] = payload['meeting_id']
    elif action in ('award', 'award_edit') and 'progress' not in params:
        params['rewards'] = '1'
    elif action in ('transfer', 'join', 'leave', 'remove'):
        params['details'] = '1'
    return urlencode(params)


def notify_research(project, actor, action, body, *, targets=None, previous_task=None, enqueue=True):
    if action not in TITLES and action not in ('task_status', 'task_step'):
        return []
    rows = list(project.chat.active_members())
    owners = {row.user_id for row in rows if row.role == ChatMemberRoleChoice.OWNER}
    recipients = {row.user_id for row in rows}
    payload = dict(kind='research_update', notification_category='research', project_id=project.pk,
                   project_title=project.chat.title, action=action, revision=project.revision)
    notice = action
    task = None
    if action in ('reimbursement', 'reimbursement_resubmit', 'reimbursement_review'):
        claims = project.workflow.get('reimbursements', [])
        record = claims[0] if action == 'reimbursement' else next((r for r in claims if r['id'] == body.get('id')), None)
        if not record:
            return []
        payload['claim_id'] = record['id']
        payload['claim_revision'] = len(record.get('history', []))
        recipients = {record['user_id']} if action == 'reimbursement_review' else owners
        if action == 'reimbursement_review' and record['status'] in ('needs_info', 'rejected'):
            notice = record['status']
    elif action in ('award', 'award_edit'):
        ledger = project.workflow.get('ledger', [])
        record = ledger[0] if action == 'award' else next((r for r in ledger if r['id'] == body.get('id')), None)
        if not record:
            return []
        recipients = {record['user_id']}
        if record.get('source_id'):
            source = next((t for t in project.tasks if any(p['id'] == record['source_id'] and not p.get('deleted_at')
                                                         for p in t['progress'])), None)
            if source:
                payload.update(task_id=source['id'], task_title=source['title'], progress_id=record['source_id'])
    elif action == 'milestone' and not body.get('delete'):
        payload['milestone_id'] = body['id']
    elif action == 'meeting':
        payload['meeting_id'] = body['meeting_id']
    elif action == 'resource':
        payload['resource_id'] = body['resource_id']
    if action in ('task', 'task_edit', 'task_dates', 'task_status', 'task_step', 'progress',
                  'report_reminder', 'deadline', 'resource', 'submit_delivery', 'review_delivery'):
        task = project.tasks[-1] if action == 'task' else next((t for t in project.tasks if t['id'] == body.get('task_id')), None)
    if task:
        payload.update(kind='research_task', task_id=task['id'], task_title=task['title'])
        recipients = set(task['assignees']) | owners
        if action == 'task_edit' and previous_task:
            recipients.update(previous_task['assignees'])
        if action in ('task_dates', 'task_status', 'task_edit') and previous_task == task:
            return []
        if action == 'submit_delivery':
            recipients = owners
            payload['delivery_id'] = task['deliveries'][0]['id']
        elif action == 'review_delivery':
            reviewed = next(row for row in task['deliveries'] if row['id'] == body['delivery_id'])
            recipients = {reviewed['user_id']}
            notice = reviewed['status']
            payload['delivery_id'] = reviewed['id']
        elif action == 'deadline':
            from Chat.research_delivery import latest_deliveries
            recipients.difference_update(uid for uid, row in latest_deliveries(task).items()
                                         if row['status'] in ('pending', 'accepted'))
        elif action == 'task_status':
            notice = 'archive' if task['status'] == 'archived' else 'restore'
        elif action == 'task_step':
            if not all(step['done'] for step in task['steps']):
                return []
            recipients = owners
            notice = 'steps_done'
        elif action == 'report_reminder':
            from Chat.research_workflow import period_start
            payload['report_kind'] = next(iter(task['reporting']))
            payload['period_start'] = period_start(payload['report_kind'], date.fromisoformat(task['reminded_on'])).isoformat()
        elif action == 'progress':
            entry = task['progress'][0]
            payload.update(kind='research_progress', progress_id=entry['id'])
            if entry.get('report_kind'):
                payload['report_kind'] = entry['report_kind']
                notice = 'report'
                recipients = owners.copy()
            if entry.get('reply_to'):
                notice = 'reply'
                recipients = {p['user_id'] for p in task['progress'] if p['id'] == entry['reply_to']}
            if entry.get('response_to'):
                if notice != 'reply':
                    recipients = set()
                recipients.add(entry['response_to'])
    elif action in ('task_step', 'deadline', 'progress', 'report_reminder', 'submit_delivery', 'review_delivery'):
        return []
    if targets is not None:
        recipients.intersection_update(targets)
    muted = set(ChatUserPreference.objects.filter(chat=project.chat, notifications_muted=True)
                .values_list('user_id', flat=True))
    recipients.difference_update(muted)
    if actor:
        recipients.discard(actor.pk)
    ids = []
    for row in rows:
        if row.user_id not in recipients:
            continue
        code = notice
        if action == 'progress' and entry.get('response_to') == row.user_id:
            code = 'request'
        if action == 'task_edit' and previous_task:
            if row.user_id not in task['assignees'] and row.user_id in previous_task['assignees']:
                code = 'unassigned'
            elif row.user_id in task['assignees'] and row.user_id not in previous_task['assignees']:
                code = 'task'
        event = NotificationEvent.objects.create(
            user_id=row.user_id, space_id=project.chat.space_id, actor=actor,
            event_type=NotificationEventTypeChoice.SYSTEM, payload=dict(payload, notice=code),
        )
        ids.append(event.pk)
    if enqueue and ids:
        NotificationEvent._enqueue_deliveries_after_commit(ids)
    return ids


def deliverable(event):
    """Recheck at send time. A delayed email must not outlive access or an answered request."""
    from Chat.research_inbox import active_projects
    from Chat.research_workflow import today
    from Chat.research_tasks import pending_reports

    data = event.payload
    if not event.user.space.research_enabled or event.user.is_deleted:
        return False
    if not NotificationEvent.objects.filter(pk=event.pk, is_read=False).exists():
        return False
    projects = active_projects(event.user).filter(pk=data['project_id'])
    muted = ChatUserPreference.objects.filter(user_id=event.user_id, notifications_muted=True)
    projects = projects.exclude(chat_id__in=muted.values('chat_id'))
    action = data.get('action')
    if action == 'meeting':
        from Chat.models import ResearchMeeting
        from uuid import UUID
        try:
            invitation = UUID(str(data.get('meeting_id')))
        except ValueError:
            return False
        meeting = ResearchMeeting.objects.filter(
            invitation_id=invitation, project__in=projects.filter(status='active'), status='invited',
        ).only('payload').first()
        if not meeting or event.user_id not in meeting.payload.get('members', []):
            return False
        if meeting.payload.get('recurrence'):
            return True
        end = parse_datetime(meeting.payload.get('end') or '')
        return bool(end and timezone.is_aware(end) and end > timezone.now())
    if action in ('reimbursement', 'reimbursement_resubmit', 'reimbursement_review'):
        project = projects.filter(status='active').only('workflow', 'chat_id').first()
        if not project:
            return False
        claim = next((r for r in (project.workflow or {}).get('reimbursements', [])
                      if r['id'] == data.get('claim_id')), None)
        if not claim or len(claim.get('history', [])) != data.get('claim_revision', 0):
            return False
        if action == 'reimbursement_review':
            return claim['user_id'] == event.user_id and claim['status'] != 'submitted'
        return claim['status'] == 'submitted' and project.chat.is_owner(event.user)
    if data.get('resource_id'):
        return projects.filter(status='active', resources__pk=data['resource_id']).exists()
    if data.get('milestone_id'):
        project = projects.filter(status='active').only('workflow').first()
        return bool(project and any(row['id'] == data['milestone_id']
                                    for row in (project.workflow or {}).get('milestones', [])))
    notice = data.get('notice')
    if notice not in ('submit_delivery', 'accepted', 'changes', 'task', 'unassigned', 'task_edit', 'task_dates', 'archive', 'restore',
                      'deadline', 'report_reminder', 'request', 'steps_done') and not data.get('progress_id'):
        return projects.exists()
    project = projects.filter(status='active').only('tasks', 'chat_id').first()
    if not project:
        return False
    task = next((t for t in project.tasks if t['id'] == data.get('task_id')), None)
    if not task:
        return False
    assigned = event.user_id in task['assignees']
    if notice == 'archive':
        return task['status'] == 'archived' and assigned
    if task['status'] != 'active':
        return False
    if action in ('submit_delivery', 'review_delivery'):
        from Chat.research_delivery import latest_deliveries
        delivery = next((d for d in latest_deliveries(task).values() if d['id'] == data.get('delivery_id')), None)
        if not delivery:
            return False
        if action == 'submit_delivery':
            return delivery['status'] == 'pending' and project.chat.is_owner(event.user)
        return delivery['user_id'] == event.user_id and delivery['status'] == notice
    # A queued assignment must still match the roster, even after multiple edits.
    if notice == 'unassigned':
        return not assigned
    if notice in ('task', 'task_edit', 'task_dates', 'restore'):
        return assigned
    if data.get('progress_id'):
        entry = next((p for p in task['progress'] if p['id'] == data['progress_id']), None)
        if not entry or entry.get('deleted_at'):
            return False
        if data.get('notice') == 'report':
            return project.chat.is_owner(event.user)
        if data.get('notice') == 'request':
            return entry.get('response_to') == event.user_id and not entry.get('resolved_at')
        return True
    if notice == 'steps_done':
        return bool(task.get('steps')) and all(step['done'] for step in task['steps']) and project.chat.is_owner(event.user)
    if event.user_id not in task['assignees']:
        return False
    day = today()
    if data['notice'] == 'deadline':
        from Chat.research_delivery import latest_deliveries
        current = latest_deliveries(task).get(event.user_id, {})
        return (task.get('deadline_alert') and task.get('end') == day.isoformat()
                and current.get('status') not in ('pending', 'accepted'))
    owner_id = project.chat.active_members().filter(role=ChatMemberRoleChoice.OWNER).values_list('user_id', flat=True).first()
    return (task.get('reminded_on') == day.isoformat() and data.get('report_kind') in task.get('reporting', {})
            and event.user_id in pending_reports(task, {event.user_id}, owner_id, day))
