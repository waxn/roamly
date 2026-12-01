from django.db import migrations, models


class Migration(migrations.Migration):
    """Which transport classifier wrote a user's labels, so the nightly pass can
    relabel history once when the rules change (flights now need evidence, not a
    speed). 0 = written by the original speed-only rules."""

    dependencies = [('tracker', '0121_distance_unit_unset_default')]

    operations = [
        migrations.AddField(
            model_name='userprofile',
            name='transport_labels_version',
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]
