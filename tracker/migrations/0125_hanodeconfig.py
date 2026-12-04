from django.db import migrations, models


class Migration(migrations.Migration):
    """Active-passive HA node settings and state (tracker/ha/).

    Node-local: the HA sync never replicates it, and no backup builder reads
    it, so the backup version is unchanged.
    """

    dependencies = [
        ('tracker', '0124_map_precompute'),
    ]

    operations = [
        migrations.CreateModel(
            name='HANodeConfig',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('peer_url', models.CharField(blank=True, default='', max_length=300)),
                ('primary_check_url', models.CharField(blank=True, default='', max_length=300)),
                ('primary_tunnel_target', models.CharField(blank=True, default='', max_length=300)),
                ('standby_tunnel_target', models.CharField(blank=True, default='', max_length=300)),
                ('auto_failover', models.BooleanField(default=True)),
                ('auto_failback', models.BooleanField(default=True)),
                ('failover_checks', models.PositiveSmallIntegerField(default=5)),
                ('state', models.CharField(default='normal', max_length=12)),
                ('state_changed_at', models.DateTimeField(blank=True, null=True)),
                ('consecutive_failures', models.PositiveIntegerField(default=0)),
                ('last_health', models.JSONField(blank=True, default=dict)),
                ('last_health_at', models.DateTimeField(blank=True, null=True)),
                ('last_sync_at', models.DateTimeField(blank=True, null=True)),
                ('last_tables_sync_at', models.DateTimeField(blank=True, null=True)),
                ('last_bucket_check_at', models.DateTimeField(blank=True, null=True)),
                ('last_bootstrap_at', models.DateTimeField(blank=True, null=True)),
                ('last_location_id', models.BigIntegerField(default=0)),
                ('table_hashes', models.JSONField(blank=True, default=dict)),
                ('promoted_at', models.DateTimeField(blank=True, null=True)),
                ('last_dns_check_at', models.DateTimeField(blank=True, null=True)),
                ('last_dns_target', models.CharField(blank=True, default='', max_length=300)),
                ('last_failback_at', models.DateTimeField(blank=True, null=True)),
                ('last_error', models.TextField(blank=True, default='')),
                ('last_error_at', models.DateTimeField(blank=True, null=True)),
                ('events', models.JSONField(blank=True, default=list)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
