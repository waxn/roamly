from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0140_flight_seat_type_guess'),
    ]

    operations = [
        migrations.AddField(
            model_name='userprofile',
            name='fill_missed_fixes',
            field=models.BooleanField(default=False),
        ),
    ]
