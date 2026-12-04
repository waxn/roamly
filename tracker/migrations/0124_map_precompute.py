import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


# Marks a Location the precompute already covered (id <= the user's watermark)
# as dirty whenever it is deleted, moved, re-timed, moved to another device,
# has its speed change, or gains/loses the `plane` label (flown points are left
# out of the heatmap) — and when a row is inserted under an id at or below the
# watermark (a restore or HA failback that keeps ids). New pushes get fresh ids
# above the watermark, so the common path does one cheap lookup and returns.
TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION tracker_map_dirty() RETURNS trigger AS $$
DECLARE
    uid integer;
    wm bigint;
BEGIN
    IF TG_OP IN ('DELETE', 'UPDATE') THEN
        SELECT d.user_id INTO uid FROM tracker_device d WHERE d.id = OLD.device_id;
        IF uid IS NOT NULL THEN
            SELECT s.watermark_id INTO wm FROM tracker_mapprecomputestate s WHERE s.user_id = uid;
            IF wm IS NOT NULL AND OLD.id <= wm THEN
                INSERT INTO tracker_mapdirtypoint (user_id, device_id, latitude, longitude, "timestamp", sign, plane)
                VALUES (uid, OLD.device_id, OLD.latitude, OLD.longitude, OLD."timestamp", -1,
                        COALESCE(OLD.transport_mode = 'plane', false));
            END IF;
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT d.user_id INTO uid FROM tracker_device d WHERE d.id = NEW.device_id;
        IF uid IS NOT NULL THEN
            SELECT s.watermark_id INTO wm FROM tracker_mapprecomputestate s WHERE s.user_id = uid;
            IF wm IS NOT NULL AND NEW.id <= wm THEN
                INSERT INTO tracker_mapdirtypoint (user_id, device_id, latitude, longitude, "timestamp", sign, plane)
                VALUES (uid, NEW.device_id, NEW.latitude, NEW.longitude, NEW."timestamp", 1,
                        COALESCE(NEW.transport_mode = 'plane', false));
            END IF;
        END IF;
    END IF;
    RETURN NULL;
END
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS tracker_location_map_dirty_del ON tracker_location;
CREATE TRIGGER tracker_location_map_dirty_del
    AFTER DELETE ON tracker_location
    FOR EACH ROW EXECUTE FUNCTION tracker_map_dirty();

DROP TRIGGER IF EXISTS tracker_location_map_dirty_ins ON tracker_location;
CREATE TRIGGER tracker_location_map_dirty_ins
    AFTER INSERT ON tracker_location
    FOR EACH ROW EXECUTE FUNCTION tracker_map_dirty();

DROP TRIGGER IF EXISTS tracker_location_map_dirty_upd ON tracker_location;
CREATE TRIGGER tracker_location_map_dirty_upd
    AFTER UPDATE ON tracker_location
    FOR EACH ROW
    WHEN (OLD.latitude IS DISTINCT FROM NEW.latitude
          OR OLD.longitude IS DISTINCT FROM NEW.longitude
          OR OLD."timestamp" IS DISTINCT FROM NEW."timestamp"
          OR OLD.device_id IS DISTINCT FROM NEW.device_id
          OR OLD.speed IS DISTINCT FROM NEW.speed
          OR (OLD.transport_mode = 'plane') IS DISTINCT FROM (NEW.transport_mode = 'plane'))
    EXECUTE FUNCTION tracker_map_dirty();
"""

DROP_SQL = """
DROP TRIGGER IF EXISTS tracker_location_map_dirty_del ON tracker_location;
DROP TRIGGER IF EXISTS tracker_location_map_dirty_ins ON tracker_location;
DROP TRIGGER IF EXISTS tracker_location_map_dirty_upd ON tracker_location;
DROP FUNCTION IF EXISTS tracker_map_dirty();
"""


def _create_trigger(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(TRIGGER_SQL)


def _drop_trigger(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(DROP_SQL)


class Migration(migrations.Migration):
    """Nightly all-time map precompute (tracker/map_precompute.py).

    MapPrecomputeState, HeatmapCell and TrackChunk are derived data rebuilt
    from Location, so no backup builder reads them and the backup version is
    unchanged. MapDirtyPoint is filled by a PostgreSQL trigger on
    tracker_location; on SQLite there is no trigger and no precompute (the map
    keeps its live path there).
    """

    dependencies = [
        ('tracker', '0123_water'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='MapPrecomputeState',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('watermark_id', models.BigIntegerField(default=0)),
                ('version', models.PositiveSmallIntegerField(default=0)),
                ('status', models.CharField(default='idle', max_length=12)),
                ('error', models.TextField(blank=True, default='')),
                ('computed_at', models.DateTimeField(blank=True, null=True)),
                ('last_full_at', models.DateTimeField(blank=True, null=True)),
                ('last_mode', models.CharField(blank=True, default='', max_length=12)),
                ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='map_precompute', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name='HeatmapCell',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('gy', models.IntegerField()),
                ('gx', models.IntegerField()),
                ('n', models.IntegerField(default=0)),
                ('device', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, related_name='+', to='tracker.device')),
                ('user', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('user', 'device', 'gy', 'gx'), name='heatmapcell_uniq')],
            },
        ),
        migrations.CreateModel(
            name='TrackChunk',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('month', models.DateField()),
                ('payload', models.BinaryField(default=b'')),
                ('point_count', models.IntegerField(default=0)),
                ('kept_count', models.IntegerField(default=0)),
                ('tail_state', models.JSONField(blank=True, default=dict)),
                ('last_point', models.JSONField(blank=True, default=list)),
                ('device', models.ForeignKey(db_index=False, on_delete=django.db.models.deletion.CASCADE, related_name='+', to='tracker.device')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('device', 'month'), name='trackchunk_uniq')],
            },
        ),
        migrations.CreateModel(
            name='MapDirtyPoint',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('user_id', models.IntegerField(db_index=True)),
                ('device_id', models.IntegerField()),
                ('latitude', models.FloatField(null=True)),
                ('longitude', models.FloatField(null=True)),
                ('timestamp', models.DateTimeField()),
                ('sign', models.SmallIntegerField(default=1)),
                ('plane', models.BooleanField(default=False)),
            ],
        ),
        migrations.RunPython(_create_trigger, _drop_trigger),
    ]
