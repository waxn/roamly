"""HANodeConfig: alert state, media mirroring, connector failover mode, pairing
and watchdog fields for the backup server (tracker/ha/)."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0136_batterysample'),
    ]

    operations = [
        migrations.AddField(model_name='hanodeconfig', name='failover_mode',
                            field=models.CharField(default='dns', max_length=10)),
        migrations.AddField(model_name='hanodeconfig', name='media_sync',
                            field=models.BooleanField(default=True)),
        migrations.AddField(model_name='hanodeconfig', name='last_media_sync_at',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='hanodeconfig', name='media_stats',
                            field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='hanodeconfig', name='alerts',
                            field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='hanodeconfig', name='sync_failures',
                            field=models.PositiveIntegerField(default=0)),
        migrations.AddField(model_name='hanodeconfig', name='dns_failures',
                            field=models.PositiveIntegerField(default=0)),
        migrations.AddField(model_name='hanodeconfig', name='last_tick_at',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='hanodeconfig', name='last_peer_seen_at',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='hanodeconfig', name='peer_info',
                            field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='hanodeconfig', name='connector_state',
                            field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='hanodeconfig', name='connector_seen_at',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='hanodeconfig', name='connector_test_until',
                            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='hanodeconfig', name='pairing',
                            field=models.JSONField(blank=True, default=dict)),
    ]
