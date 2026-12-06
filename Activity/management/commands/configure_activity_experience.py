import json
import re
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Activity.experience import activity_experience
from Activity.models import ActivityCampaign
from Activity.presentation import presentation


class Command(BaseCommand):
    help = 'Publish a versioned activity page using a schema-1 JSON file.'

    def add_arguments(self, parser):
        parser.add_argument('key')
        parser.add_argument('file', type=Path)
        parser.add_argument('--create', action='store_true')
        parser.add_argument('--title')
        parser.add_argument('--title-en', default='')
        parser.add_argument('--summary', default='')
        parser.add_argument('--summary-en', default='')
        parser.add_argument('--days', type=int)
        parser.add_argument('--personal-target', type=int, default=0)
        parser.add_argument('--personal-reward', metavar='TYPE:REWARD_ID:RESOURCE_KEY')

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            source = options['file'].read_bytes()
            if len(source) > 65_536:
                raise CommandError('Activity page exceeds 64 KiB.')
            manifest = json.loads(source)
        except (OSError, UnicodeError, ValueError) as error:
            raise CommandError(f'Could not read the activity page: {error}') from error

        key = options['key']
        campaign = ActivityCampaign.objects.select_for_update().filter(key=key).first()
        if options['create']:
            if campaign:
                raise CommandError('Campaign already exists. Omit --create to update the page.')
            if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', key) or key in ('active', 'admin') or not options['title']:
                raise CommandError('A valid campaign key and --title are required.')
            days = options['days']
            target = options['personal_target']
            if (days is not None and not 1 <= days <= 3650) or not 0 <= target <= 10000:
                raise CommandError('Activity duration or personal target is out of range.')
            rules = {'personal_event_target': target}
            if reward := options['personal_reward']:
                match = re.fullmatch(r'(background|bubble|frame|profile|identity|statement):([\w.-]{1,120}):([\w.-]{1,120})', reward, re.ASCII)
                if not match or not target:
                    raise CommandError('A valid reward and positive personal target are required.')
                kind, reward_id, resource_key = match.groups()
                rules['personal_reward_pool'] = [dict(resource_type=kind, reward_id=reward_id, resource_key=resource_key)]
            copy = {field: options[field].strip() for field in ('title', 'title_en', 'summary', 'summary_en')}
            if not copy['title'] or any(len(value) > ActivityCampaign._meta.get_field(field).max_length for field, value in copy.items()):
                raise CommandError('Campaign title or summary is invalid.')
            campaign = ActivityCampaign(key=key, config=rules, duration_seconds=days * 86400 if days else None, **copy)
        elif campaign is None:
            raise CommandError('Campaign not found.')

        config = {**campaign.config, 'experience': manifest}
        if isinstance(manifest, dict) and 'presentation' in manifest:
            visual = presentation({'presentation': manifest['presentation']})
            if not visual or visual != manifest['presentation']:
                raise CommandError('Invalid campaign artwork.')
            config['presentation'] = visual
        page = activity_experience(config)
        if page is None:
            raise CommandError('Invalid schema-1 activity page.')
        campaign.config = {**config, 'experience': {key: value for key, value in page.items() if key != 'revision'}}
        if options['create']:
            campaign.save(force_insert=True)
        else:
            campaign.save(update_fields=['config'])
        self.stdout.write(self.style.SUCCESS(f"{campaign.key} activity page published at {page['revision']}."))
