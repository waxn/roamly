import django.contrib.gis.db.models.fields
import django.contrib.postgres.indexes
from django.db import migrations, models


class Migration(migrations.Migration):
    """Water for boat detection.

    WaterFeature mirrors RoadSegment/RailSegment (PostGIS geometry, so Postgres
    only): lakes and rivers as areas, coastlines (the sea is the right-hand side)
    and ferry routes as lines. WaterDownloadJob clones RailDownloadJob. Both are
    instance-wide reference/operational data that no backup builder reads, so the
    backup version is unchanged. DownloadedRegion gains the 'water' kind (a
    choices-only change, no SQL) and SiteConfig the auto-download toggle.
    """

    dependencies = [
        ('tracker', '0122_userprofile_transport_labels_version'),
    ]

    operations = [
        migrations.CreateModel(
            name='WaterFeature',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('ref', models.CharField(max_length=24, unique=True)),
                ('kind', models.CharField(db_index=True, max_length=8)),
                ('name', models.CharField(blank=True, max_length=200)),
                ('geom', django.contrib.gis.db.models.fields.GeometryField(srid=4326)),
            ],
        ),
        migrations.AddIndex(
            model_name='waterfeature',
            index=django.contrib.postgres.indexes.GistIndex(fields=['geom'], name='tracker_water_geom_gist'),
        ),
        migrations.CreateModel(
            name='WaterDownloadJob',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('running', 'Running'), ('completed', 'Completed'), ('stopped', 'Stopped')], default='running', max_length=20)),
                ('processed', models.IntegerField(default=0)),
                ('total', models.IntegerField(default=0)),
                ('features', models.IntegerField(default=0)),
                ('failed', models.IntegerField(default=0)),
                ('last_error', models.CharField(blank=True, default='', max_length=300)),
                ('last_error_kind', models.CharField(blank=True, default='', max_length=16)),
                ('last_error_endpoint', models.CharField(blank=True, default='', max_length=300)),
                ('worker_token', models.CharField(blank=True, default='', max_length=32)),
                ('started_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.AlterField(
            model_name='downloadedregion',
            name='kind',
            field=models.CharField(choices=[('road', 'Road'), ('subway', 'Subway'), ('poi', 'POI'), ('boundary', 'Boundary'), ('water', 'Water')], max_length=10),
        ),
        migrations.AddField(
            model_name='siteconfig',
            name='auto_download_water',
            field=models.BooleanField(default=True),
        ),
    ]
