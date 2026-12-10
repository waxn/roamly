"""Refill recent gaps with the multi-point, speed-ramped filler.

The old filler left one midpoint per gap. Its batches from the last 30 days
(the filler's first-scan window) are marked undone, not deleted, and every
scan cursor is reset so the next sweep fills those gaps again. Reversing puts
the old batches back.
"""
from datetime import timedelta

from django.db import migrations
from django.utils import timezone

NOTE = 'Auto-filled missed fixes'


def forward(apps, schema_editor):
    EditBatch = apps.get_model('tracker', 'EditBatch')
    UserProfile = apps.get_model('tracker', 'UserProfile')
    since = timezone.now() - timedelta(days=30)
    EditBatch.objects.filter(kind='auto', undone=False, note=NOTE,
                             points__timestamp__gte=since).update(undone=True)
    UserProfile.objects.update(gapfill_scan_last_id=None)


def backward(apps, schema_editor):
    EditBatch = apps.get_model('tracker', 'EditBatch')
    InferredLocation = apps.get_model('tracker', 'InferredLocation')
    # Drop what the new filler wrote (it sets a speed), then restore the old.
    new = EditBatch.objects.filter(kind='auto', undone=False,
                                   points__speed__isnull=False).distinct()
    InferredLocation.objects.filter(batch__in=new).delete()
    new.delete()
    EditBatch.objects.filter(kind='auto', undone=True, note=NOTE).update(undone=False)


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0131_inferredlocation_speed'),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
