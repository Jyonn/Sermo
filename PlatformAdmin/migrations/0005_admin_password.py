from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('PlatformAdmin', '0004_frontend_release_registry')]
    operations = [
        migrations.AddField('platformadminsecurity', 'password_hash', models.CharField(blank=True, default='', max_length=256), preserve_default=False),
        migrations.AddField('platformadminsecurity', 'login_challenge_hash', models.CharField(blank=True, default='', max_length=64), preserve_default=False),
        migrations.AddField('platformadminsecurity', 'login_window', models.DateTimeField(null=True)),
        migrations.AddField('platformadminsecurity', 'login_attempts', models.PositiveSmallIntegerField(default=0)),
        migrations.AddField('platformadminsecurity', 'auth_epoch', models.PositiveIntegerField(default=1)),
        migrations.AddField('platformadminsecurity', 'totp_last_counter', models.BigIntegerField(default=-1)),
    ]
