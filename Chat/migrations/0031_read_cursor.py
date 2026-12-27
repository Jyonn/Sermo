from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Chat', '0030_chatuserpreference_weather_city')]
    operations = [
        migrations.AddField(model_name='chatreadstate', name='last_read_message_id',
                            field=models.PositiveBigIntegerField(null=True, blank=True)),
    ]
