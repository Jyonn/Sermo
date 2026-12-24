"""Keep disconnected rooms moving even when the last client goes away."""
import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.utils import timezone

from Activity import four_player
from Activity.landlord import LandlordService
from Activity.models import FourPlayerTable, LandlordTable, NumberDuel, SpaceActivity
from Activity.number_duel import NumberDuelService
from Activity.room_lifecycle import sync_seats

logger = logging.getLogger(__name__)


@transaction.atomic
def tick(model, pk, run_id):
    run = SpaceActivity.objects.select_for_update().get(pk=run_id)
    table = model.objects.select_for_update().filter(pk=pk).first()
    if not table:
        return
    if model is NumberDuel:
        NumberDuelService.expire(table)
        return
    now = timezone.now()
    if model is LandlordTable:
        seats = LandlordService._seats(table)
        LandlordService._advance(table, seats, now)
    else:
        seats = four_player._seats(table)
        four_player._tick(run.campaign.config['mode'], table, seats, now)
    sync_seats(table, seats, now)


class Command(BaseCommand):
    help = 'Process table timeouts and disconnected seats. Use --watch for a persistent worker.'

    def add_arguments(self, parser):
        parser.add_argument('--watch', action='store_true')

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            for model, statuses in ((LandlordTable, LandlordService.LIVE), (FourPlayerTable, four_player.LIVE),
                                    (NumberDuel, ('waiting', 'choosing', 'secrets', 'playing'))):
                active = model.objects.filter(status__in=statuses).values_list('pk', 'run_id')
                for pk, run_id in active:
                    try:
                        tick(model, pk, run_id)
                    except Exception:
                        if not options['watch']:
                            raise
                        logger.exception('Could not advance %s %s', model.__name__, pk)
            if not options['watch']:
                return
            time.sleep(3)
