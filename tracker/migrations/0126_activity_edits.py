import django.db.models.deletion
from django.db import migrations, models


def backfill_recorded(apps, schema_editor):
    """Activities with a dedicated track were never edited before this: their
    window *is* what the phone recorded."""
    Activity = apps.get_model('tracker', 'Activity')
    Activity.objects.filter(track__isnull=False).update(
        recorded_start=models.F('start_time'), recorded_end=models.F('end_time'))


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0125_hanodeconfig'),
    ]

    operations = [
        migrations.AddField(
            model_name='activity',
            name='recorded_start',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='activity',
            name='recorded_end',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='activity',
            name='pauses',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='activity',
            name='cuts',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='activity',
            name='revision',
            field=models.IntegerField(default=0),
        ),
        migrations.CreateModel(
            name='ActivityVersion',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('number', models.IntegerField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('reason', models.CharField(default='edit', max_length=16)),
                ('snapshot', models.JSONField(default=dict)),
                ('activity', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='versions', to='tracker.activity')),
            ],
            options={
                'ordering': ['-number'],
                'unique_together': {('activity', 'number')},
            },
        ),
        migrations.RunPython(backfill_recorded, migrations.RunPython.noop),
    ]
