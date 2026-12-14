"""Task-level collaboration. All writes run under the project revision lock."""
import uuid

from django.utils import timezone

from Chat.research_workflow import actionable, period_start, today


def editor_fields(body, task, end, clean_text):
    fields = {}
    if 'deadline_alert' in body and type(body['deadline_alert']) is not bool:
        raise ValueError('Invalid deadline alert')
    fields['deadline_alert'] = bool(end and body.get('deadline_alert', task.get('deadline_alert', False)))
    if 'steps' not in body:
        return fields
    items = body['steps']
    if not isinstance(items, list) or len(items) > 24:
        raise ValueError('Invalid task checklist')
    previous = {item['id']: item for item in task.get('steps', [])}
    steps = []
    for row in items:
        if not isinstance(row, dict) or set(row) - {'id', 'title'}:
            raise ValueError('Invalid step')
        title = clean_text(row, 'title', 100)
        if 'id' in row:
            old = previous.pop(row['id'], None)
            if not old:
                raise ValueError('Unknown step')
            steps.append(dict(old, title=title))
        else:
            steps.append(dict(id=str(uuid.uuid4()), title=title, done=False))
    fields['steps'] = steps
    return fields


def check_step(task, actor, body):
    step = next((s for s in task.get('steps', []) if s['id'] == body.get('step_id')), None)
    if step is None or type(body.get('done')) is not bool:
        raise ValueError('Invalid step')
    if step['done'] == body['done']:
        return False
    step.update(done=body['done'], changed_by=actor.pk, changed_at=timezone.now().isoformat())
    return True


def pending_reports(task, active, owner_id, day):
    kind = next(iter(task.get('reporting', {})), None)
    if not kind or not actionable(task, day):
        return set()
    start = period_start(kind, day).isoformat()
    # A deleted report still fulfils its period, just like the original ledger.
    submitted = {entry['user_id'] for entry in task['progress']
                 if entry.get('report_kind') == kind and entry.get('period_start') == start}
    return set(task['assignees']).intersection(active) - {owner_id} - submitted


def remind_pending(task, active, owner_id):
    day = today()
    if task.get('reminded_on') == day.isoformat():
        return None
    recipients = pending_reports(task, active, owner_id, day)
    if not recipients:
        return None
    task['reminded_on'] = day.isoformat()
    return recipients
