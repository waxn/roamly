"""BatterySample: opt-in battery snapshots from the Android app (Diagnostics → Battery)."""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0135_uploadbatch'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='BatterySample',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('device_id', models.CharField(blank=True, default='', max_length=100)),
                ('client_id', models.CharField(max_length=40)),
                ('timestamp', models.DateTimeField()),
                ('level', models.FloatField(blank=True, null=True)),
                ('status', models.CharField(blank=True, default='', max_length=16)),
                ('plugged', models.CharField(blank=True, default='', max_length=10)),
                ('temperature_c', models.FloatField(blank=True, null=True)),
                ('voltage_mv', models.IntegerField(blank=True, null=True)),
                ('current_now', models.BigIntegerField(blank=True, null=True)),
                ('current_avg', models.BigIntegerField(blank=True, null=True)),
                ('charge_counter_uah', models.BigIntegerField(blank=True, null=True)),
                ('energy_nwh', models.BigIntegerField(blank=True, null=True)),
                ('screen_on', models.BooleanField(blank=True, null=True)),
                ('power_save', models.BooleanField(blank=True, null=True)),
                ('device_idle', models.BooleanField(blank=True, null=True)),
                ('app_version', models.CharField(blank=True, default='', max_length=20)),
                ('device', models.JSONField(blank=True, default=dict)),
                ('app', models.JSONField(blank=True, default=dict)),
                ('settings', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='battery_samples', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'unique_together': {('user', 'client_id')},
                'indexes': [models.Index(fields=['user', 'device_id', 'timestamp'], name='tracker_bat_user_dev_ts_idx')],
            },
        ),
    ]
