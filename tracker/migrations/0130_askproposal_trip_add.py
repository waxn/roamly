from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0129_web_search'),
    ]

    operations = [
        migrations.AlterField(
            model_name='askproposal',
            name='kind',
            field=models.CharField(choices=[('flight_add', 'Add flight'), ('flight_update', 'Edit flight'), ('journal', 'Journal entry'), ('place_add', 'Add place'), ('trip_add', 'Plan trip')], max_length=16),
        ),
    ]
