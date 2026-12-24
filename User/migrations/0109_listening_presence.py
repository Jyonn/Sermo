from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('User', '0108_login_devices')]

    operations = [
        migrations.CreateModel(
            name='ListeningPresence',
            options={'default_manager_name': 'objects'},
            fields=[
                ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                              primary_key=True, serialize=False, to='User.user')),
                ('playback_id', models.UUIDField()),
                ('track', models.JSONField()),
                ('expires_at', models.DateTimeField(db_index=True)),
            ],
        ),
    ]
