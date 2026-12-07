from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0127_hash_adventure_pin'),
    ]

    operations = [
        migrations.AddField(
            model_name='backupconfig',
            name='consecutive_failures',
            field=models.IntegerField(default=0),
        ),
    ]
