from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Chat', '0029_groupvoicecall_groupvoiceparticipant_and_more')]

    operations = [
        migrations.AddField(
            model_name='chatuserpreference', name='weather_city',
            field=models.JSONField(blank=True, default=dict, null=True),
        ),
    ]
