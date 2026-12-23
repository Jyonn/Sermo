from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('User', '0107_oauth_friend_binding')]

    operations = [
        migrations.AddField('refreshtoken', 'login_id', models.UUIDField(db_index=True, null=True)),
        migrations.AddField('refreshtoken', 'login_at', models.DateTimeField(null=True)),
        migrations.AddField('refreshtoken', 'client_label', models.CharField(max_length=72, null=True)),
        migrations.AddField('refreshtoken', 'login_site', models.CharField(max_length=80, null=True)),
        migrations.AddField('webpushsubscription', 'login_id', models.UUIDField(null=True)),
    ]
