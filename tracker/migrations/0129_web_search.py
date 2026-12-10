from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0128_backupconfig_consecutive_failures'),
    ]

    operations = [
        migrations.AddField(
            model_name='siteconfig',
            name='web_search_provider',
            field=models.CharField(blank=True, choices=[('', 'Off'), ('searxng', 'SearXNG'), ('brave', 'Brave Search'), ('tavily', 'Tavily')], default='', max_length=12),
        ),
        migrations.AddField(
            model_name='siteconfig',
            name='web_search_url',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
        migrations.AddField(
            model_name='siteconfig',
            name='web_search_key',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='userprofile',
            name='ai_allow_web',
            field=models.BooleanField(default=False),
        ),
    ]
