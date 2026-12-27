from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('User', '0109_listening_presence'), ('Chat', '0031_read_cursor')]
    operations = [
        migrations.AlterField(model_name='userstateevent', name='kind', field=models.CharField(
            choices=[(kind, kind) for kind in ('chat.read', 'chat_shortcuts.changed', 'chats.changed',
                                               'friends.changed', 'friend_requests.changed')],
            db_index=True, max_length=32)),
    ]
