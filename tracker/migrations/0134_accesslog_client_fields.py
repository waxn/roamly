"""Classify each logged request: client kind and name, bot category, referrer
domain, utm_source, matched route, app version and a probe flag.

Plain AddFields with constant defaults: on PostgreSQL 11+ that is a catalog
change, not a table rewrite, so it is safe on a large access log at container
start. Old rows are not backfilled; the admin panel shows them as unclassified.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0133_tripblog_doc'),
    ]

    operations = [
        migrations.AddField(
            model_name='accesslog', name='client_kind',
            field=models.CharField(blank=True, default='', max_length=8),
        ),
        migrations.AddField(
            model_name='accesslog', name='client_name',
            field=models.CharField(blank=True, default='', max_length=60),
        ),
        migrations.AddField(
            model_name='accesslog', name='bot_category',
            field=models.CharField(blank=True, default='', max_length=10),
        ),
        migrations.AddField(
            model_name='accesslog', name='referrer_domain',
            field=models.CharField(blank=True, default='', max_length=253),
        ),
        migrations.AddField(
            model_name='accesslog', name='utm_source',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
        migrations.AddField(
            model_name='accesslog', name='route',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
        migrations.AddField(
            model_name='accesslog', name='app_version',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
        migrations.AddField(
            model_name='accesslog', name='probe',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='dailylogrollup', name='bot_requests',
            field=models.PositiveIntegerField(default=0),
        ),
    ]
