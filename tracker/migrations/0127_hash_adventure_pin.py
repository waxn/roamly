"""Adventure PINs are stored hashed (make_password) instead of in plain text.

Widens access_pin to hold a hash and hashes every existing plain PIN. Values
already recognised as a Django hash are left alone, so running it twice (or
over rows a newer server already wrote) changes nothing.
"""
from django.contrib.auth.hashers import identify_hasher, make_password
from django.db import migrations, models


def hash_existing_pins(apps, schema_editor):
    Adventure = apps.get_model('tracker', 'Adventure')
    for adv in Adventure.objects.exclude(access_pin='').only('id', 'access_pin').iterator():
        try:
            identify_hasher(adv.access_pin)
            continue
        except ValueError:
            pass
        Adventure.objects.filter(pk=adv.pk).update(access_pin=make_password(adv.access_pin))


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0126_activity_edits'),
    ]

    operations = [
        migrations.AlterField(
            model_name='adventure',
            name='access_pin',
            field=models.CharField(blank=True, max_length=128),
        ),
        migrations.RunPython(hash_existing_pins, migrations.RunPython.noop),
    ]
