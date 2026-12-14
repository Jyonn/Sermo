"""One opt-in reminder per task on its due date, even across worker restarts."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from Chat.models import ResearchProject
from Chat.research_notifications import notify_research
from Chat.research_workflow import actionable
from User.models import NotificationEvent

ZONE = ZoneInfo('Asia/Shanghai')


def due(task, day):
    return (task.get('deadline_alert') is True and task.get('end') == day.isoformat()
            and actionable(task, day))


@transaction.atomic
def schedule(project_id, day, dry_run=False):
    project = ResearchProject.objects.select_for_update().select_related('chat').filter(
        pk=project_id, status='active', chat__is_deleted=False, chat__space__research_enabled=True,
    ).first()
    if not project:
        return []
    # Look up today's persisted events under the project lock. No revision bump
    # or write to the task document is needed while someone is editing.
    sent = set(NotificationEvent.objects.filter(
        space_id=project.chat.space_id, created_at__gte=datetime.combine(day, time(), tzinfo=ZONE),
        payload__project_id=project.pk, payload__notice='deadline',
    ).values_list('payload__task_id', flat=True))
    ids = []
    for task in project.tasks:
        if not due(task, day) or task['id'] in sent:
            continue
        if dry_run:
            ids.append(task['id'])
            continue
        ids.extend(notify_research(project, None, 'deadline', {'task_id': task['id']},
                                   targets=task['assignees'], enqueue=False))
    return ids


class Command(BaseCommand):
    help = 'Remind assignees on the due date for tasks whose owner enabled a reminder.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        now = timezone.now().astimezone(ZONE)
        if not 9 <= now.hour < 21 and not options['dry_run']:
            self.stdout.write('Outside delivery hours.')
            return
        projects = ResearchProject.objects.filter(status='active', chat__is_deleted=False,
                                                   chat__space__research_enabled=True)
        count = 0
        for pk, tasks in projects.values_list('id', 'tasks').iterator(chunk_size=8):
            if not any(due(task, now.date()) for task in tasks):
                continue
            ids = schedule(pk, now.date(), options['dry_run'])
            count += len(ids)
            if ids and not options['dry_run']:
                # A short-lived command must finish enqueueing before exit.
                NotificationEvent._enqueue_deliveries(ids)
        self.stdout.write(('Eligible tasks: ' if options['dry_run'] else 'Notifications: ') + str(count))
