"""Per-assignee handoffs. The project row is locked and revision checked by ResearchView."""
import uuid

from django.utils import timezone

from Chat.research_workflow import today


def latest_deliveries(task):
    """Newest first. A previous assignment cycle cannot satisfy the current one."""
    latest = {}
    if not task.get('requires_review'):
        return latest
    for entry in task.get('deliveries', []):
        if entry['user_id'] in task['assignees'] and not entry.get('closed_at'):
            latest.setdefault(entry['user_id'], entry)
    return latest


def close_deliveries(task, user_ids):
    for entry in task.get('deliveries', []):
        if entry['user_id'] in user_ids and not entry.get('closed_at'):
            entry['closed_at'] = timezone.now().isoformat()


def attach_documents(project, actor, entry, body, *, review=False):
    from Chat.research_resources import retain_documents
    ids = body.get('files', [])
    if not isinstance(ids, list) or len(ids) > 6 or any(type(pk) is not int or not 0 < pk < 2**63 for pk in ids):
        raise ValueError('Invalid document IDs')
    if ids:
        field = 'feedback' if review else 'files'
        documents = retain_documents(project, actor, field + ':' + entry['id'], ids)
        entry[field] = [dict(id=pk, name=documents[pk].file_name, size=documents[pk].asset.file_size) for pk in ids]


def open_document(project, viewer, task, body):
    if not task or type(body.get('resource_id')) is not int or not 0 < body['resource_id'] < 2**63:
        return None
    entry = next((row for row in task.get('deliveries', []) if row['id'] == body.get('delivery_id')), None)
    if not entry or (viewer.pk != entry['user_id'] and not project.chat.is_owner(viewer)):
        return None
    for field in ('files', 'feedback'):
        if any(file['id'] == body['resource_id'] for file in entry.get(field, [])):
            row = project.evidence.select_related('media__asset').filter(
                reimbursement_id=field + ':' + entry['id'], media_id=body['resource_id'],
            ).first()
            return row.media if row else None
    return None


def submit(project, task, actor, body, clean_text):
    user_id = actor.pk
    if task['start'] > today().isoformat():
        raise ValueError('Task has not started')
    existing = latest_deliveries(task).get(user_id)
    if existing and existing['status'] != 'changes':
        return False
    entries = task.setdefault('deliveries', [])
    if len(entries) >= 500:
        raise ValueError('Too many submissions')
    entry = dict(id=str(uuid.uuid4()), user_id=user_id, body=clean_text(body, 'body', 4000),
                 status='pending', created_at=timezone.now().isoformat())
    attach_documents(project, actor, entry, body)
    entries.insert(0, entry)
    return True


def review(project, task, actor, active, body, clean_text):
    reviewer_id = actor.pk
    result = body.get('result')
    if result not in ('accepted', 'changes'):
        raise ValueError('Invalid decision')
    entry = next((row for row in latest_deliveries(task).values() if row['id'] == body.get('delivery_id')), None)
    if not entry or entry['status'] != 'pending' or entry['user_id'] not in active or entry['user_id'] == reviewer_id:
        return False
    note = clean_text(body, 'note', 2000, result == 'changes') if body.get('note') or result == 'changes' else ''
    attach_documents(project, actor, entry, body, review=True)
    entry.update(status=result, note=note, reviewer_id=reviewer_id, reviewed_at=timezone.now().isoformat())
    return True
