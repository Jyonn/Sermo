from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('User', '0112_scheduled_messages')]

    operations = [
        migrations.AddField(
            model_name='user',
            name='deletion_due_at',
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
