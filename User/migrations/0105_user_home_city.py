from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('User', '0104_retire_music_appearances')]

    operations = [
        migrations.AddField(
            model_name='user',
            name='home_city_id',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
    ]
