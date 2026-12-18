from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Message', '0051_original_video_views')]

    operations = [
        migrations.AddField(
            model_name='message',
            name='reply_excerpt',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
