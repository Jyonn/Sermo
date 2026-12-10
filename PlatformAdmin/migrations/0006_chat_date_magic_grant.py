from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('PlatformAdmin', '0005_admin_password'),
        ('Space', '0001_initial'),
        ('User', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='ChatDateMagicGrant',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('date', models.DateField()),
                ('space', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='Space.space')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='chat_date_magic_grants', to='User.user')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('user', 'space', 'date'), name='unique_chat_date_magic_grant')],
            },
        ),
    ]
