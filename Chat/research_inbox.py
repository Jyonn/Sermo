"""Private, member-scoped research feed. Reuse delivery events and their read flags."""
import json
from datetime import timedelta

from django.db.models import Count, Max, Q
from django.utils import timezone
from django.views import View

from Chat.models import ChatMemberStatusChoice, ResearchProject
from Chat.research import fail
from User.models import NotificationEvent, NotificationEventTypeChoice
from utils import auth


def active_projects(user):
    return ResearchProject.objects.filter(
        chat__space_id=user.space_id, chat__is_deleted=False,
        chat__chat_members__user=user,
        chat__chat_members__status=ChatMemberStatusChoice.ACTIVE,
    )


def inbox(user):
    projects = list(active_projects(user).values_list('id', flat=True))
    return NotificationEvent.objects.filter(
        user=user, space_id=user.space_id, event_type=NotificationEventTypeChoice.SYSTEM,
        created_at__gte=timezone.now() - timedelta(days=30),
        payload__notification_category='research', payload__project_id__in=projects,
    )


def summary(rows):
    return rows.aggregate(unread=Count('id', filter=Q(is_read=False)), latest=Max('id'))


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
            'action', 'notice', 'meeting_id', 'claim_id', 'resource_id', 'report_kind', 'period_start', 'revision',
        )},
    )


class ResearchInboxView(View):
    @auth.require_user
    def get(self, request):
        if not request.user.space.research_enabled:
            return fail('Research is disabled in this space', 403)
        events = inbox(request.user)
        status = summary(events)
        if request.GET.get('brief') == '1':
            return status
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
            if len(request.body) > 256:
                raise ValueError
            body = json.loads(request.body)
            if not isinstance(body, dict) or set(body) not in ({'id'}, {'through'}):
                raise ValueError
            key, value = next(iter(body.items()))
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError
        except (TypeError, ValueError):
            return fail('A notification or a read cursor is required')
        events = inbox(request.user)
        # A new arrival between opening the drawer and marking it read stays unread.
        selected = events.filter(pk=value) if key == 'id' else events.filter(pk__lte=value)
        selected.filter(is_read=False).update(is_read=True)
        return summary(events)
