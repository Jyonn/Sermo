import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection, reset_queries

from Chat.scheduled import dispatch_batch


class Command(BaseCommand):
    help = 'Deliver due chat reservations, including missed deliveries after a restart'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Drain currently due messages and exit')

    def handle(self, *args, **options):
        if not options['once']:
            # Do not open a fresh MySQL connection on every idle tick.
            connection.settings_dict['CONN_MAX_AGE'] = 60
        while True:
            reset_queries()
            close_old_connections()
            if dispatch_batch():
                continue
            if options['once']:
                return
            time.sleep(1)
