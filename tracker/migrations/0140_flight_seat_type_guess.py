"""Fill in window / middle / aisle for flights already in the log.

New saves guess it in `_apply_flight`; this does the same once for the
flights logged before that, and only where the seat type is blank.
"""
from django.db import migrations


def guess(apps, schema_editor):
    from tracker.seat_layout import seat_type
    Flight = apps.get_model('tracker', 'Flight')
    batch = []
    for f in Flight.objects.filter(seat_type='').exclude(seat='').exclude(aircraft_model='').iterator():
        st = seat_type(f.seat, f.aircraft_model, f.seat_class)
        if st:
            f.seat_type = st
            batch.append(f)
        if len(batch) >= 500:
            Flight.objects.bulk_update(batch, ['seat_type'])
            batch = []
    if batch:
        Flight.objects.bulk_update(batch, ['seat_type'])


class Migration(migrations.Migration):

    dependencies = [('tracker', '0139_activityshare')]

    operations = [migrations.RunPython(guess, migrations.RunPython.noop)]
