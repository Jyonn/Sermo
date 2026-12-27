from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('User','0110_read_event')]
    operations = [migrations.CreateModel(name='AccountRoutine', fields=[
        ('user',models.OneToOneField(primary_key=True,serialize=False,on_delete=django.db.models.deletion.CASCADE,to='User.user')),
        ('aliases',models.JSONField(default=dict)),
        ('quiet',models.JSONField(default=dict)),
    ], options={'default_manager_name':'objects'})]
