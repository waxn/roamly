"""BatterySample.apps: other apps' use since the last snapshot (opt-in)."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0139_activityshare'),
    ]

    operations = [
        migrations.AddField(
            model_name='batterysample',
            name='apps',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
