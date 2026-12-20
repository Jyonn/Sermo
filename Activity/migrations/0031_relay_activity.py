from django.db import migrations


def register_relay(apps, schema_editor):
    campaign = apps.get_model('Activity', 'ActivityCampaign')
    campaign.objects.using(schema_editor.connection.alias).get_or_create(key='relay', defaults=dict(
        title='彩轨接力', title_en='Twin Tracks',
        summary='2–6 人双轨接牌，搭桥赢连击，用跳过、加牌与变色牌扭转局势。',
        summary_en='2–6 players. Bridge two tracks for an extra play or turn the tide with action cards.',
        assignment_mode='manual', duration_seconds=None, event_key='relay.finish',
        config={'mode': 'relay', 'theme': 'relay',
                'presentation': {'palette': 'ocean', 'title_art_url': '/activity/relay/title.webp'}},
    ))


class Migration(migrations.Migration):
    dependencies = [('Activity', '0030_room_quick_voice')]
    operations = [migrations.RunPython(register_relay, migrations.RunPython.noop)]
