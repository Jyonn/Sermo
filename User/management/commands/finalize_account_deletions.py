import logging

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from User.models import User


logger = logging.getLogger(__name__)


@transaction.atomic
def finalize(user_id, cutoff):
    # Recheck under the login lock. A user may have signed in and even
    # submitted another request since this batch was selected.
    user = User.objects.select_for_update().filter(
        pk=user_id, is_deleted=False, deletion_due_at__lte=cutoff,
    ).first()
    if not user:
        return False
    user.remove()
    return True


class Command(BaseCommand):
    help = 'Finalize expired self-service account deletions.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        cutoff = timezone.now()
        due = User.objects.filter(is_deleted=False, deletion_due_at__lte=cutoff)
        if options['dry_run']:
            self.stdout.write(f'Due: {due.count()}')
            return
        last = completed = failures = 0
        while ids := list(due.filter(pk__gt=last).order_by('pk').values_list('pk', flat=True)[:100]):
            for user_id in ids:
                try:
                    completed += int(finalize(user_id, cutoff))
                except Exception:
                    logger.exception('Account deletion failed for user %s', user_id)
                    failures += 1
            last = ids[-1]
        self.stdout.write(f'Finalized: {completed}')
        if failures:
            raise CommandError(f'{failures} deletions failed and will be retried.')
