from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('Chat', '0033_scheduled_messages'),
        ('Message', '0052_message_reply_excerpt'),
        ('Sticker', '0008_stickerseries_descriptions'),
    ]
    operations = [
        migrations.AddField('scheduledmessage', 'message_type', models.PositiveSmallIntegerField(default=0, db_default=0)),
        migrations.AddField('scheduledmessage', 'media_resource', models.ForeignKey(
            'Message.MediaResource', related_name='reservations', on_delete=models.PROTECT, null=True)),
        migrations.AddField('scheduledmessage', 'sticker', models.ForeignKey(
            'Sticker.StickerAsset', related_name='reservations', on_delete=models.PROTECT, null=True)),
        migrations.AddField('scheduledmessage', 'reply_options', models.JSONField(null=True)),
    ]
