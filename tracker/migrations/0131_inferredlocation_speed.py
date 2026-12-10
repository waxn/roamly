from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0130_askproposal_trip_add'),
    ]

    operations = [
        migrations.AddField(
            model_name='inferredlocation',
            name='speed',
            field=models.FloatField(blank=True, null=True),
        ),
    ]
