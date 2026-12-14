"""Private, member-scoped research feed. Reuse delivery events and their read flags."""
import hashlib
import json
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from django.views import View

from Chat.models import ChatMemberStatusChoice, ResearchProject
from Chat.research import fail, incoming_invitations
from User.models import NotificationDelivery, NotificationDeliveryStatusChoice, NotificationEvent, NotificationEventTypeChoice
from utils import auth


def active_projects(user):
    return ResearchProject.objects.filter(
        chat__space_id=user.space_id, chat__is_deleted=False,
        chat__chat_members__user=user,
        chat__chat_members__status=ChatMemberStatusChoice.ACTIVE,
    )


def inbox(user, projects=None):
    if projects is None:
        projects = list(active_projects(user).values_list('id', flat=True))
    return NotificationEvent.objects.filter(
        user=user, space_id=user.space_id, event_type=NotificationEventTypeChoice.SYSTEM,
        created_at__gte=timezone.now() - timedelta(days=30),
        payload__notification_category='research', payload__project_id__in=projects,
    )


def summary(rows):
    return rows.aggregate(unread=Count('id', filter=Q(is_read=False)), latest=Max('id'))


@transaction.atomic
def acknowledge(selected):
    # Remove queued work immediately. In-flight attempts still recheck access and read state.
    selected.filter(is_read=False).update(is_read=True)
    NotificationDelivery.objects.filter(
        event__in=selected, status=NotificationDeliveryStatusChoice.PENDING,
    ).update(status=NotificationDeliveryStatusChoice.SKIPPED, detail='research_read_or_unavailable')


def acknowledge_response(project, actor, action, body):
    """The project lock is held. Only settle the request that the actor just answered."""
    if action not in ('review_delivery', 'submit_delivery', 'reimbursement_review', 'reimbursement_resubmit'):
        return
    events = inbox(actor, [project.pk])
    if action == 'review_delivery':
        events = events.filter(payload__action='submit_delivery', payload__delivery_id=body['delivery_id'])
    elif action == 'submit_delivery':
        task = next(t for t in project.tasks if t['id'] == body['task_id'])
        previous = next((entry for entry in task['deliveries'][1:]
                         if entry['user_id'] == actor.pk and not entry.get('closed_at')), None)
        if not previous or previous['status'] != 'changes':
            return
        events = events.filter(payload__notice='changes', payload__delivery_id=previous['id'])
    else:
        claim = next(c for c in project.workflow['reimbursements'] if c['id'] == body['id'])
        version = len(claim.get('history', [])) - 1
        events = events.filter(payload__claim_id=claim['id'], payload__claim_revision=version)
        if action == 'reimbursement_review':
            events = events.filter(payload__action__in=['reimbursement', 'reimbursement_resubmit'])
        else:
            events = events.filter(payload__notice='needs_info')
    acknowledge(events)


def item(event):
    data = event.payload
    actor = event.actor
    # Never echo raw workflow data, receipts, files or the body of a report.
    return dict(
        id=event.pk, read=event.is_read, created_at=event.created_at.isoformat(),
        actor=actor.dictify('name', 'user_id', 'avatar_uri', 'avatar_cache_key')
        if actor and not actor.is_deleted else None,
        **{key: data.get(key) for key in (
            'project_id', 'project_title', 'task_id', 'task_title', 'progress_id',
            'action', 'notice', 'milestone_id', 'delivery_id', 'meeting_id', 'claim_id', 'resource_id', 'report_kind', 'period_start', 'revision',
        )},
    )


class ResearchInboxView(View):
    @auth.require_user
    def get(self, request):
        if not request.user.space.research_enabled:
            return fail('Research is disabled in this space', 403)
        if request.GET.get('brief') == '1' and request.GET.get('watch') == '1':
            # Reuse the scope lookup so changes without an inbox event can invalidate the workbench.
            from Chat.research_workflow import today
            projects = list(active_projects(request.user).order_by('id').values_list('id', 'revision'))
            status = summary(inbox(request.user, [pk for pk, _ in projects]))
            invitations = list(incoming_invitations(request.user).values_list('pk', flat=True)[:200])
            stamp = json.dumps([today().isoformat(), projects, invitations], separators=(',', ':'), default=str)
            return dict(**status, invitations=len(invitations), change_token=hashlib.sha256(stamp.encode()).hexdigest()[:20])
        events = inbox(request.user)
        if 'discussion' in request.GET:
            # Only return opaque IDs for rendering receipts, never discussion text or award notices.
            task = request.GET['discussion']
            if not task or len(task) > 64:
                return fail('Invalid task')
            pairs = events.filter(payload__action='progress', payload__task_id=task, is_read=False
                                  ).order_by('-id').values_list('payload__progress_id', 'id')[:500]
            return dict(entries=[dict(progress_id=key, id=pk) for key, pk in pairs if key])
        status = summary(events)
        if request.GET.get('brief') == '1':
            return status
        if 'project' in request.GET:
            try:
                project = int(request.GET['project'])
                if not 0 < project < 2**63:
                    raise ValueError
            except ValueError:
                return fail('Invalid project')
            events = events.filter(payload__project_id=project)
            status['project_unread'] = events.filter(is_read=False).count()
        if request.GET.get('unread') == '1':
            events = events.filter(is_read=False)
        if 'before' in request.GET:
            try:
                before = int(request.GET['before'])
                if not 0 < before < 2**63:
                    raise ValueError
            except ValueError:
                return fail('Invalid cursor')
            events = events.filter(pk__lt=before)
        page = list(events.select_related('actor').order_by('-id')[:31])
        return dict(**status, items=[item(row) for row in page[:30]], more=len(page) > 30)

    @auth.require_user
    def post(self, request):
        if not request.user.space.research_enabled:
            return fail('Research is disabled in this space', 403)
        try:
            if len(request.body) > 512:
                raise ValueError
            body = json.loads(request.body)
            if isinstance(body, dict) and set(body) == {'discussion_ids'}:
                ids = body['discussion_ids']
                if (not isinstance(ids, list) or not 1 <= len(ids) <= 20 or
                        any(type(pk) is not int or not 0 < pk < 2**63 for pk in ids)):
                    raise ValueError
                events = inbox(request.user)
                acknowledge(events.filter(pk__in=ids, payload__action='progress'))
                return summary(events)
            if not isinstance(body, dict) or set(body) not in ({'id'}, {'through'}, {'through', 'project'}):
                raise ValueError
            if 'project' in body and (type(body['project']) is not int or not 0 < body['project'] < 2**63):
                raise ValueError
            key = 'id' if 'id' in body else 'through'
            value = body[key]
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError
        except (TypeError, ValueError):
            return fail('A notification or a read cursor is required')
        events = inbox(request.user)
        # A new arrival between opening the drawer and marking it read stays unread.
        selected = events.filter(pk=value) if key == 'id' else events.filter(pk__lte=value)
        if 'project' in body:
            selected = selected.filter(payload__project_id=body['project'])
        acknowledge(selected)
        return summary(events)
