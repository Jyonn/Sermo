from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Activity', '0032_holdem_activity')]
    operations = [
        migrations.AddField(model_name=model, name='room_state', field=models.JSONField(null=True, blank=True))
        for model in ('numberduel', 'landlordtable', 'fourplayertable')
    ]
