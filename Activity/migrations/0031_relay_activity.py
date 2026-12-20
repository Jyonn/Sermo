from django.db import migrations


def register_relay(apps, schema_editor):
    campaign = apps.get_model('Activity', 'ActivityCampaign')
    campaign.objects.using(schema_editor.connection.alias).get_or_create(key='relay', defaults=dict(
        title='彩轨接力', title_en='Twin Tracks',
        summary='四人双轨接牌，同色或同数字即可出牌，搭桥赢得连击。',
        summary_en='Match colors or numbers on two tracks. Bridge both for an extra play.',
        assignment_mode='manual', duration_seconds=None, event_key='relay.finish',
        config={'mode': 'relay', 'theme': 'relay',
                'presentation': {'palette': 'ocean', 'title_art_url': '/activity/relay/title.webp'}},
    ))


class Migration(migrations.Migration):
    dependencies = [('Activity', '0030_room_quick_voice')]
    operations = [migrations.RunPython(register_relay, migrations.RunPython.noop)]
