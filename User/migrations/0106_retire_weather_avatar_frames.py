from django.db import migrations


def remove_weather_frames(apps, schema_editor):
    User = apps.get_model('User', 'User')
    User.objects.using(schema_editor.connection.alias).filter(
        avatar_frame_style__in=('weather-ink', 'weather-print', 'weather-paper', 'weather-pixel'),
    ).update(avatar_frame_style='none')


class Migration(migrations.Migration):
    dependencies = [('User', '0105_user_home_city')]

    operations = [migrations.RunPython(remove_weather_frames, migrations.RunPython.noop)]
