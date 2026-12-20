from django.db import migrations


def register(apps, schema_editor):
    campaigns = apps.get_model('Activity', 'ActivityCampaign').objects.using(schema_editor.connection.alias)
    campaigns.get_or_create(key='holdem', defaults=dict(
        title='德州扑克', title_en="Texas Hold’em",
        summary='2–6 人休闲牌桌，翻牌到河牌，看看谁能组合最好的五张牌。',
        summary_en='2–6 players. Make the best five-card hand from the flop to the river.',
        assignment_mode='manual', duration_seconds=None, event_key='holdem.finish',
        config={'mode': 'holdem', 'theme': 'holdem',
                'presentation': {'palette': 'sage', 'title_art_url': '/activity/holdem/title.webp'}},
    ))
    campaigns.filter(key='relay', summary__startswith='2–6 人双轨接牌').update(
        summary='2–6 人接牌，单轨变色报单，双轨搭桥连击。',
        summary_en='2–6 players. Call your last card on a single track or bridge both tracks.')


class Migration(migrations.Migration):
    dependencies = [('Activity', '0031_relay_activity')]
    operations = [migrations.RunPython(register, migrations.RunPython.noop)]
