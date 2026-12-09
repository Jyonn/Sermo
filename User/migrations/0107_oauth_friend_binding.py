import uuid

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('User', '0106_retire_weather_avatar_frames')]

    operations = [
        migrations.CreateModel(
            name='OAuthFriendBinding',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('client_id', models.CharField(max_length=80)),
                ('disconnect_key', models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ('disconnected_at', models.DateTimeField(blank=True, null=True)),
                ('grant', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='User.oauthgrant')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='User.user')),
            ],
            options={'constraints': [
                models.UniqueConstraint(fields=('client_id', 'user'), name='uq_oauth_friend_binding_client_user'),
            ]},
        ),
    ]
