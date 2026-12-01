from django.db import migrations


def reset_retired_appearances(apps, schema_editor):
    user = apps.get_model('User', 'User')
    users = user.objects.using(schema_editor.connection.alias)
    users.filter(avatar_frame_style__in=('joker-xue', 'khalil-fong', 'gem', 'eason-chan')).update(avatar_frame_style='none')
    users.filter(profile_card_theme='she').update(profile_card_theme='default')


class Migration(migrations.Migration):
    dependencies = [('User', '0103_anonymous_personas')]

    operations = [migrations.RunPython(reset_retired_appearances, migrations.RunPython.noop)]
