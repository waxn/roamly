"""The trip blog's shared doc: one page the members edit and viewers read."""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0132_refill_auto_gaps'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='tripblog',
            name='doc',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='tripblog',
            name='doc_revision',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='tripblog',
            name='doc_updated_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='tripblog',
            name='doc_updated_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='+', to=settings.AUTH_USER_MODEL),
        ),
    ]
