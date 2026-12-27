from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('Chat','0031_read_cursor')]
    operations = [
        migrations.AddField('chatuserpreference', 'folder', models.CharField(max_length=24, blank=True, default='')),
        migrations.AddField('chatuserpreference', 'priority', models.BooleanField(default=False)),
        migrations.AddField('chatuserpreference', 'archived', models.BooleanField(default=False)),
        migrations.AddField('chatuserpreference', 'snoozed_until', models.DateTimeField(null=True, blank=True)),
    ]
