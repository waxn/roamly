"""UploadBatch: one row per point upload, for the admin panel's Uploads tab."""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0134_accesslog_client_fields'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='dailylogrollup', name='upload_batches',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='dailylogrollup', name='upload_points',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.CreateModel(
            name='UploadBatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('endpoint', models.CharField(choices=[('push', 'Single point'), ('batch', 'Batch'), ('hw', 'Hardware tracker'), ('cells', 'Cell samples')], max_length=8)),
                ('devices', models.CharField(blank=True, max_length=200)),
                ('submitted', models.PositiveIntegerField(default=0)),
                ('stored', models.PositiveIntegerField(blank=True, null=True)),
                ('duplicates', models.PositiveIntegerField(blank=True, null=True)),
                ('rejected', models.PositiveIntegerField(default=0)),
                ('oldest_point', models.DateTimeField(blank=True, null=True)),
                ('newest_point', models.DateTimeField(blank=True, null=True)),
                ('status_code', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('response_ms', models.PositiveIntegerField(blank=True, null=True)),
                ('bytes', models.PositiveIntegerField(blank=True, null=True)),
                ('gzip', models.BooleanField(default=False)),
                ('client_name', models.CharField(blank=True, max_length=60)),
                ('app_version', models.CharField(blank=True, max_length=20)),
                ('ip_address', models.GenericIPAddressField(blank=True, null=True)),
                ('timestamp', models.DateTimeField(db_index=True)),
                ('user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='upload_batches', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-timestamp'],
                'indexes': [models.Index(fields=['user', '-timestamp'], name='tracker_upl_user_idx')],
            },
        ),
    ]
