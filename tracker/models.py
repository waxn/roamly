import secrets
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.contrib.auth.models import User
from django.utils import timezone

# Check if PostGIS is available
HAS_POSTGIS = 'postgis' in settings.DATABASES.get('default', {}).get('ENGINE', '')

if HAS_POSTGIS:
    from django.contrib.gis.db import models as gis_models
    from django.contrib.gis.geos import Point
    from django.contrib.postgres.fields import ArrayField
    from django.contrib.postgres.indexes import GistIndex
else:
    gis_models = None
    GistIndex = None
    ArrayField = None
    Point = None


class APIKey(models.Model):
    """API key for authenticating location pushes from mobile devices."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='api_keys')
    key = models.CharField(max_length=64, unique=True, db_index=True)
    name = models.CharField(max_length=100, help_text="Device name, e.g., 'iPhone'")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        if not self.key:
            self.key = secrets.token_hex(32)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.user.username})"


class Device(models.Model):
    """Represents a tracked device (phone, tablet, etc.)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='devices')
    device_id = models.CharField(max_length=100)
    name = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'device_id']

    def __str__(self):
        return self.name or self.device_id


if HAS_POSTGIS and gis_models:
    class Location(gis_models.Model):
        """Location data point with PostGIS spatial indexing."""
        device = gis_models.ForeignKey(Device, on_delete=models.CASCADE, related_name='locations')
        latitude = gis_models.FloatField()
        longitude = gis_models.FloatField()
        location = gis_models.PointField(geography=True, null=True, blank=True, srid=4326)
        altitude = gis_models.FloatField(null=True, blank=True)
        accuracy = gis_models.FloatField(null=True, blank=True)
        speed = gis_models.FloatField(null=True, blank=True)
        battery = gis_models.FloatField(null=True, blank=True)
        timestamp = gis_models.DateTimeField()
        created_at = gis_models.DateTimeField(auto_now_add=True)
        city = gis_models.CharField(max_length=200, blank=True)
        state = gis_models.CharField(max_length=200, blank=True)
        country = gis_models.CharField(max_length=100, blank=True)
        country_code = gis_models.CharField(max_length=3, blank=True)
        place_name = gis_models.CharField(max_length=300, blank=True)
        processed_for_visits = gis_models.BooleanField(default=False)
        # Nearest named POI to this point, populated by the "Match POIs" job.
        poi = gis_models.ForeignKey('POI', on_delete=gis_models.SET_NULL, null=True, blank=True, related_name='located_points')
        # Quality review: '' = normal, 'suspect' = auto-flagged, 'ok' = user-accepted.
        flag = gis_models.CharField(max_length=10, blank=True, default='', db_index=True)
        flag_reason = gis_models.CharField(max_length=100, blank=True, default='')
        # How the user was moving, populated by the "Detect transport modes" job.
        # '' = unclassified. See tracker/transport_tasks.py for the codes.
        transport_mode = gis_models.CharField(max_length=10, blank=True, default='', db_index=True)

        class Meta:
            ordering = ['-timestamp']
            indexes = [
                models.Index(fields=['device', '-timestamp'], name='tracker_loc_device__idx'),
                models.Index(fields=['city'], name='tracker_loc_city_idx'),
                models.Index(fields=['country'], name='tracker_loc_country_idx'),
                models.Index(fields=['state'], name='tracker_loc_state_idx'),
                models.Index(fields=['country_code'], name='tracker_loc_ccode_idx'),
                models.Index(fields=['speed'], name='tracker_loc_speed_idx'),
                models.Index(fields=['battery'], name='tracker_loc_battery_idx'),
                models.Index(fields=['timestamp'], name='tracker_loc_timesta_idx'),
                # ASC companion to tracker_loc_device__idx. A btree on
                # ('device', '-timestamp') can be read forward as
                # (device ASC, ts DESC) or backward as (device DESC, ts ASC) —
                # neither of which is the (device ASC, ts ASC) that track_api,
                # trip_lines_api, _compute_distance_from_qs,
                # _flag_suspicious_locations (nightly, per user) and
                # _journal_day_track all order by. Without this, Postgres sorts
                # the whole filtered set before yielding a row.
                # road_download_tasks documents this exact trap and works around
                # it by looping per device; the views never did.
                models.Index(fields=['device', 'timestamp'], name='tracker_loc_dev_ts_idx'),
                # Partial index over the visit-worker backlog only.
                # processed_for_visits had no index at all, so each 5000-row
                # chunk walked the device's history filtering, and the next
                # chunk started from the same place — O(n^2) over a full
                # history. Partial, so it holds only the unprocessed tail and
                # shrinks to nothing once the worker catches up.
                models.Index(fields=['device', 'timestamp'],
                             condition=Q(processed_for_visits=False),
                             name='tracker_loc_unproc_idx'),
                GistIndex(fields=['location'], name='tracker_loc_location_gist'),
            ]
            unique_together = ['device', 'latitude', 'longitude', 'timestamp']

        def save(self, *args, **kwargs):
            if self.latitude is not None and self.longitude is not None:
                self.location = Point(self.longitude, self.latitude, srid=4326)
            super().save(*args, **kwargs)

        def __str__(self):
            return f"{self.device} @ {self.timestamp}"
else:
    class Location(models.Model):
        """Location data point (SQLite fallback)."""
        device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='locations')
        latitude = models.FloatField()
        longitude = models.FloatField()
        altitude = models.FloatField(null=True, blank=True)
        accuracy = models.FloatField(null=True, blank=True)
        speed = models.FloatField(null=True, blank=True)
        battery = models.FloatField(null=True, blank=True)
        timestamp = models.DateTimeField()
        created_at = models.DateTimeField(auto_now_add=True)
        city = models.CharField(max_length=200, blank=True)
        state = models.CharField(max_length=200, blank=True)
        country = models.CharField(max_length=100, blank=True)
        country_code = models.CharField(max_length=3, blank=True)
        place_name = models.CharField(max_length=300, blank=True)
        processed_for_visits = models.BooleanField(default=False)
        # Nearest named POI to this point, populated by the "Match POIs" job.
        poi = models.ForeignKey('POI', on_delete=models.SET_NULL, null=True, blank=True, related_name='located_points')
        # Quality review: '' = normal, 'suspect' = auto-flagged, 'ok' = user-accepted.
        flag = models.CharField(max_length=10, blank=True, default='', db_index=True)
        flag_reason = models.CharField(max_length=100, blank=True, default='')
        # How the user was moving, populated by the "Detect transport modes" job.
        # '' = unclassified. See tracker/transport_tasks.py for the codes.
        transport_mode = models.CharField(max_length=10, blank=True, default='', db_index=True)

        class Meta:
            ordering = ['-timestamp']
            indexes = [
                models.Index(fields=['device', '-timestamp'], name='tracker_loc_device__idx'),
                models.Index(fields=['city'], name='tracker_loc_city_idx'),
                models.Index(fields=['country'], name='tracker_loc_country_idx'),
                models.Index(fields=['state'], name='tracker_loc_state_idx'),
                models.Index(fields=['country_code'], name='tracker_loc_ccode_idx'),
                models.Index(fields=['speed'], name='tracker_loc_speed_idx'),
                models.Index(fields=['battery'], name='tracker_loc_battery_idx'),
                models.Index(fields=['timestamp'], name='tracker_loc_timesta_idx'),
                # ASC companion to tracker_loc_device__idx. A btree on
                # ('device', '-timestamp') can be read forward as
                # (device ASC, ts DESC) or backward as (device DESC, ts ASC) —
                # neither of which is the (device ASC, ts ASC) that track_api,
                # trip_lines_api, _compute_distance_from_qs,
                # _flag_suspicious_locations (nightly, per user) and
                # _journal_day_track all order by. Without this, Postgres sorts
                # the whole filtered set before yielding a row.
                # road_download_tasks documents this exact trap and works around
                # it by looping per device; the views never did.
                models.Index(fields=['device', 'timestamp'], name='tracker_loc_dev_ts_idx'),
                # Partial index over the visit-worker backlog only.
                # processed_for_visits had no index at all, so each 5000-row
                # chunk walked the device's history filtering, and the next
                # chunk started from the same place — O(n^2) over a full
                # history. Partial, so it holds only the unprocessed tail and
                # shrinks to nothing once the worker catches up.
                models.Index(fields=['device', 'timestamp'],
                             condition=Q(processed_for_visits=False),
                             name='tracker_loc_unproc_idx'),
            ]
            unique_together = ['device', 'latitude', 'longitude', 'timestamp']

        def __str__(self):
            return f"{self.device} @ {self.timestamp}"


# Administrative boundary polygons for offline point-in-polygon reverse geocoding
# (US Census TIGER places + county subdivisions). Loaded by the import_boundaries
# management command. Lets a tracked point resolve to the town that actually
# CONTAINS it — e.g. Waldo, not the nearest bigger town a centroid lookup returns.
# PostGIS-only (PIP needs a spatial backend); the SQLite branch omits the geometry
# the same way the SQLite Location omits its PointField.
if HAS_POSTGIS and gis_models:
    class Boundary(gis_models.Model):
        name = gis_models.CharField(max_length=200, db_index=True)
        state = gis_models.CharField(max_length=100, blank=True)
        country_code = gis_models.CharField(max_length=3, default='US')
        kind = gis_models.CharField(max_length=20)  # 'place' | 'cousub'
        geom = gis_models.MultiPolygonField(srid=4326)

        class Meta:
            indexes = [
                models.Index(fields=['kind'], name='tracker_boundary_kind_idx'),
                # Spatial index is essential: every reverse-geocode does a
                # `geom__contains=point` lookup. Without a GiST index that's a
                # sequential scan running ST_Contains against every polygon in
                # the table — and because tracking pushes a point continuously,
                # the background geocoder runs that full-table scan around the
                # clock, pinning DB CPU. With the index it's an index probe.
                GistIndex(fields=['geom'], name='tracker_boundary_geom_gist'),
            ]

        def __str__(self):
            return f"{self.name}, {self.state} ({self.kind})"
else:
    class Boundary(models.Model):
        name = models.CharField(max_length=200, db_index=True)
        state = models.CharField(max_length=100, blank=True)
        country_code = models.CharField(max_length=3, default='US')
        kind = models.CharField(max_length=20)

        class Meta:
            indexes = [models.Index(fields=['kind'], name='tracker_boundary_kind_idx')]

        def __str__(self):
            return f"{self.name}, {self.state} ({self.kind})"


if HAS_POSTGIS and gis_models:
    class Visit(gis_models.Model):
        """Precomputed stay at a specific location."""
        device = gis_models.ForeignKey(Device, on_delete=gis_models.CASCADE, related_name='visits')
        start_time = gis_models.DateTimeField()
        end_time = gis_models.DateTimeField()
        latitude = gis_models.FloatField()
        longitude = gis_models.FloatField()
        location = gis_models.PointField(geography=True, null=True, blank=True, srid=4326)
        poi = gis_models.ForeignKey('POI', on_delete=gis_models.SET_NULL, null=True, blank=True, related_name='visits')
        point_count = gis_models.IntegerField(default=0)
        
        city = gis_models.CharField(max_length=200, blank=True)
        state = gis_models.CharField(max_length=200, blank=True)
        country = gis_models.CharField(max_length=100, blank=True)
        country_code = gis_models.CharField(max_length=3, blank=True)
        place_name = gis_models.CharField(max_length=300, blank=True)

        class Meta:
            ordering = ['-start_time']
            indexes = [
                gis_models.Index(fields=['device', '-start_time'], name='tracker_vis_device__idx'),
                gis_models.Index(fields=['city'], name='tracker_vis_city_idx'),
                gis_models.Index(fields=['poi'], name='tracker_vis_poi_idx'),
                GistIndex(fields=['location'], name='tracker_vis_location_gist'),
            ]

        def save(self, *args, **kwargs):
            if self.latitude is not None and self.longitude is not None:
                self.location = Point(self.longitude, self.latitude, srid=4326)
            super().save(*args, **kwargs)

        def __str__(self):
            return f"{self.device} Visit at {self.start_time}"

else:
    class Visit(models.Model):
        """Precomputed stay at a specific location (SQLite fallback)."""
        device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='visits')
        start_time = models.DateTimeField()
        end_time = models.DateTimeField()
        latitude = models.FloatField()
        longitude = models.FloatField()
        poi = models.ForeignKey('POI', on_delete=models.SET_NULL, null=True, blank=True, related_name='visits')
        point_count = models.IntegerField(default=0)

        city = models.CharField(max_length=200, blank=True)
        state = models.CharField(max_length=200, blank=True)
        country = models.CharField(max_length=100, blank=True)
        country_code = models.CharField(max_length=3, blank=True)
        place_name = models.CharField(max_length=300, blank=True)

        class Meta:
            ordering = ['-start_time']
            indexes = [
                models.Index(fields=['device', '-start_time'], name='tracker_vis_device__idx'),
                models.Index(fields=['city'], name='tracker_vis_city_idx'),
                models.Index(fields=['poi'], name='tracker_vis_poi_idx'),
            ]

        def __str__(self):
            return f"{self.device} Visit at {self.start_time}"


class VisitJob(models.Model):
    """Persistent state for background visit computation tasks."""
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='visit_job')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)
    total = models.IntegerField(default=0)
    visits_added = models.IntegerField(default=0)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Visit Computation {self.user.username}: {self.processed}/{self.total}"




class Adventure(models.Model):
    """Named adventure or journey with date range."""
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='adventures')
    creator = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_adventures')
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    subtitle = models.CharField(max_length=400, blank=True)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    public_slug = models.SlugField(max_length=64, unique=True, null=True, blank=True)
    # make_password() hash of the public-page PIN, or blank for none (never
    # the PIN itself: see _set_adventure_pin in views.py).
    access_pin = models.CharField(max_length=128, blank=True)
    # Open-join invite token — anyone with the link can log in / sign up and be
    # added as a member. Distinct from public_slug (read-only page) + access_pin.
    invite_token = models.CharField(max_length=32, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    cover_image = models.ImageField(upload_to='adventures/covers/', null=True, blank=True)
    cover_image_thumbnail = models.ImageField(upload_to='adventures/covers/thumbs/', null=True, blank=True)
    body = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['-start_time']

    @property
    def locations(self):
        return Location.objects.filter(
            device=self.device,
            timestamp__gte=self.start_time,
            timestamp__lte=self.end_time
        ).order_by('timestamp')

    def __str__(self):
        return self.name


class GeocodingJob(models.Model):
    """Persistent state for background geocoding tasks."""
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='geocoding_job')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)
    errors = models.IntegerField(default=0)
    total = models.IntegerField(default=0)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # When the last run finished. `updated_at` is auto_now, so it moves on every
    # progress write and can't answer "when were we last up to date?" — which is
    # exactly what an incremental re-run measures its window back from.
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Geocoding {self.user.username}: {self.processed}/{self.total}"


class POI(models.Model):
    """Locally cached point of interest from OpenStreetMap."""
    name = models.CharField(max_length=300, db_index=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    category = models.CharField(max_length=100, blank=True)  # shop, amenity, aeroway, etc.
    address = models.CharField(max_length=500, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['latitude', 'longitude'], name='tracker_poi_latitud_idx'),
        ]
        # Prevent exact duplicates
        unique_together = ['name', 'latitude', 'longitude']

    def __str__(self):
        return self.name


class POIDownloadJob(models.Model):
    """Persistent state for the background POI download task.

    Singleton (pk=1), like SiteConfig — POI is instance-wide reference data
    (no user FK), so the job that populates it is now an admin-only,
    instance-wide operation rather than one row per user. Was a per-user
    OneToOneField(User) row before this; the migration that changed it also
    drops any pre-existing per-user rows, since job *status* has no value
    worth preserving across the shape change.
    """
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)
    total = models.IntegerField(default=0)
    pois_added = models.IntegerField(default=0)
    # Cities Overpass would not return after retries — same "surfaced rather
    # than silently empty" reasoning as RoadDownloadJob.failed.
    failed = models.IntegerField(default=0)
    # What the most recent Overpass failure of this run actually was, so the UI
    # can say something better than a bare count. "could not reach Overpass for
    # any area" with no further detail is what made a slow mirror
    # indistinguishable from an offline server. `last_error_kind` is
    # tracker/overpass.py's classification: 'http' / 'timeout' / 'unreachable'.
    last_error = models.CharField(max_length=300, blank=True, default='')
    last_error_kind = models.CharField(max_length=16, blank=True, default='')
    last_error_endpoint = models.CharField(max_length=300, blank=True, default='')
    worker_token = models.CharField(max_length=32, blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f"POI Download: {self.processed}/{self.total}"


class DownloadedRegion(models.Model):
    """A chunk of the world already queried from Overpass for a given download
    kind, so a re-run — the manual admin-panel button or the auto-download
    sweep (see auto_download_tasks.py) — only asks about growth since the
    last run instead of re-downloading full history every time.

    `key` is a "gy,gx" grid-cell coordinate (road_download_tasks.CELL_DEG)
    for kind='road'/'subway' — both share the same cell grid
    (road_download_tasks._visited_cells) but are tracked independently,
    since a cell can have roads downloaded without subway or vice versa —
    or "city|state" for kind='poi', which selects by city centroid rather
    than grid cell (see poi_tasks.py).

    Instance-wide reference data, like the tables it tracks coverage for
    (no user FK) ⇒ excluded from backups.
    """
    # 'boundary' keys are ISO3 country codes: a country whose geoBoundaries
    # ADM1-3 polygons were fetched (boundary_download_tasks.py). 'water' keys are
    # "gy,gx" grid cells, like road/subway (water_download_tasks.py).
    KIND_CHOICES = [('road', 'Road'), ('subway', 'Subway'), ('poi', 'POI'), ('boundary', 'Boundary'),
                    ('water', 'Water')]
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    key = models.CharField(max_length=200)

    class Meta:
        unique_together = [('kind', 'key')]
        # Deliberately unnamed: migration 0068's hardcoded index name
        # ('tracker_downloadedregion_kind_idx') is 34 chars, over Django's
        # 30-char cap for an explicit name (models.E034) -- fine as an
        # already-applied Postgres identifier (no such limit there), but not
        # something Meta.indexes can declare verbatim. Leaving this unnamed
        # lets Django auto-generate a compliant name for its own checks
        # without touching the already-applied database index.
        indexes = [models.Index(fields=['kind'])]

    def __str__(self):
        return f"{self.kind}:{self.key}"


class POIMatchJob(models.Model):
    """Persistent state for the background 'match nearest POI to each point' task."""
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='poi_match_job')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)
    total = models.IntegerField(default=0)
    matched = models.IntegerField(default=0)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # See GeocodingJob.completed_at. `covered_from` is the earliest instant this
    # job's labels are known to cover; NULL means it has never run over the whole
    # history, so an incremental re-run must fall back to a full pass.
    completed_at = models.DateTimeField(null=True, blank=True)
    covered_from = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"POI Match {self.user.username}: {self.processed}/{self.total}"


class TransportJob(models.Model):
    """Persistent state for the background transport-mode detection task."""
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='transport_job')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)
    total = models.IntegerField(default=0)
    classified = models.IntegerField(default=0)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # See POIMatchJob — same pair, same meaning.
    completed_at = models.DateTimeField(null=True, blank=True)
    covered_from = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Transport Detection {self.user.username}: {self.processed}/{self.total}"


# ---------------------------------------------------------------------------
# Road geometry — the prerequisite for snap-to-road and gap routing.
#
# Nothing else in the app stores line geometry (POI rows are bare centroids,
# Boundary is polygons), so this is the only routable road data available to
# the "local" provider in tracker/roads.py. PostGIS-only: snapping is a KNN
# `<->` probe against a GiST index and routing needs real line geometry, so the
# SQLite branch omits the table's geometry exactly like Location omits its
# PointField, and the local provider reports itself unavailable there.
#
# This is the heaviest table in the app, so the importer keeps it as small as
# it can: only drivable highway classes (no service roads, footways or paths),
# geometry simplified to ~2m on import (invisible against a 30m snap
# tolerance), node ids in a bigint array rather than JSON, and download areas
# derived from where the user actually has fixes rather than a blanket disc
# around each city.
# ---------------------------------------------------------------------------
if HAS_POSTGIS and gis_models:
    class RoadSegment(gis_models.Model):
        # OSM way id. Unique so repeated/overlapping downloads dedupe via
        # bulk_create(ignore_conflicts=True) instead of multiplying storage.
        way_id = gis_models.BigIntegerField(unique=True)
        name = gis_models.CharField(max_length=200, blank=True)
        highway = gis_models.CharField(max_length=32, db_index=True)
        oneway = gis_models.BooleanField(default=False)
        # Ordered OSM node ids. This is what makes the table routable: a node id
        # appearing in two ways is an intersection, so the routing graph can be
        # rebuilt from the rows alone without a second Overpass round-trip.
        # A bigint[] costs ~8 bytes/element against JSONB's ~10 plus heavier
        # per-row overhead — worth it on a table this size.
        node_ids = ArrayField(gis_models.BigIntegerField(), default=list, blank=True)
        geom = gis_models.LineStringField(srid=4326)

        class Meta:
            indexes = [
                # Load-bearing for both features: snapping is a KNN `geom <-> pt`
                # probe per point and routing pulls every way in a bbox. Without
                # the spatial index both degrade to sequential scans over what is
                # the largest table in the database.
                GistIndex(fields=['geom'], name='tracker_road_geom_gist'),
            ]

        def __str__(self):
            return f"{self.name or self.highway} ({self.way_id})"
else:
    class RoadSegment(models.Model):
        """SQLite fallback — no geometry, so the local road provider is unavailable."""
        way_id = models.BigIntegerField(unique=True)
        name = models.CharField(max_length=200, blank=True)
        highway = models.CharField(max_length=32, db_index=True)
        oneway = models.BooleanField(default=False)

        def __str__(self):
            return f"{self.name or self.highway} ({self.way_id})"


# ---------------------------------------------------------------------------
# Subway/metro geometry — a second, much smaller reference table modelled on
# RoadSegment. Downloaded by rail_download_tasks and routed over by rails.py to
# reconstruct the underground stretches GPS never recorded. Subway only
# (railway=subway); RailStation carries the interchange nodes the router stitches
# lines together at, so a ride crossing a transfer still routes end to end.
# ---------------------------------------------------------------------------
if HAS_POSTGIS and gis_models:
    class RailSegment(gis_models.Model):
        # OSM way id, unique so overlapping downloads dedupe via
        # bulk_create(ignore_conflicts=True), exactly like RoadSegment.
        way_id = gis_models.BigIntegerField(unique=True)
        name = gis_models.CharField(max_length=200, blank=True)
        # railway=subway today; kept as a column so the family could widen later
        # without a migration.
        railway = gis_models.CharField(max_length=32, db_index=True)
        geom = gis_models.LineStringField(srid=4326)

        class Meta:
            indexes = [
                GistIndex(fields=['geom'], name='tracker_rail_geom_gist'),
            ]

        def __str__(self):
            return f"{self.name or self.railway} ({self.way_id})"

    class RailStation(gis_models.Model):
        # OSM node id (a station/stop node). Unique so downloads dedupe.
        node_id = gis_models.BigIntegerField(unique=True)
        name = gis_models.CharField(max_length=200, blank=True)
        geom = gis_models.PointField(srid=4326)

        class Meta:
            indexes = [
                GistIndex(fields=['geom'], name='tracker_railstn_geom_gist'),
            ]

        def __str__(self):
            return f"{self.name or 'station'} ({self.node_id})"

    class WaterFeature(gis_models.Model):
        """Water the transport classifier checks a boat journey against.

        One table, three kinds, because the question is one question ("was this
        point on the water?") and each kind answers it differently:

        * ``water``  — a lake, reservoir or river mapped as an *area* (closed
          way, ``natural=water`` / ``waterway=riverbank``): inside it means
          afloat. Ponds under ~200 m across are never stored.
        * ``coast``  — ``natural=coastline``. OSM has no sea polygon; the sea is
          whatever lies to the *right* of a coastline way (land on the left, by
          mapping convention), so the stored node order is load-bearing.
        * ``ferry``  — a ``route=ferry`` line: on it, you are on a boat.

        A multipolygon lake (a relation) is not stored: the Great Lakes' member
        geometry would be enormous. ``ref`` is ``w<id>`` / ``r<id>`` because way
        and relation ids share a number space. Instance-wide reference data,
        like ``RoadSegment`` (no user FK) ⇒ excluded from backups.
        """
        ref = gis_models.CharField(max_length=24, unique=True)
        kind = gis_models.CharField(max_length=8, db_index=True)
        name = gis_models.CharField(max_length=200, blank=True)
        geom = gis_models.GeometryField(srid=4326)

        class Meta:
            indexes = [
                GistIndex(fields=['geom'], name='tracker_water_geom_gist'),
            ]

        def __str__(self):
            return f"{self.name or self.kind} ({self.ref})"
else:
    class RailSegment(models.Model):
        """SQLite fallback — no geometry, so subway routing is unavailable."""
        way_id = models.BigIntegerField(unique=True)
        name = models.CharField(max_length=200, blank=True)
        railway = models.CharField(max_length=32, db_index=True)

        def __str__(self):
            return f"{self.name or self.railway} ({self.way_id})"

    class RailStation(models.Model):
        """SQLite fallback — no geometry."""
        node_id = models.BigIntegerField(unique=True)
        name = models.CharField(max_length=200, blank=True)

        def __str__(self):
            return f"{self.name or 'station'} ({self.node_id})"

    class WaterFeature(models.Model):
        """SQLite fallback — no geometry, so boat detection is unavailable."""
        ref = models.CharField(max_length=24, unique=True)
        kind = models.CharField(max_length=8, db_index=True)
        name = models.CharField(max_length=200, blank=True)

        def __str__(self):
            return f"{self.name or self.kind} ({self.ref})"


SUBWAY_AVAILABLE_CACHE_KEY = 'subway_available'


def _subway_data_available():
    """Whether subway routing can be used at all: PostGIS + at least one way.

    Cached like _local_roads_available — the diagnostics gap endpoint and the
    settings page both consult it, and an EXISTS per request is avoidable. The
    rail importer and the delete endpoint bust this key.
    """
    if not HAS_POSTGIS:
        return False
    from django.core.cache import cache
    available = cache.get(SUBWAY_AVAILABLE_CACHE_KEY)
    if available is None:
        try:
            available = RailSegment.objects.exists()
        except Exception:
            available = False
        cache.set(SUBWAY_AVAILABLE_CACHE_KEY, available, 300)
    return bool(available)


ROADS_AVAILABLE_CACHE_KEY = 'roads_available'
# Changes whenever the stored road network does (a download finishes, roads are
# deleted). Part of the Trip Lines run-cache key, so lines matched against the
# old roads aren't served after the roads change.
ROAD_DATA_GEN_CACHE_KEY = 'road_data_gen'


def road_data_gen():
    from django.core.cache import cache
    return cache.get(ROAD_DATA_GEN_CACHE_KEY) or 0


def bump_road_data_gen():
    import time
    from django.core.cache import cache
    cache.set(ROAD_DATA_GEN_CACHE_KEY, int(time.time() * 1000), None)


def _local_roads_available():
    """Whether the local road provider can be used at all.

    Needs a spatial backend *and* at least one downloaded way. Cached because
    `road_provider_resolved` is read per-request by the context processor, and
    an `EXISTS` against the largest table in the database is not something to do
    on every page render. The road importer busts this key when it finishes.
    """
    if not HAS_POSTGIS:
        return False
    from django.core.cache import cache
    available = cache.get(ROADS_AVAILABLE_CACHE_KEY)
    if available is None:
        try:
            available = RoadSegment.objects.exists()
        except Exception:
            available = False
        cache.set(ROADS_AVAILABLE_CACHE_KEY, available, 300)
    return bool(available)


class RoadDownloadJob(models.Model):
    """Persistent state for the background OSM road download task.

    Singleton (pk=1), like SiteConfig — RoadSegment is instance-wide
    reference data (no user FK), and the download area now covers every
    user's combined travel history, so the job tracking it is an admin-only,
    instance-wide operation rather than one row per user. Was a per-user
    OneToOneField(User) row before this; the migration that changed it also
    drops any pre-existing per-user rows, since job *status* has no value
    worth preserving across the shape change.
    """
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)   # areas downloaded
    total = models.IntegerField(default=0)       # areas queued
    ways = models.IntegerField(default=0)        # road segments stored this run
    # Areas Overpass would not return after retries. Surfaced in the UI because a
    # silent failure leaves a corridor with no roads, which looks identical to
    # snapping simply not working.
    failed = models.IntegerField(default=0)
    # What the most recent Overpass failure of this run actually was, so the UI
    # can say something better than a bare count. "could not reach Overpass for
    # any area" with no further detail is what made a slow mirror
    # indistinguishable from an offline server. `last_error_kind` is
    # tracker/overpass.py's classification: 'http' / 'timeout' / 'unreachable'.
    last_error = models.CharField(max_length=300, blank=True, default='')
    last_error_kind = models.CharField(max_length=16, blank=True, default='')
    last_error_endpoint = models.CharField(max_length=300, blank=True, default='')
    # Which worker owns this run. _running_threads is per-process, so with more
    # than one gunicorn worker the liveness check cannot see a thread running
    # elsewhere and would resurrect a second one — both then writing their own
    # progress counter over each other, which made the reported percentage climb
    # and then jump backwards. The token is the cross-process answer: a worker
    # exits as soon as the row stops naming it.
    worker_token = models.CharField(max_length=32, blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f"Road Download: {self.processed}/{self.total}"


class RailDownloadJob(models.Model):
    """Persistent state for the background OSM subway download task.

    A clone of RoadDownloadJob — same singleton (pk=1) shape, same
    worker-token ownership, same progress columns — with one extra counter
    for stations (RailStation rows added this run), since the subway
    download stores both track ways and station nodes.
    """
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)   # areas downloaded
    total = models.IntegerField(default=0)       # areas queued
    ways = models.IntegerField(default=0)        # rail segments stored this run
    stations = models.IntegerField(default=0)    # rail stations stored this run
    failed = models.IntegerField(default=0)
    # What the most recent Overpass failure of this run actually was, so the UI
    # can say something better than a bare count. "could not reach Overpass for
    # any area" with no further detail is what made a slow mirror
    # indistinguishable from an offline server. `last_error_kind` is
    # tracker/overpass.py's classification: 'http' / 'timeout' / 'unreachable'.
    last_error = models.CharField(max_length=300, blank=True, default='')
    last_error_kind = models.CharField(max_length=16, blank=True, default='')
    last_error_endpoint = models.CharField(max_length=300, blank=True, default='')
    worker_token = models.CharField(max_length=32, blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f"Subway Download: {self.processed}/{self.total}"


class WaterDownloadJob(models.Model):
    """Persistent state for the background OSM water download task.

    The same singleton (pk=1) shape as RoadDownloadJob / RailDownloadJob: worker
    token ownership, progress columns, and the last Overpass failure.
    """
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('stopped', 'Stopped'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='running')
    processed = models.IntegerField(default=0)   # areas downloaded
    total = models.IntegerField(default=0)       # areas queued
    features = models.IntegerField(default=0)    # WaterFeature rows stored this run
    failed = models.IntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True, default='')
    last_error_kind = models.CharField(max_length=16, blank=True, default='')
    last_error_endpoint = models.CharField(max_length=300, blank=True, default='')
    worker_token = models.CharField(max_length=32, blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f"Water Download: {self.processed}/{self.total}"


class EditBatch(models.Model):
    """One action taken in the map editor, so it can be undone as a unit.

    Replaces the old InferredGap, whose whole design — two anchor ids, a unique
    constraint on them, a 'dismissed' status — existed to make *automatic*
    re-detection idempotent. With a person choosing what to change, that concern
    disappears; what matters instead is being able to reverse exactly what one
    action did.

    `location_ids` is how a paste-as-real-data is undone. Recording the created
    ids here rather than marking rows on Location keeps that model (and the
    backup format that mirrors it) completely untouched.

    `label_undo` does the same for a relabel: {'groups': [{'old': [...], 'new':
    [...], 'ids': [...]}]}, the labels before and after, per set of points that
    shared them. It also marks those points as labelled by hand, which is what
    keeps a later re-geocode off them. Can run to megabytes on a home town, so
    anything listing batches defers it.
    """
    KIND_CHOICES = [
        ('route', 'Road route'),       # connected two points along real roads
        ('manual', 'Manual point'),    # a single hand-placed point
        ('run', 'Point run'),          # a sequence laid down from an anchor
        ('copy', 'Copied range'),      # a stretch pasted from another time
        ('delete', 'Deleted points'),  # real points moved to the trash
        ('subway', 'Subway route'),    # a GPS gap filled along subway track
        ('relabel', 'Relabelled'),     # town/state/country changed by hand
        ('auto', 'Auto-filled'),       # single missed fixes filled by gapfill_tasks
    ]
    TARGET_CHOICES = [
        ('inferred', 'Inferred'),      # InferredLocation — invisible to aggregates
        ('location', 'Real data'),     # real Location rows — counted everywhere
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='edit_batches')
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='edit_batches')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    target = models.CharField(max_length=10, choices=TARGET_CHOICES, default='inferred')
    note = models.CharField(max_length=200, blank=True, default='')
    point_count = models.IntegerField(default=0)
    location_ids = ArrayField(models.BigIntegerField(), default=list, blank=True)
    label_undo = models.JSONField(default=dict, blank=True)
    undone = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', '-created_at'], name='tracker_editbatch_user_idx'),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} ({self.point_count} pts) {self.created_at}"


class InferredLocation(models.Model):
    """A point the map editor generated — never a recorded GPS fix.

    Deliberately a separate table rather than a flag on Location: Location is
    queried from ~75 places across the app (stats snapshots, distance, visits,
    fog, geocoding, transport, backups, exports), and a synthetic row in there
    would silently inflate every one of those unless all of them were audited.
    Keeping generated points out of Location makes that impossible by
    construction — the aggregates stay honest, and only the map and the editor
    ever read this table.

    No PostGIS field: the map filters these by lat/lon bbox and nothing does a
    spatial join against them, so the table stays backend-agnostic.
    """
    batch = models.ForeignKey(EditBatch, on_delete=models.CASCADE, related_name='points')
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='inferred_locations')
    latitude = models.FloatField()
    longitude = models.FloatField()
    timestamp = models.DateTimeField()
    # m/s. Set by the auto gap filler, which ramps it between the two real
    # fixes either side; editor-made points leave it empty.
    speed = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['timestamp']
        indexes = [
            models.Index(fields=['device', 'timestamp'], name='tracker_inf_device__idx'),
        ]

    def __str__(self):
        return f"Inferred {self.latitude:.5f},{self.longitude:.5f} @ {self.timestamp}"


class DeviceOverlap(models.Model):
    """A stretch of time when two of a user's devices recorded the same track.

    The usual cause is a phone and the hardware tracker both logging the same
    trip, which double-counts distance, visit time and every per-point stat.
    Found by ``overlap_tasks``' hourly sweep and surfaced in the notification
    bell, where the user picks which device to hide for the window.

    Hiding moves that device's points in [start_time, end_time] into
    TrashedLocation with ``reason='overlap'`` — out of Location, so every
    surface drops them without a per-query filter — and unhiding moves them
    back. The record is kept in every state: a ``dismissed`` or ``hidden``
    overlap absorbs later detections of the same episode (a late upload, or the
    unhidden points being re-scanned under new ids) instead of re-prompting.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),      # awaiting the user's decision
        ('hidden', 'Hidden'),        # hidden_device's points are in the trash
        ('dismissed', 'Dismissed'),  # keep both; never prompt for this window again
    ]
    KIND_CHOICES = [
        ('same', 'Same track'),        # both recorded the same place: one is a duplicate
        ('apart', 'Apart'),            # in different places: only one was with the user
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='device_overlaps')
    # 'apart' is only detected for pairs involving a hardware tracker: while the
    # phone and tracker are apart both record (neither knows which one the user
    # carries), and the user picks which was with them afterwards. Hiding works
    # the same either way; only the question asked differs.
    kind = models.CharField(max_length=6, choices=KIND_CHOICES, default='same')
    # Stored with device_a.id < device_b.id so a pair has one spelling.
    device_a = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='+')
    device_b = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='+')
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    hidden_device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True,
                                      blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-start_time']
        indexes = [
            models.Index(fields=['user', 'status'], name='tracker_ovl_user_status_idx'),
            models.Index(fields=['device_a', 'device_b', 'start_time'], name='tracker_ovl_pair_idx'),
        ]

    def __str__(self):
        return f"Overlap {self.device_a_id}/{self.device_b_id} {self.start_time}–{self.end_time}"


class TrashedLocation(models.Model):
    """A deleted real GPS point, kept so the deletion can be undone.

    A full snapshot rather than a tombstone: unlike DismissedSuggestion or the
    old InferredGap 'dismissed' status — where "restore" just clears a marker
    and lets a job regenerate the data — a Location is the primary record and
    cannot be recomputed from anything. If the row isn't stored here it is gone.

    Rows with reason='deleted' are purged after TRASH_RETENTION_DAYS by the
    hourly log-cleanup sweep; reason='overlap' rows are hidden, not deleted, and
    stay until their DeviceOverlap is unhidden. Restoring
    mints a *new* Location id, so `original_id` is informational only.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='trashed_locations')
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='trashed_locations')
    batch = models.ForeignKey(EditBatch, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='trashed')
    original_id = models.BigIntegerField()
    latitude = models.FloatField()
    longitude = models.FloatField()
    altitude = models.FloatField(null=True, blank=True)
    accuracy = models.FloatField(null=True, blank=True)
    speed = models.FloatField(null=True, blank=True)
    battery = models.FloatField(null=True, blank=True)
    timestamp = models.DateTimeField()
    city = models.CharField(max_length=200, blank=True)
    state = models.CharField(max_length=200, blank=True)
    country = models.CharField(max_length=100, blank=True)
    country_code = models.CharField(max_length=3, blank=True)
    place_name = models.CharField(max_length=300, blank=True)
    deleted_at = models.DateTimeField(auto_now_add=True, db_index=True)
    # Why the point is here. 'deleted' is the editor's trash (purged after
    # TRASH_RETENTION_DAYS); 'overlap' is a point hidden because another device
    # recorded the same track (see DeviceOverlap) — kept until unhidden, never
    # purged, and included in backups.
    REASON_CHOICES = [('deleted', 'Deleted'), ('overlap', 'Device overlap')]
    reason = models.CharField(max_length=10, choices=REASON_CHOICES, default='deleted',
                              db_index=True)
    overlap = models.ForeignKey(DeviceOverlap, on_delete=models.SET_NULL, null=True,
                                blank=True, related_name='hidden_points')

    class Meta:
        ordering = ['-deleted_at']
        indexes = [
            models.Index(fields=['user', '-deleted_at'], name='tracker_trash_user_idx'),
        ]

    def __str__(self):
        return f"Trashed {self.latitude:.5f},{self.longitude:.5f} @ {self.timestamp}"



class BackupConfig(models.Model):
    """S3-compatible automatic backup configuration."""
    INTERVAL_CHOICES = [
        ('disabled', 'Disabled'),
        ('daily', 'Daily'),
        ('weekly', 'Weekly'),
        ('monthly', 'Monthly'),
    ]
    STATUS_CHOICES = [
        ('never', 'Never'),
        ('success', 'Success'),
        ('failed', 'Failed'),
        ('running', 'Running'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='backup_config')
    endpoint_url = models.URLField(max_length=500)
    bucket_name = models.CharField(max_length=200)
    access_key = models.CharField(max_length=200)
    secret_key = models.CharField(max_length=200)
    prefix = models.CharField(max_length=200, default='roamly-backups/', blank=True)
    region = models.CharField(max_length=100, default='auto', blank=True)
    interval = models.CharField(max_length=20, choices=INTERVAL_CHOICES, default='disabled')
    last_backup_started_at = models.DateTimeField(null=True, blank=True)
    # Refreshed while a run makes progress (build + upload). A status poll in a
    # different gunicorn worker can't see this run's thread, so staleness is
    # judged on this rather than on the start time — a long, healthy backup
    # would otherwise be declared interrupted ten minutes in.
    last_backup_heartbeat_at = models.DateTimeField(null=True, blank=True)
    last_backup_at = models.DateTimeField(null=True, blank=True)
    last_backup_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='never')
    last_backup_error = models.TextField(blank=True)
    last_backup_size = models.BigIntegerField(null=True, blank=True)
    last_backup_bytes_uploaded = models.BigIntegerField(null=True, blank=True)
    max_backups = models.IntegerField(default=0, help_text="Max backups to keep (0 = unlimited)")
    # Whether the uploaded zip carries media/ (photos & videos) alongside
    # backup.json. On by default: the S3 backup is the same archive as the
    # Settings download unless the user asks for a data-only one.
    include_media = models.BooleanField(default=True)
    last_backup_file_count = models.IntegerField(null=True, blank=True)
    # Set when the last archive is larger than restore_backup accepts.
    last_backup_warning = models.TextField(blank=True, default='')
    # Scheduled runs that failed in a row since the last success; the
    # scheduler backs off on it (backup_tasks._retry_wait), counted from
    # last_backup_started_at, the last attempt.
    consecutive_failures = models.IntegerField(default=0)

    def __str__(self):
        return f"Backup config for {self.user.username}"


class AdventureMember(models.Model):
    """Membership in a shared adventure."""
    ROLE_CHOICES = [('creator', 'Creator'), ('member', 'Member')]
    adventure = models.ForeignKey(Adventure, on_delete=models.CASCADE, related_name='members')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='adventure_memberships')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='member')
    joined_at = models.DateTimeField(auto_now_add=True)
    # When this member accepted. NULL = invited but not yet accepted.
    #
    # This is load-bearing, not bookkeeping. A shared adventure publishes each
    # member's own device track for its window, and membership used to be
    # created unilaterally by the adventure owner from a username — so anyone
    # could add anyone, set the window to 1970..2099, and read their whole
    # location history (then publish it). A member contributes no track until
    # they have accepted, and only for the period since they did.
    accepted_at = models.DateTimeField(null=True, blank=True)
    # Whether this member's own GPS track is shown on the adventure. Accepting
    # an invitation is not by itself consent to share a track.
    share_track = models.BooleanField(default=False)

    class Meta:
        unique_together = ['adventure', 'user']

    @property
    def is_accepted(self):
        return self.accepted_at is not None

    def track_window(self, start, end):
        """Clamp an adventure window to the period this member has consented to.

        Returns (start, end) or None when this member contributes no track.
        """
        if not self.accepted_at or not self.share_track:
            return None
        lo = max(start, self.accepted_at)
        if lo >= end:
            return None
        return lo, end

    def __str__(self):
        return f"{self.user.username} in {self.adventure.name}"


# Place categories for located AdventureBlurbs — drive a matching map marker
# icon and let the UI filter places by kind. Blank = uncategorised.
ADVENTURE_PLACE_CATEGORIES = [
    ('restaurant', 'Restaurant'),
    ('cafe', 'Café'),
    ('bar', 'Bar / Nightlife'),
    ('hotel', 'Hotel / Lodging'),
    ('store', 'Store / Shopping'),
    ('attraction', 'Attraction / Sight'),
    ('nature', 'Nature / Park'),
    ('transport', 'Transport'),
    ('town', 'Town / City'),
    ('other', 'Other'),
]


class AdventureBlurb(models.Model):
    """A point of interest (POI) on an adventure: title + notes + optional map
    location, with photos and comments. Unifies the former AdventurePlace and
    note concepts (migration 0037)."""
    adventure = models.ForeignKey(Adventure, on_delete=models.CASCADE, related_name='blurbs')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='adventure_blurbs')
    title = models.CharField(max_length=200, blank=True, default='')
    text = models.TextField(blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    location_name = models.CharField(max_length=300, blank=True)
    # A located blurb is a "place" you can rate + categorise (restaurant, hotel,
    # store, …). rating is 1–5, null = unrated; category ∈ ADVENTURE_PLACE_CATEGORIES.
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    category = models.CharField(max_length=20, blank=True, choices=ADVENTURE_PLACE_CATEGORIES)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Blurb by {self.author.username} on {self.adventure.name}"


class AdventureBlurbPhoto(models.Model):
    """Photo or video attached to an adventure blurb. Max 5 per blurb.

    Named *Photo for history; a row is an image (image + thumbnail) or a video
    (video file, no thumbnail) per `media_type`."""
    blurb = models.ForeignKey(AdventureBlurb, on_delete=models.CASCADE, related_name='photos')
    media_type = models.CharField(max_length=10, default='image')  # 'image' | 'video'
    image = models.ImageField(upload_to='adventures/blurbs/', blank=True)
    thumbnail = models.ImageField(upload_to='adventures/blurbs/thumbs/', null=True, blank=True)
    video = models.FileField(upload_to='adventures/blurbs/videos/', null=True, blank=True)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"{self.media_type} {self.order} on blurb {self.blurb_id}"


class AdventureMilestone(models.Model):
    """Milestone event on an adventure timeline."""
    adventure = models.ForeignKey(Adventure, on_delete=models.CASCADE, related_name='milestones')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='adventure_milestones')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    emoji = models.CharField(max_length=10, blank=True, default='\U0001f3c1')
    date = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f"Milestone: {self.title}"


class AdventureComment(models.Model):
    """Comment on an adventure blurb."""
    blurb = models.ForeignKey(AdventureBlurb, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='adventure_comments', null=True, blank=True)
    guest_name = models.CharField(max_length=100, blank=True)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment by {self.author.username if self.author else self.guest_name}"


class PlannedStop(models.Model):
    """A forward-looking itinerary stop on an Adventure.

    Distinct from AdventureBlurb (a past located note/POI): a PlannedStop is
    ordered future *intent* — where you plan to go, when, how you'll get there,
    and where you'll stay. One Adventure holds both the plan (these rows) and
    the reality (the recorded track via Adventure.locations), so plan-vs-actual
    lives side by side.
    """
    adventure = models.ForeignKey(Adventure, on_delete=models.CASCADE, related_name='planned_stops')
    name = models.CharField(max_length=200)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    location_name = models.CharField(max_length=300, blank=True)
    arrival_date = models.DateField(null=True, blank=True)   # planned arrival, not actual
    nights = models.PositiveIntegerField(default=0)
    transport = models.CharField(max_length=30, blank=True)  # leg to here: plane/car/train/cycle/walk/boat/…
    notes = models.TextField(blank=True)
    accommodation = models.CharField(max_length=300, blank=True)
    order = models.PositiveIntegerField(default=0)           # manual itinerary order
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'arrival_date', 'id']

    def __str__(self):
        return f"Planned: {self.name}"


class AdventureDayNote(models.Model):
    """One log entry on a single calendar day of an adventure.

    A member may write **several** entries per day (e.g. "morning hike",
    "dinner in town") — the "Day Log" tab groups every member's entries under
    each date, each editable only by its author (unlike the shared freeform
    story body). An entry may link a `place` (one of the adventure's located
    blurbs / rated POIs). The day's map track is derived on the fly from that
    member's Location points for the date, so no track data is stored here.
    Distinct from the personal JournalEntry model — that is private and
    single-author; a day note is adventure-scoped and visible to co-members
    and the public page.
    """
    adventure = models.ForeignKey(Adventure, on_delete=models.CASCADE, related_name='day_notes')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='adventure_day_notes')
    date = models.DateField()
    title = models.CharField(max_length=200, blank=True, default='')
    body = models.TextField(blank=True)
    # Optional link to one of the adventure's places (a located AdventureBlurb).
    place = models.ForeignKey(AdventureBlurb, on_delete=models.SET_NULL, null=True, blank=True, related_name='day_notes')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'created_at', 'id']

    def __str__(self):
        return f"Day note {self.date} by {self.author.username} on {self.adventure.name}"


class AdventureDayPhoto(models.Model):
    """Photo or video on an adventure day note. Max 10 per note.

    Named *Photo for history; a row is an image (image + thumbnail) or a video
    (video file, no thumbnail) per `media_type`."""
    day_note = models.ForeignKey(AdventureDayNote, on_delete=models.CASCADE, related_name='photos')
    media_type = models.CharField(max_length=10, default='image')  # 'image' | 'video'
    image = models.ImageField(upload_to='adventures/days/', blank=True)
    thumbnail = models.ImageField(upload_to='adventures/days/thumbs/', null=True, blank=True)
    video = models.FileField(upload_to='adventures/days/videos/', null=True, blank=True)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"{self.media_type} {self.order} on day note {self.day_note_id}"


class UserProfile(models.Model):
    """Extended user profile for profile pictures."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    profile_picture = models.ImageField(upload_to='profiles/', null=True, blank=True)
    profile_picture_thumbnail = models.ImageField(upload_to='profiles/thumbs/', null=True, blank=True)
    # Instance admin: can edit instance-wide settings (e.g. the custom JS snippet).
    is_admin = models.BooleanField(default=False)

    # AI "Ask" — per-user, OpenAI-compatible provider config (see ai_tasks.py).
    # The Ask tab only appears once ai_ask_enabled + base_url + api_key + model are set.
    # ai_api_key is plaintext (like BackupConfig.secret_key) and masked on GET.
    ai_ask_enabled = models.BooleanField(default=False)
    ai_base_url = models.CharField(max_length=500, blank=True, default='')   # e.g. https://api.openai.com/v1
    ai_api_key = models.CharField(max_length=500, blank=True, default='')
    ai_model = models.CharField(max_length=200, blank=True, default='')      # e.g. gpt-4o-mini
    ai_system_prompt = models.TextField(blank=True, default='')              # optional override
    # More model ids the Ask chat's picker offers beside ai_model, one per line.
    ai_extra_models = models.TextField(blank=True, default='')
    # Opt-in: let the Ask assistant read journal entries (they can be sensitive,
    # so this is off by default and gated separately from ai_ask_enabled).
    ai_allow_journals = models.BooleanField(default=False)
    # Opt-in: let Ask search the web and read pages (sends the search text to
    # the instance's search provider and fetches public pages). Only offered
    # when an admin has configured a provider (SiteConfig.web_search_*).
    ai_allow_web = models.BooleanField(default=False)
    # Journals settings cog. The AI pair is opt-in because it sends the entry to
    # the user's provider; each fills only a blank field, after the entry closes.
    journal_auto_title = models.BooleanField(default=False)
    journal_auto_mood = models.BooleanField(default=False)
    # Fill a blank weather field from Open-Meteo (a rounded location leaves the server).
    journal_auto_weather = models.BooleanField(default=True)

    # Optional Mapbox public access token (pk.…). Stored server-side so the
    # user's Mapbox basemap choice follows them across every device — web and
    # mobile both read it. It's a public/client-side token by design (safe to
    # embed in the browser and app), so it is not masked.
    mapbox_token = models.CharField(max_length=500, blank=True, default='')

    # Distance/speed unit for display ('kmh' or 'mph' — same values as the
    # roamly_speed_unit localStorage key it mirrors). localStorage stays the
    # source of truth for the map/stats pages (no read-path change there);
    # this server copy exists only so request-less background jobs — the
    # summary-email scheduler — can honor the user's unit too.
    distance_unit = models.CharField(max_length=10, blank=True, default='')

    # Email verification (only enforced when SMTP is configured). Defaults True
    # so existing accounts and no-SMTP instances are never blocked; signup with
    # email enabled explicitly sets it False until the emailed code is entered.
    email_verified = models.BooleanField(default=True)

    # Opt-in AI-generated summary emails (see summary_email_tasks.py). Only sent
    # when SMTP is configured (EMAIL_ENABLED) *and* the user's AI Ask provider is
    # configured (ai_configured). Each flag is an independent cadence; the
    # summary_last_* cursor records when that cadence was last delivered so the
    # scheduler is restart-safe (no external cron, no duplicate sends).
    summary_daily = models.BooleanField(default=False)
    summary_weekly = models.BooleanField(default=False)
    summary_monthly = models.BooleanField(default=False)
    summary_yearly = models.BooleanField(default=False)
    summary_last_daily = models.DateTimeField(null=True, blank=True)
    summary_last_weekly = models.DateTimeField(null=True, blank=True)
    summary_last_monthly = models.DateTimeField(null=True, blank=True)
    summary_last_yearly = models.DateTimeField(null=True, blank=True)
    # Lazily-generated credential for the unauthenticated email-unsubscribe
    # link (see email_unsubscribe_view). null=True (not '') so multiple
    # profiles without a token yet don't collide on the unique constraint,
    # same trick as Adventure.invite_token.
    email_unsub_token = models.CharField(max_length=32, unique=True, null=True, blank=True)

    # "No data" tracking alert (see tracker/alert_tasks.py). Opt-in, SMTP-gated
    # and — unlike the summary emails above — independent of the AI provider,
    # since this is a plain operational notice with nothing to narrate. Fires
    # when *no* device on the account has reported a fix for
    # alert_no_data_hours, which is the failure users actually care about: a
    # phone that silently stopped tracking. Deliberately account-wide rather
    # than per-device — a retired device that will never report again would
    # otherwise alert forever.
    alert_no_data_enabled = models.BooleanField(default=False)
    alert_no_data_hours = models.PositiveIntegerField(default=3)
    # Dedupe cursor: the timestamp of the newest fix at the moment the alert
    # went out. One email per outage — the sweep skips a user whose newest fix
    # is still the one already alerted about, and re-arms by itself as soon as
    # a newer point lands (tracking resumed, so the next silence is a new
    # outage). No separate "recovered" flag to keep in sync.
    alert_no_data_last_point = models.DateTimeField(null=True, blank=True)
    alert_no_data_sent_at = models.DateTimeField(null=True, blank=True)

    # Device-overlap scan cursor: the highest Location id overlap_tasks has
    # already compared against the user's other devices. NULL = never scanned,
    # so the first sweep covers the whole history once. Operational ⇒ excluded
    # from backups.
    overlap_scan_last_id = models.BigIntegerField(null=True, blank=True)
    # Cursor for gapfill_tasks (single-missed-fix auto fill); NULL = never scanned.
    gapfill_scan_last_id = models.BigIntegerField(null=True, blank=True)

    # Roads: snap-to-road rendering + tracking-gap filling (see tracker/roads.py).
    # Provider is server-side rather than a localStorage map pref because the
    # provider config has to live here anyway and the nightly sweep needs a
    # server-side opt-in — splitting one feature's switches across two stores
    # would be worse. '' means "auto": resolve local → mapbox → osrm.
    road_provider = models.CharField(max_length=10, blank=True, default='')  # ''|local|mapbox|osrm
    # Which transport_tasks.CLASSIFIER_VERSION wrote this user's transport labels.
    # Behind it, the nightly pass relabels the whole history once. Operational, so
    # not in backups: a restore has its labels recomputed the same way.
    transport_labels_version = models.PositiveSmallIntegerField(default=0)
    osrm_url = models.CharField(max_length=300, blank=True, default='')
    # Display-only: snapped coordinates are cached, never written to Location.
    # Defaults ON (migration 0071 also flips every pre-existing profile) because
    # this is the master switch for the whole snap pipeline — point-mode snapping
    # *and* Trip Lines' road-following curvature — and defaulting it off meant the
    # feature was silently inert for every account until someone found a checkbox
    # buried under a provider dropdown. It is harmless when there is nothing
    # behind it: road_provider_resolved gates every consumer, so an account with
    # no downloaded roads and no external provider behaves exactly as before and
    # starts snapping by itself the moment a provider becomes available.
    snap_to_roads = models.BooleanField(default=True)
    # Opt-in: gapfill_tasks puts back the fixes the phone missed mid-drive, along
    # the road. Off by default, and while off its existing auto fills are not
    # drawn either (they stay stored, so turning it back on brings them back).
    fill_missed_fixes = models.BooleanField(default=False)

    # TOTP two-factor auth — an alternate 2FA method to the emailed new-device
    # code above, and independent of it: works with no SMTP configured, and
    # once enabled it's checked on *every* login rather than only new devices.
    # totp_secret is set (unconfirmed) by setup and only takes effect once
    # totp_enabled flips true after the user proves possession of it.
    totp_secret = models.CharField(max_length=32, blank=True, default='')
    totp_enabled = models.BooleanField(default=False)

    # Journal lock (opt-in, see tracker/journal_lock.py). The PIN is one per
    # account, used on the web and by any phone set to "Roamly PIN"; blank
    # when the user only unlocks with an enrolled phone. The version is part
    # of every session's unlock marker, so bumping it (PIN change, phone
    # removed, lock turned off) relocks every browser and app at once.
    # Security config, so none of these travel in a backup.
    journal_lock_enabled = models.BooleanField(default=False)
    journal_pin_hash = models.CharField(max_length=256, blank=True, default='')
    journal_lock_version = models.PositiveIntegerField(default=0)
    # Privacy: leave the day's quick note off the map (web and app).
    hide_quick_notes = models.BooleanField(default=False)

    # First-run welcome tour (see RoamlyIntro in base.html). Defaults True so
    # existing accounts are never interrupted by a tour added after they
    # signed up — signup_view explicitly sets this False for a brand new
    # profile so the tour auto-triggers exactly once, on that user's first
    # visit after signup. A manual "Replay intro" (Settings) re-runs the
    # client-side tour without touching this flag.
    intro_seen = models.BooleanField(default=True)

    # Settings → Appearance: the chosen look as facets (palette, components,
    # shape, type, background, extras, size, motion), validated by
    # tracker.appearance.sanitize. Empty = never chosen, so the browser's own
    # localStorage copy (or Field Journal) applies. Synced so a look follows
    # the account across devices. Config ⇒ excluded from backups.
    appearance = models.JSONField(default=dict, blank=True)

    # Health Connect: which writing app's records to trust for a given day when
    # several of them recorded the same walk. Blank means "pick the source with
    # the most data that day", resolved per (day, metric) at read time. Config,
    # so excluded from backups like the AI/summary/alert prefs above.
    health_preferred_source = models.CharField(max_length=128, blank=True, default='')

    # Zepp (Amazfit) cloud sync. Zepp's *official* REST API is corporate-only —
    # their docs say data cooperation "only supports corporate users, not
    # individual users" — and Zepp's Health Connect integration is too patchy to
    # rely on, so this talks to the same endpoint the Zepp app itself uses.
    #
    # That means the credential is an `apptoken` lifted from the app (proxy
    # capture or a rooted device), not something Roamly can mint. It is stored
    # like ai_api_key: masked on read, only overwritten when the submitted value
    # differs from the mask. Being unofficial, it can stop working whenever Zepp
    # changes something — zepp_last_error exists so that surfaces plainly
    # instead of looking like an empty account.
    zepp_enabled = models.BooleanField(default=False)
    zepp_token = models.CharField(max_length=255, blank=True, default='')
    zepp_user_id = models.CharField(max_length=64, blank=True, default='')
    # Regional API host; Zepp shards accounts by region and the wrong host just
    # returns nothing, so it is configurable rather than hardcoded.
    zepp_host = models.CharField(max_length=128, blank=True, default='api-mifit.huami.com')
    zepp_last_sync = models.DateTimeField(null=True, blank=True)
    zepp_last_error = models.TextField(blank=True, default='')

    @property
    def zepp_configured(self):
        return bool(self.zepp_enabled and self.zepp_token and self.zepp_user_id)

    @property
    def ai_configured(self):
        return bool(self.ai_ask_enabled and self.ai_base_url and self.ai_api_key and self.ai_model)

    def ai_model_choices(self):
        """The default model first, then the extra ones the user pasted in."""
        out = [self.ai_model] if self.ai_model else []
        for line in (self.ai_extra_models or '').splitlines():
            m = line.strip()
            if m and m not in out:
                out.append(m)
        return out

    @property
    def road_provider_resolved(self):
        """Which road provider this profile will actually use ('' = none available).

        The "auto" default the Settings card offers: prefer locally stored OSM
        roads (no external calls at all), fall back to Mapbox if the user already
        has a token, then a configured OSRM instance.

        Returning '' when nothing is usable is load-bearing — it is the gate every
        snap consumer checks, and it is what lets snap_to_roads default on without
        firing requests at a provider that isn't there. A previous Valhalla option
        defaulted its URL to the compose service's address, so this fell through to
        'valhalla' for *every* account with no local roads and no token and never
        returned '' at all; that is one of the reasons it was removed.
        """
        if self.road_provider:
            # An explicit choice still has to be usable.
            if self.road_provider == 'local':
                return 'local' if _local_roads_available() else ''
            if self.road_provider == 'mapbox':
                return 'mapbox' if self.mapbox_token else ''
            if self.road_provider == 'osrm':
                return 'osrm' if self.osrm_url else ''
            return ''
        if _local_roads_available():
            return 'local'
        if self.mapbox_token:
            return 'mapbox'
        if self.osrm_url:
            return 'osrm'
        return ''

    @property
    def roads_configured(self):
        return bool(self.road_provider_resolved)

    @property
    def summary_any(self):
        return bool(self.summary_daily or self.summary_weekly
                    or self.summary_monthly or self.summary_yearly)

    def __str__(self):
        return f"Profile: {self.user.username}"


class KnownDevice(models.Model):
    """A browser/app the user has verified, so it skips new-device email codes.

    The raw token lives in a long-lived cookie (web) or app storage (mobile);
    only its SHA-256 hash is stored here. New-device login verification is only
    triggered when SMTP is configured (see settings.EMAIL_ENABLED).
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='known_devices')
    token_hash = models.CharField(max_length=64, db_index=True)
    label = models.CharField(max_length=200, blank=True)  # user-agent summary
    created_at = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['user', 'token_hash']

    def __str__(self):
        return f"Device for {self.user.username}"


class JournalLockDevice(models.Model):
    """A phone enrolled to unlock journals with its own lock (fingerprint,
    face, or the phone's PIN/pattern), and to approve a browser's unlock.

    The app keeps the raw token and only sends it after its BiometricPrompt
    passed; only the SHA-256 is stored, as for KnownDevice."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='journal_lock_devices')
    token_hash = models.CharField(max_length=64, unique=True)
    label = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Journal lock phone for {self.user.username}"


class JournalUnlockGrant(models.Model):
    """One client's journal unlock (tracker/journal_lock.py).

    Not in the session: SESSION_SAVE_EVERY_REQUEST makes every request write
    the whole session back, so a request already running when the unlock (or
    the relock) landed saved its stale copy over it. The client is a session,
    or an API key for an app request that has no session; only a hash of it is
    stored. marker carries the lock version and PIN hash, so a PIN change or
    the lock being turned off voids every row."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='journal_unlock_grants')
    client_hash = models.CharField(max_length=64, unique=True)
    marker = models.CharField(max_length=24)
    last_seen = models.DateTimeField()

    def __str__(self):
        return f"Journal unlock for {self.user.username}"


class JournalUnlockRequest(models.Model):
    """A browser asking one of the user's phones to unlock its journals.

    Short-lived: it expires after two minutes, and an approval unlocks only
    the session that polls it, once (consumed_at)."""
    STATUS_CHOICES = [('pending', 'Pending'), ('approved', 'Approved'), ('denied', 'Denied')]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='journal_unlock_requests')
    # Which session asked, hashed: only that session may take the approval.
    session_hash = models.CharField(max_length=64)
    requester_label = models.CharField(max_length=200, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    approved_by = models.ForeignKey(JournalLockDevice, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Journal unlock request {self.id} for {self.user.username}"


class TOTPBackupCode(models.Model):
    """One single-use recovery code for a user's TOTP enrollment, minted in a
    batch by _generate_totp_backup_codes whenever TOTP is enabled or the set
    is regenerated. Only the hash is stored — the plaintext code is shown to
    the user once, at generation time, and never again."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='totp_backup_codes')
    code_hash = models.CharField(max_length=64, db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Backup code for {self.user.username}"


class SiteConfig(models.Model):
    """Singleton row (pk=1) of instance-wide settings editable by an admin."""
    # Raw HTML injected verbatim before </body> on every page — paste analytics
    # snippets as-is, *including* their <script> tags (so e.g. GoatCounter's
    # <script src> tag works). Replaces the old CUSTOM_JS_SNIPPET env var.
    custom_js = models.TextField(blank=True, default='')
    # Instance contact address shown in page footers + used as the destination
    # for the public contact form. Blank hides the contact link entirely.
    contact_email = models.EmailField(blank=True, default='')
    # Admin logging retention (days). The high-volume per-request AccessLog is
    # pruned aggressively; the low-volume ActionLog (logins/signups/errors/admin
    # actions) is kept long-term. 0 = keep forever. DailyLogRollup is never pruned.
    access_log_retention_days = models.PositiveIntegerField(default=30)
    event_log_retention_days = models.PositiveIntegerField(default=0)
    # Optional Cloudflare Turnstile CAPTCHA on login/signup. Site key is safe to
    # expose to templates; the secret key is server-only (used to call
    # Cloudflare's siteverify endpoint) and must never reach a template context.
    turnstile_enabled = models.BooleanField(default=False)
    turnstile_site_key = models.CharField(max_length=255, blank=True, default='')
    turnstile_secret_key = models.CharField(max_length=255, blank=True, default='')
    # Auto-download new regions for road/subway/POI data as anyone on the
    # instance travels somewhere not yet covered, instead of requiring an
    # admin to notice and click the Downloads-tab button. Each defaults on;
    # see tracker/auto_download_tasks.py.
    auto_download_roads = models.BooleanField(default=True)
    auto_download_subway = models.BooleanField(default=True)
    auto_download_pois = models.BooleanField(default=True)
    # Water for boat detection (coastlines, lakes, ferry routes). See water_download_tasks.py.
    auto_download_water = models.BooleanField(default=True)
    # geoBoundaries region/district polygons for every country someone on the
    # instance has spent more than a week in (Achievements coverage). See
    # tracker/boundary_download_tasks.py.
    auto_download_boundaries = models.BooleanField(default=True)
    # Overpass endpoints for those downloads, one per line, tried in order.
    # Blank falls back to settings.OVERPASS_URLS (the built-in pool, with the
    # legacy OVERPASS_URL env var first if it is set). Editable here rather
    # than only via env because docker-compose.yml is gitignored and enumerates
    # its env vars explicitly, so adding one to .env alone never reaches the
    # container — which makes "just point it at a working mirror" a much bigger
    # job than it sounds. See tracker/overpass.py.
    overpass_urls = models.TextField(blank=True, default='')
    # CARTO basemap API key. The free CARTO raster basemaps (basemaps.cartocdn.com)
    # behind the Streets/Dark styles now require a key — without one every tile
    # comes back stamped with an "API KEY REQUIRED" watermark. Blank keeps the
    # previous key-less URLs byte for byte. Like UserProfile.mapbox_token this is a
    # client-side key embedded in tile URLs, so it is public by design and
    # deliberately NOT masked the way turnstile_secret_key is.
    carto_api_key = models.CharField(blank=True, default='', max_length=255)
    # Which basemaps every map picker offers, plus the instance tile keys for
    # providers that need one (Mapbox/MapTiler/Thunderforest/Stadia), a Mapbox
    # Studio style and custom XYZ URLs. Shape and validation live in
    # tracker/basemaps.py; edited from Admin panel → Basemaps. Client-side
    # tile keys like carto_api_key, so not masked. Config ⇒ not backed up.
    basemap_config = models.JSONField(blank=True, default=dict)
    # Firebase Cloud Messaging, for Family Circle place-alert push notifications
    # (see FamilyCircle etc. below). Unlike carto_api_key this is a server-side
    # signing secret (a full service-account key file), not a client-embedded
    # key, so it is masked the same way turnstile_secret_key is and must never
    # reach a template context. fcm_project_id is parsed out of the JSON at
    # save time so push_tasks.py doesn't need to re-parse it on every send.
    fcm_project_id = models.CharField(max_length=200, blank=True, default='')
    fcm_service_account_json = models.TextField(blank=True, default='')
    # AeroDataBox, for filling in a flight from its number + date on the Flights
    # page. A paid server-side key, so masked like turnstile_secret_key and never
    # sent to a template — templates only learn whether lookup is available.
    # Provider picks the gateway (RapidAPI or API.Market). Config ⇒ not backed up.
    aerodatabox_provider = models.CharField(max_length=12, default='rapidapi',
                                            choices=[('rapidapi', 'RapidAPI'), ('apimarket', 'API.Market')])
    aerodatabox_key = models.CharField(max_length=255, blank=True, default='')
    # OpenSky Network API client (OAuth2 client credentials), for fetching a
    # flight's track when the user has no recording of it. The secret is masked
    # like the other server-side secrets. Config ⇒ not backed up.
    opensky_client_id = models.CharField(max_length=200, blank=True, default='')
    opensky_client_secret = models.CharField(max_length=255, blank=True, default='')
    # Web search for AI Ask (ask_web.py): SearXNG takes a URL, Brave and Tavily
    # an API key (masked like the other secrets). Each user must still opt in
    # (UserProfile.ai_allow_web), because a search sends text off the instance.
    # Config => not backed up.
    web_search_provider = models.CharField(max_length=12, blank=True, default='', choices=[
        ('', 'Off'), ('searxng', 'SearXNG'), ('brave', 'Brave Search'), ('tavily', 'Tavily')])
    web_search_url = models.CharField(max_length=500, blank=True, default='')
    web_search_key = models.CharField(max_length=255, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return "Site configuration"


class SiteStat(models.Model):
    """Singleton row (pk=1) of cached site-wide stats for the landing page.
    Refreshed at most once per 24h by a background thread from landing_view."""
    total_points = models.BigIntegerField(default=0)
    total_cities = models.IntegerField(default=0)
    total_meters = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


class JournalEntry(models.Model):
    """A DayOne-style daily journal entry. One per user per calendar day.

    The map of "where you went that day" is derived on the fly from the user's
    Location points for that date, so no track data is stored on the entry."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='journal_entries')
    date = models.DateField(db_index=True)
    title = models.CharField(max_length=300, blank=True)
    body = models.TextField(blank=True)
    # "What I did today": a one-line jot written from the map or the evening
    # reminder. Journals shows it on the day; the map shows only this, never
    # the body. Kept on the entry so a day still has one record.
    quick_note = models.TextField(blank=True)
    mood = models.CharField(max_length=20, blank=True, help_text="Emoji or short mood label")
    weather = models.CharField(max_length=60, blank=True)
    is_favorite = models.BooleanField(default=False)
    # Optional manual pin chosen on the day's map (falls back to track centroid)
    pin_latitude = models.FloatField(null=True, blank=True)
    pin_longitude = models.FloatField(null=True, blank=True)
    location_name = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date']
        unique_together = ['user', 'date']
        indexes = [
            models.Index(fields=['user', '-date'], name='tracker_journal_user_date'),
        ]

    def __str__(self):
        return f"Journal {self.user.username} {self.date}"


class JournalPhoto(models.Model):
    """Photo attached to a journal entry."""
    entry = models.ForeignKey(JournalEntry, on_delete=models.CASCADE, related_name='photos')
    image = models.ImageField(upload_to='journals/')
    thumbnail = models.ImageField(upload_to='journals/thumbs/', null=True, blank=True)
    caption = models.CharField(max_length=300, blank=True)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f"Photo {self.order} on journal {self.entry_id}"


class CustomPlace(models.Model):
    """A user-defined named geofence (center + radius) — e.g. "Home", "Work".

    Membership is computed on the fly via the same radius query used elsewhere
    (`_find_nearby_locations`), so there is no per-point FK and no background job;
    a user has only a handful of these, so checks are cheap. The geometry lives on
    Location, so this model needs no spatial column of its own."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='custom_places')
    name = models.CharField(max_length=200)
    latitude = models.FloatField()
    longitude = models.FloatField()
    radius_m = models.FloatField(default=150)  # geofence radius in metres
    color = models.CharField(max_length=20, blank=True)  # auto-assigned from clay palette
    notes = models.TextField(blank=True, default='')  # free-text details, editable on the detail panel
    created_at = models.DateTimeField(auto_now_add=True)

    # Arrival / departure email notifications. Off by default — a geofence is a
    # map convenience first, and turning every place into a notification source
    # by default would be the wrong surprise.
    notify_arrive = models.BooleanField(default=False)
    notify_leave = models.BooleanField(default=False)
    # The last state the sweep observed, so it can notify on the TRANSITION
    # rather than on every pass. NULL = never evaluated, which deliberately
    # sends nothing: switching a notification on while already at the place
    # should not immediately claim you just arrived.
    last_inside = models.BooleanField(null=True, blank=True)
    last_notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['name']
        indexes = [models.Index(fields=['user'], name='tracker_custplace_user_idx')]

    def __str__(self):
        return f"{self.name} ({self.user.username})"


class DismissedSuggestion(models.Model):
    """A place suggestion the user rejected, so it stops resurfacing.

    Suggestions themselves are *not* stored — they're clustered from Visit rows
    on the fly, and confirming one just creates a CustomPlace, which then covers
    the cluster and drops it from the queue on its own. So the only state worth
    persisting is the rejections, which nothing else can infer.

    Rejecting says "don't offer this as a place", not "this stay never happened":
    the underlying Visit rows are left alone, so Stats/Search/AI are unaffected.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='dismissed_suggestions')
    latitude = models.FloatField()
    longitude = models.FloatField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['user'], name='tracker_dismissed_user_idx')]

    def __str__(self):
        return f"Dismissed suggestion at {self.latitude:.4f},{self.longitude:.4f} ({self.user.username})"


class DismissedSubwayGap(models.Model):
    """A detected subway gap the user rejected, so it stops resurfacing.

    Gaps are recomputed on the fly from the track (subway_gap_tasks), never
    stored — filling one just creates real Location rows that close the gap, so
    it drops out of detection on its own. The only state worth persisting is a
    rejection, keyed on the two anchor coordinates (rounded when matched), the
    same trust model as DismissedSuggestion. User intent ⇒ excluded from backups.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='dismissed_subway_gaps')
    start_latitude = models.FloatField()
    start_longitude = models.FloatField()
    end_latitude = models.FloatField()
    end_longitude = models.FloatField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['user'], name='tracker_dismsub_user_idx')]

    def __str__(self):
        return (f"Dismissed subway gap "
                f"({self.start_latitude:.4f},{self.start_longitude:.4f})→"
                f"({self.end_latitude:.4f},{self.end_longitude:.4f}) ({self.user.username})")


class StatsSnapshot(models.Model):
    """Per-user nightly precomputation of the heavy Stats/Visits/Places payloads.

    These pages aggregate the whole location history (dwell-time per city, gated
    distance, per-place scans) which is too slow to do live — especially since a
    tracking phone pushes points constantly and busts the per-user cache. This
    snapshot is deliberately DECOUPLED from cache_gen: it is refreshed once a
    night (stats_tasks scheduler) or on demand via the recalculate button, not
    on every push. The pages serve the stored JSON instantly."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='stats_snapshot')
    stats_json = models.JSONField(default=dict, blank=True)    # overview counts + total distance
    visits_json = models.JSONField(default=dict, blank=True)   # full visits payload
    yearly_json = models.JSONField(default=dict, blank=True)   # yearly overview payload
    places_json = models.JSONField(default=dict, blank=True)   # custom-places list payload
    transport_json = models.JSONField(default=dict, blank=True)  # transport-mode breakdown payload

    # Per-UTC-day partial aggregates, so a recalculation only has to re-read the
    # days that changed instead of streaming the whole history every time. See
    # tracker/stats_partials.py for the shape and the roll-up rules. Everything
    # above is derived from this plus a handful of live DB group-bys.
    partials_json = models.JSONField(default=dict, blank=True)
    # Earliest instant the partials are known to cover. NULL means they have never
    # been built over the whole history, so the next run must be a full one no
    # matter what window was asked for — a windowed run would otherwise roll up an
    # all-time payload from a partial record of history.
    covered_from = models.DateTimeField(null=True, blank=True)

    status = models.CharField(max_length=20, default='idle')   # idle|running|done|error
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    computed_at = models.DateTimeField(null=True, blank=True)
    # What the last completed run actually did, for the recalculate UI: 'full' or
    # 'incremental', and the window start it used (NULL for a full run).
    last_mode = models.CharField(max_length=12, blank=True, default='')
    last_window_start = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"StatsSnapshot {self.user.username} ({self.status})"


class MapPrecomputeState(models.Model):
    """Per-user bookkeeping for the nightly all-time map precompute
    (``tracker/map_precompute.py``): the heatmap cells and month track chunks
    below cover every Location with ``id <= watermark_id``; the map merges
    anything newer from a small live query. Derived ⇒ excluded from backups."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='map_precompute')
    watermark_id = models.BigIntegerField(default=0)
    version = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=12, default='idle')   # idle|running|done|error
    error = models.TextField(blank=True, default='')
    computed_at = models.DateTimeField(null=True, blank=True)
    # The incremental path adds and subtracts counts; a periodic full rebuild
    # bounds any drift (an edit racing the nightly run, a commit that landed
    # below the watermark after the run had passed it).
    last_full_at = models.DateTimeField(null=True, blank=True)
    last_mode = models.CharField(max_length=12, blank=True, default='')   # full|incremental

    def __str__(self):
        return f"MapPrecomputeState {self.user_id} @ {self.watermark_id}"


class HeatmapCell(models.Model):
    """One ~110m cell (0.001°, the fog/overview grid) a device has points in,
    with the point count — the stored form of ``views._visited_cells``.
    Flown points are left out, as they are there. Derived ⇒ not backed up."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+', db_index=False)
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='+', db_index=False)
    gy = models.IntegerField()
    gx = models.IntegerField()
    n = models.IntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'device', 'gy', 'gx'], name='heatmapcell_uniq'),
        ]


class TrackChunk(models.Model):
    """One device's thinned map track for one UTC month: what ``track_api``
    would keep for that month, so wide ranges never re-read raw history.

    ``payload`` is gzipped JSON ``[[id, lon, lat, ts, speed], ...]`` of the kept
    points; ``point_count`` is the raw number of points in the month (the
    "hidden" count and the self-heal check); ``tail_state`` is the thinning
    filter's state after the month, so the next month (or tonight's append)
    continues exactly where this one stopped; ``last_point`` is the month's last
    raw point. Derived ⇒ not backed up."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='+', db_index=False)
    month = models.DateField()
    payload = models.BinaryField(default=b'')
    point_count = models.IntegerField(default=0)
    kept_count = models.IntegerField(default=0)
    tail_state = models.JSONField(default=dict, blank=True)
    last_point = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['device', 'month'], name='trackchunk_uniq'),
        ]


class MapDirtyPoint(models.Model):
    """A Location the precompute had already aggregated that was later edited,
    deleted or (re)inserted under an old id. Written by a PostgreSQL trigger on
    tracker_location (migration 0124), so every path — editor, trash, restore,
    bulk SQL — is covered without hooking each one. The nightly run recomputes
    the cells and months these touch, then deletes them. Plain integer columns,
    no foreign keys: rows outlive the device being deleted."""
    user_id = models.IntegerField(db_index=True)
    device_id = models.IntegerField()
    latitude = models.FloatField(null=True)
    longitude = models.FloatField(null=True)
    timestamp = models.DateTimeField()
    # -1 for the row as it was (delete, or the old side of an update), +1 for
    # the row as it now is (insert, or the new side of an update).
    sign = models.SmallIntegerField(default=1)
    # Whether that side carried the `plane` label (left out of the heatmap).
    plane = models.BooleanField(default=False)


class HANodeConfig(models.Model):
    """This node's settings and live state for active-passive HA (tracker/ha/).

    Node-local: never replicated between the nodes (tracker/ha/sync.py leaves it
    out). The role and every secret come from the environment, not from here —
    see tracker/ha/config.py."""
    # The other node's base URL over the private network (Tailscale), e.g.
    # http://100.64.0.2:8001. On the standby: the primary. On the primary: the standby.
    peer_url = models.CharField(max_length=300, blank=True, default='')
    # Standby only: the primary's own public tunnel hostname (NOT the public
    # site name, which points at the standby after a failover), e.g.
    # https://primary.example.com — the second, independent health-check path.
    primary_check_url = models.CharField(max_length=300, blank=True, default='')
    # The CNAME targets: <tunnel-id>.cfargotunnel.com for each node's tunnel.
    primary_tunnel_target = models.CharField(max_length=300, blank=True, default='')
    standby_tunnel_target = models.CharField(max_length=300, blank=True, default='')
    auto_failover = models.BooleanField(default=True)
    auto_failback = models.BooleanField(default=True)
    # Consecutive failed checks (both paths down) before the standby takes over.
    failover_checks = models.PositiveSmallIntegerField(default=5)

    # Live state (written by the HA loop)
    state = models.CharField(max_length=12, default='normal')
    state_changed_at = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveIntegerField(default=0)
    last_health = models.JSONField(default=dict, blank=True)
    last_health_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_tables_sync_at = models.DateTimeField(null=True, blank=True)
    last_bucket_check_at = models.DateTimeField(null=True, blank=True)
    last_bootstrap_at = models.DateTimeField(null=True, blank=True)
    last_location_id = models.BigIntegerField(default=0)
    table_hashes = models.JSONField(default=dict, blank=True)
    promoted_at = models.DateTimeField(null=True, blank=True)
    last_dns_check_at = models.DateTimeField(null=True, blank=True)
    last_dns_target = models.CharField(max_length=300, blank=True, default='')
    last_failback_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    last_error_at = models.DateTimeField(null=True, blank=True)
    events = models.JSONField(default=list, blank=True)   # recent [iso, message], newest first

    # How the public name moves to the standby: 'dns' flips the CNAME to the
    # standby's own tunnel (needs a Cloudflare API token); 'connector' starts a
    # second connector of the primary's own tunnel on the standby, so nothing
    # in DNS changes (tracker/ha/connector.py). Set on both nodes.
    failover_mode = models.CharField(max_length=10, default='dns')
    # Standby: mirror MEDIA_ROOT from the primary (tracker/ha/media.py).
    media_sync = models.BooleanField(default=True)
    last_media_sync_at = models.DateTimeField(null=True, blank=True)
    media_stats = models.JSONField(default=dict, blank=True)
    # Open alerts by key, so each problem is emailed once (plus reminders),
    # and its recovery once (tracker/ha/alerts.py).
    alerts = models.JSONField(default=dict, blank=True)
    # Consecutive failed sync runs (standby) / DNS reads (primary).
    sync_failures = models.PositiveIntegerField(default=0)
    dns_failures = models.PositiveIntegerField(default=0)
    # Watchdogs: this node's last HA tick, the last signed request the peer
    # made here, and the peer's own status from its last ping answer.
    last_tick_at = models.DateTimeField(null=True, blank=True)
    last_peer_seen_at = models.DateTimeField(null=True, blank=True)
    peer_info = models.JSONField(default=dict, blank=True)
    # Standby, connector mode: what the connector process reports
    # (management command ha_connector, its own container).
    connector_state = models.JSONField(default=dict, blank=True)
    connector_seen_at = models.DateTimeField(null=True, blank=True)
    # "Test takeover": run the connector until then without taking over, so
    # it learns the tunnel's routes and proves the token works.
    connector_test_until = models.DateTimeField(null=True, blank=True)
    # Primary: the open one-time pairing (lookup id, sealed bundle, expiry).
    # The code itself is never stored, so this alone can't open the bundle.
    pairing = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f"HANodeConfig ({self.state})"


class AchievementSnapshot(models.Model):
    """Per-user precomputed Achievements payload (Data → Achievements).

    Same idea as StatsSnapshot — the page serves stored JSON instantly — but a
    separate row with its own status, because the road-coverage phase is far
    heavier than the stats compute and runs on its own job and advisory lock
    (achievement_tasks.py). Derived ⇒ excluded from backups.
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='achievement_snapshot')
    payload_json = models.JSONField(default=dict, blank=True)
    # Last road-coverage result + the fingerprint it was computed for, so a
    # rescan with no new ground and no new road data skips that phase.
    roads_json = models.JSONField(default=dict, blank=True)
    roads_fingerprint = models.CharField(max_length=100, blank=True, default='')
    status = models.CharField(max_length=20, default='idle')  # idle|running|done|error|stopped
    stage = models.CharField(max_length=120, blank=True, default='')
    pct = models.FloatField(default=0)
    error = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    computed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"AchievementSnapshot {self.user_id} ({self.status})"


class AchievementUnlock(models.Model):
    """One badge tier a user has earned, with when.

    Kept across rescans so "recently unlocked" and the milestone timeline have
    a history; back-dated on first unlock where the metric has a natural
    first-reached time. Derived ⇒ excluded from backups (a restore simply
    re-derives them on the next scan).
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='achievement_unlocks')
    badge_id = models.CharField(max_length=60)
    tier = models.SmallIntegerField()  # 1 bronze, 2 silver, 3 gold, 4 platinum
    unlocked_at = models.DateTimeField()
    value = models.FloatField(default=0)

    class Meta:
        unique_together = [('user', 'badge_id', 'tier')]

    def __str__(self):
        return f"{self.user_id}:{self.badge_id}:{self.tier}"


class AccessLog(models.Model):
    """One row per HTTP request — the admin panel's traffic/IP-access log.

    High volume: written by the batched background writer (log_writer.py) from
    RequestLoggingMiddleware, and pruned by log_cleanup_tasks after
    SiteConfig.access_log_retention_days. Operational data — excluded from backups.
    """
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='access_logs')
    path = models.CharField(max_length=500)
    method = models.CharField(max_length=10)
    user_agent = models.TextField(blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    response_ms = models.PositiveIntegerField(null=True, blank=True)
    timestamp = models.DateTimeField(db_index=True)
    # Classified at write time by client_classify (migration 0134). Rows logged
    # before then have a blank client_kind: the admin panel calls them
    # unclassified rather than rewriting a large table at container start.
    client_kind = models.CharField(max_length=8, blank=True, default='')   # browser/app/bot/script
    client_name = models.CharField(max_length=60, blank=True, default='')  # 'Googlebot', 'curl', 'Roamly app'
    bot_category = models.CharField(max_length=10, blank=True, default='')  # search/ai/seo/social/monitor/scanner/other
    # External Referer host only (never the path or query), blank for direct
    # traffic and same-site navigation; utm_source from the query string.
    referrer_domain = models.CharField(max_length=253, blank=True, default='')
    utm_source = models.CharField(max_length=100, blank=True, default='')
    # The URL pattern that matched ('api/locations/<int:location_id>/'), so the
    # performance card can group requests without one row per id. Blank on 404s.
    route = models.CharField(max_length=200, blank=True, default='')
    # X-Roamly-Version, sent by the Android app.
    app_version = models.CharField(max_length=20, blank=True, default='')
    # A path only a vulnerability scanner asks for (/wp-login.php, /.env ...).
    probe = models.BooleanField(default=False)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['ip_address', '-timestamp'], name='tracker_alog_ip_idx'),
            models.Index(fields=['user', '-timestamp'], name='tracker_alog_user_idx'),
        ]

    def __str__(self):
        return f"{self.method} {self.path} {self.status_code} @ {self.timestamp}"


class ActionLog(models.Model):
    """Significant events — logins/signups, server errors, admin ops, deletions.

    Low volume, high value: kept long-term (SiteConfig.event_log_retention_days,
    default 0 = forever). Error rows carry the traceback in `description`.
    Operational data — excluded from backups.
    """
    ACTION_CHOICES = [
        ('login', 'Login'),
        ('logout', 'Logout'),
        ('signup', 'Signup'),
        ('login_fail', 'Login failed'),
        ('error', 'Server error'),
        ('import', 'Import data'),
        ('delete_data', 'Delete location data'),
        ('delete_account', 'Delete account'),
        ('admin_toggle', 'Admin toggle'),
        ('admin_edit_user', 'Admin edited user'),
        ('admin_delete_user', 'Admin deleted user'),
        ('custom_js_save', 'Custom JS saved'),
        ('api_key_create', 'API key created'),
        ('api_key_delete', 'API key deleted'),
        ('totp_enable', 'TOTP enabled'),
        ('totp_disable', 'TOTP disabled'),
        ('totp_regen_backup', 'TOTP backup codes regenerated'),
        ('trip_invite', 'Adventure invitation sent'),
        ('trip_join', 'Adventure invitation accepted'),
        ('device_revoke', 'Trusted device revoked'),
        ('share_create', 'Location share link created'),
        ('share_revoke', 'Location share link revoked'),
        ('other', 'Other'),
    ]
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='action_logs')
    action = models.CharField(max_length=30, choices=ACTION_CHOICES, db_index=True)
    description = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    timestamp = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.action} by {self.user_id} @ {self.timestamp}"


class DailyLogRollup(models.Model):
    """Per-day aggregate of log activity — kept forever, powers long-range graphs.

    Computed by log_cleanup_tasks *before* raw rows are pruned, so the analytics
    time series survives even after AccessLog/ActionLog rows are deleted. Tiny
    (one row per day). Operational data — excluded from backups.
    """
    date = models.DateField(unique=True, db_index=True)
    requests = models.PositiveIntegerField(default=0)
    unique_ips = models.PositiveIntegerField(default=0)
    unique_users = models.PositiveIntegerField(default=0)
    logins = models.PositiveIntegerField(default=0)
    signups = models.PositiveIntegerField(default=0)
    errors = models.PositiveIntegerField(default=0)
    # Added in 0134 (bots) and 0135 (uploads); 0 on days rolled up before then.
    bot_requests = models.PositiveIntegerField(default=0)
    upload_batches = models.PositiveIntegerField(default=0)
    upload_points = models.PositiveIntegerField(default=0)   # points stored (new rows)
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date']

    def __str__(self):
        return f"Rollup {self.date}: {self.requests} req"


class UploadBatch(models.Model):
    """One point upload: a call to /api/push/, /api/push/batch/,
    /api/hw/upload/ or /api/cells/push/, successful or not.

    Written by RequestLoggingMiddleware through the batched log writer, from
    the counts the view leaves on ``request._upload_stats`` plus the status,
    timing and size only the middleware knows, so a 401 or a 503 is logged as
    well as a success. Pruned with the access log
    (SiteConfig.access_log_retention_days); deleted with the account.
    Operational data — excluded from backups and from HA replication.
    """
    ENDPOINT_CHOICES = [
        ('push', 'Single point'),
        ('batch', 'Batch'),
        ('hw', 'Hardware tracker'),
        ('cells', 'Cell samples'),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='upload_batches')
    endpoint = models.CharField(max_length=8, choices=ENDPOINT_CHOICES)
    devices = models.CharField(max_length=200, blank=True)   # device ids in the batch, comma-joined
    submitted = models.PositiveIntegerField(default=0)       # points in the request
    stored = models.PositiveIntegerField(null=True, blank=True)       # new rows written (None = unknown)
    duplicates = models.PositiveIntegerField(null=True, blank=True)   # already on the server
    rejected = models.PositiveIntegerField(default=0)        # points no retry can store
    oldest_point = models.DateTimeField(null=True, blank=True)
    newest_point = models.DateTimeField(null=True, blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    response_ms = models.PositiveIntegerField(null=True, blank=True)
    bytes = models.PositiveIntegerField(null=True, blank=True)        # request body as sent
    gzip = models.BooleanField(default=False)
    client_name = models.CharField(max_length=60, blank=True)
    app_version = models.CharField(max_length=20, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    timestamp = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['user', '-timestamp'], name='tracker_upl_user_idx'),
        ]

    def __str__(self):
        return f"{self.endpoint} {self.submitted} pts @ {self.timestamp}"


# ── Health Connect ────────────────────────────────────────────────────────────
# Steps / distance / calories read from Android Health Connect, plus manually
# imported exercise sessions. Deliberately isolated: nothing in the tracking,
# stats, visits or distance pipeline reads these tables, and they read nothing
# from it. Health works on an account that never enabled GPS tracking at all,
# which is why neither model has a Device FK.
#
# Both are non-spatial, so unlike Location/Visit/Boundary they are defined once
# rather than behind the HAS_POSTGIS branch — that split exists only to keep a
# geometry column and its GiST index off SQLite.

HEALTH_KINDS = [
    ('steps', 'Steps'),
    ('distance', 'Distance'),
    ('calories_active', 'Active calories'),
    ('calories_total', 'Total calories'),
]


class HealthSample(models.Model):
    """One raw Health Connect record.

    Stored raw rather than pre-aggregated so the day view can show *when* the
    user was moving, not just a daily total.

    ``external_id`` is the source's own stable id for the record, which makes
    ingest idempotent under ``bulk_create(ignore_conflicts=True)`` against the
    unique constraint — the same dedupe strategy push_location_batch uses on
    Location. For Health Connect that is its record UUID; Zepp has no such id, so
    it gets a deterministic key synthesised from the day and segment
    (``zepp:steps:2026-08-27:540``), which means a re-sync of the same day
    updates rather than duplicates. The column was called ``hc_id`` when Health
    Connect was the only source; the wire format still accepts that name, since
    app builds predating the rename are already in the wild.

    ``source`` matters more than it looks: several apps (the phone's own step
    counter, Fitbit, Samsung Health, Strava) all write overlapping records for
    the same walk. Health Connect's aggregate() API dedupes them against a user
    priority list; raw records carry no such dedupe, so summing across sources
    inflates a day's steps several times over. Within one package records are
    non-overlapping, so the read path sums per-source and then picks one source
    per (day, metric) — see _health_daily_totals in views.py.

    ``device_id`` is a plain CharField, NOT a Device FK: health must work for an
    account that never enabled tracking. It exists from the first migration
    because two phones on one account produce distinct record ids for the same steps
    from the same source package, and that cannot be backfilled later.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='health_samples')
    kind = models.CharField(max_length=16, choices=HEALTH_KINDS)
    value = models.FloatField()  # count / metres / kilocalories, per `kind`
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    # HC startZoneOffset.totalSeconds — recorded so a future "use the timezone I
    # was actually in" option doesn't require re-syncing the whole history.
    zone_offset_seconds = models.IntegerField(null=True, blank=True)
    source = models.CharField(max_length=128, blank=True, default='')
    device_id = models.CharField(max_length=100, blank=True, default='')
    external_id = models.CharField(max_length=120)
    last_modified = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Deliberately NO `ordering`. Django appends Meta.ordering columns to the
        # GROUP BY of a .values().annotate() aggregation, which would shatter the
        # daily rollup into one group per row. Order explicitly at each call site.
        unique_together = ['user', 'external_id']
        indexes = [
            models.Index(fields=['user', 'kind', 'start_time'], name='tracker_hs_user_kind_idx'),
            models.Index(fields=['user', '-start_time'], name='tracker_hs_user_start_idx'),
        ]

    def __str__(self):
        return f"{self.kind}={self.value} @ {self.start_time}"


class HealthWorkout(models.Model):
    """An exercise session the user explicitly chose to import.

    Deliberately manual — the app lists Health Connect sessions and the user taps
    Import on the ones worth keeping, rather than a heuristic deciding which
    sessions "look real" on their behalf.

    Totals are denormalised, computed on the phone at import time via Health
    Connect's aggregate() over the session window. They are NOT recomputed from
    HealthSample: steps aren't recorded for a bike ride, the user may not have
    granted every metric permission, and a session can predate the sample sync
    window — so a server-side recomputation would quietly report zeros.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='health_workouts')
    external_id = models.CharField(max_length=120)
    source = models.CharField(max_length=128, blank=True, default='')
    device_id = models.CharField(max_length=100, blank=True, default='')
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    zone_offset_seconds = models.IntegerField(null=True, blank=True)
    # Both the raw HC constant (fidelity) and a resolved slug (display), so
    # neither the server nor the web page has to carry Google's enum table.
    exercise_type = models.IntegerField(default=0)
    exercise_slug = models.CharField(max_length=40, blank=True, default='')
    title = models.CharField(max_length=200, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    duration_s = models.IntegerField(default=0)
    steps = models.IntegerField(null=True, blank=True)
    distance_m = models.FloatField(null=True, blank=True)
    calories_kcal = models.FloatField(null=True, blank=True)
    avg_heart_rate = models.FloatField(null=True, blank=True)
    imported_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'external_id']
        indexes = [
            models.Index(fields=['user', '-start_time'], name='tracker_hw_user_start_idx'),
        ]

    def __str__(self):
        return f"{self.exercise_slug or 'workout'} @ {self.start_time}"


# ── Activity recording ───────────────────────────────────────────────────────
# A deliberately recorded ride / walk / run: the user taps Start, the phone
# captures at ~2s instead of the background interval, and Stop saves the envelope.
#
# An Activity recorded by the current phone app carries its OWN track
# (ActivityTrack, below): the phone records at 1 Hz into a private buffer and
# uploads the whole raw track once, at Stop, the way Strava uploads a file. The
# server keeps that raw track untouched and derives a cleaned + smoothed version
# from it (tracker/activity_track.py), so the algorithm can improve later and
# every ride re-smooths itself.
#
# Activities recorded before that (and any whose track never arrived) have no
# ActivityTrack and fall back to the original design: the track is derived from
# Location by (device, start_time, end_time), exactly as Adventure.locations
# does. Both paths go through the same clean -> smooth -> stats pipeline.
#
# There is still no grouping FK on Location. It is queried from ~75 places
# across the app, and a per-point activity column would be stale on backlog
# replay regardless: bulk_create(ignore_conflicts=True) *skips* a re-pushed
# point rather than updating it. A thinned copy of a recorded track is mirrored
# INTO Location on upload, so the ride still shows on the normal map and counts
# in history — those rows are ordinary fixes, and deleting the activity leaves
# them in place.
#
# Non-spatial — defined once rather than behind the HAS_POSTGIS branch, like
# the health models.

ACTIVITY_KINDS = [
    ('ride', 'Ride'),
    ('run', 'Run'),
    ('walk', 'Walk'),
    ('hike', 'Hike'),
    ('row', 'Row'),
    ('other', 'Other'),
]


class Activity(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='activities')
    # Both FKs earn their place: `user` for the list query and ownership, `device`
    # because that is what the track derives from. device.user == user is enforced
    # at creation.
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name='activities')
    # Phone-minted UUID, unique per user. This is the idempotency key: a
    # WorkManager retry of a save that actually succeeded costs nothing. Same role
    # HealthWorkout.external_id plays for the import path.
    client_id = models.CharField(max_length=64)
    kind = models.CharField(max_length=16, choices=ACTIVITY_KINDS, default='other')
    title = models.CharField(max_length=200, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    # Cached derived stats. NULL means "never computed" — the first read computes
    # them, so an Activity can legitimately be saved before its points arrive.
    distance_km = models.FloatField(null=True, blank=True)
    moving_seconds = models.IntegerField(null=True, blank=True)
    elapsed_seconds = models.IntegerField(default=0)
    avg_speed_kmh = models.FloatField(null=True, blank=True)
    max_speed_kmh = models.FloatField(null=True, blank=True)
    point_count = models.IntegerField(default=0)
    stats_computed_at = models.DateTimeField(null=True, blank=True)
    # Staleness key: how many Location rows were in the window when the stats were
    # computed. The phone uploads offline-first, so points routinely land *after*
    # the Activity row — a read compares this against a live COUNT and recomputes
    # when they differ. No coordination, no background job, no second source of
    # truth. (Once past _ACTIVITY_SETTLE_S the check stops, so a long history of
    # rides doesn't pay a COUNT per row forever.)
    stats_point_count = models.IntegerField(default=0)
    # activity_track.ALGO_VERSION the stats were computed under. A mismatch
    # recomputes on the next read, so improving the smoother re-scores every
    # ride without a migration or a background job.
    stats_algo_version = models.IntegerField(default=0)
    elevation_gain_m = models.FloatField(null=True, blank=True)
    elevation_loss_m = models.FloatField(null=True, blank=True)

    # ── Edits (an overlay; the recording and history are never rewritten) ──
    # What the phone actually recorded. start_time/end_time are the *edited*
    # window and may be cropped inside this or expanded past it, where ordinary
    # history fills in. NULL for activities without a dedicated track.
    recorded_start = models.DateTimeField(null=True, blank=True)
    recorded_end = models.DateTimeField(null=True, blank=True)
    # [[start_s, end_s, keep], ...] epoch seconds: the recorder was paused. keep
    # means "use my normal tracking for this stretch", otherwise it is a gap.
    pauses = models.JSONField(default=list, blank=True)
    # [[start_s, end_s], ...] epoch seconds: sections the user cut out.
    cuts = models.JSONField(default=list, blank=True)
    # Bumped by every edit or restore. Part of every cache key for this
    # activity, so an edit is never served stale (stats_computed_at alone is a
    # whole second wide and does not move on a rename).
    revision = models.IntegerField(default=0)

    class Meta:
        unique_together = ['user', 'client_id']
        indexes = [
            models.Index(fields=['user', '-start_time'], name='tracker_act_user_start_idx'),
        ]
        ordering = ['-start_time']

    def __str__(self):
        return f"{self.kind} @ {self.start_time}"

    @property
    def locations(self):
        """The track, derived on demand and never stored. Mirrors Adventure.locations.

        Ordered by ``(timestamp, id)`` rather than timestamp alone: imported
        history gets ids in file order, which need not match time order, so a bare
        timestamp sort leaves same-second fixes in an arbitrary sequence — the same
        trap transport_tasks documents for its own paging cursor.
        """
        return Location.objects.filter(
            device=self.device,
            timestamp__gte=self.start_time,
            timestamp__lte=self.end_time,
        ).order_by('timestamp', 'id')


class ActivityVersion(models.Model):
    """One earlier state of an edited Activity, kept so any edit can be undone.

    ``snapshot`` holds the editable fields as they were *before* the edit
    (title, notes, kind, start/end as ISO strings, cuts) plus the figures they
    produced, for the version list. The recording itself needs no copy: it is
    never modified, so restoring a snapshot reproduces that version exactly.
    """
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='versions')
    number = models.IntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    # 'edit' (saved before an edit) or 'restore' (saved before restoring another).
    reason = models.CharField(max_length=16, default='edit')
    snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ['-number']
        unique_together = ['activity', 'number']

    def __str__(self):
        return f"v{self.number} of activity {self.activity_id}"


class ActivityPhoto(models.Model):
    """A photo the user added to a recorded activity. Stored upright and without
    metadata (trip_blog.process_photo); see activity_photos.py."""
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='photos')
    image = models.ImageField(upload_to='activities/')
    thumbnail = models.ImageField(upload_to='activities/thumbs/', null=True, blank=True)
    caption = models.CharField(max_length=300, blank=True, default='')
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f"Photo {self.order} on activity {self.activity_id}"


class ActivityShare(models.Model):
    """A public link to one activity. The token is the credential; see
    activity_share.py for what it opens. Like LocationShare it is not backed up:
    a restore must not bring a link back to life."""
    activity = models.ForeignKey(Activity, on_delete=models.CASCADE, related_name='shares')
    token = models.CharField(max_length=64, unique=True)
    # NULL = until turned off.
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def is_active(self):
        return (self.revoked_at is None
                and (self.expires_at is None or self.expires_at > timezone.now())
                and self.activity.user.is_active)

    def __str__(self):
        return f"Link to activity {self.activity_id}"


class ActivityTrack(models.Model):
    """The raw recorded track of one Activity, as uploaded by the phone.

    Stored as one gzipped-JSON blob rather than a row per point: a 10-hour ride
    at 1 Hz is ~36k fixes that are only ever read together, so a blob is one row
    to fetch, one value to back up, and no table that grows by tens of
    thousands of rows per ride. Rows are ``[t_ms, lat, lon, alt, acc, spd]``
    (alt/acc/spd may be null).

    ``raw`` is the record and is never rewritten except by appending chunks.
    ``smoothed`` is a cache of activity_track's output, keyed by
    ``algo_version`` — a mismatch means "recompute".
    """
    activity = models.OneToOneField(Activity, on_delete=models.CASCADE, related_name='track')
    raw = models.BinaryField(default=b'')
    raw_count = models.IntegerField(default=0)
    # Highest chunk index stored, so a retried chunk upload is a no-op rather
    # than a duplicated stretch of track.
    chunks_received = models.IntegerField(default=0)
    # True once the phone has sent its final chunk. Stats and the history
    # mirror wait for it, so a half-uploaded ride is never scored.
    complete = models.BooleanField(default=False)
    smoothed = models.BinaryField(null=True, blank=True)
    algo_version = models.IntegerField(default=0)
    mirrored = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"track of {self.activity_id} ({self.raw_count} pts)"


class FamilyCircle(models.Model):
    """A mutual location-sharing group ("Family Circle") — the self-hosted
    answer to Life360/Paralino. Every accepted member with share_location on
    sees every other's live location (see FamilyMembership), and any accepted
    member can create shared FamilyPlace geofences and their own enter/exit
    FamilyPlaceAlert subscriptions.

    Deliberately not built on Adventure/AdventureMember: an Adventure is a
    time-bounded journey with an owner-chosen window, while a circle is
    open-ended and every member is a peer. It does reuse that model's
    hard-won consent shape — see FamilyMembership.
    """
    name = models.CharField(max_length=200)
    creator = models.ForeignKey(User, on_delete=models.CASCADE, related_name='family_circles_created')
    # Lazily minted, same shape as Adventure.invite_token — join is by link
    # only, never by unilateral username-add (see FamilyMembership).
    invite_token = models.CharField(max_length=32, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class FamilyMembership(models.Model):
    """Membership in a FamilyCircle — a direct structural copy of
    AdventureMember's consent model (migration 0082), for the same reason
    that one exists: a circle publishes every member's live location, so
    membership must never be creatable unilaterally by another member, and
    accepting an invite must not by itself mean "broadcast my location".

    There is deliberately no "add by username" path (mirroring the fact that
    one is exactly what AdventureMember's old unbounded-disclosure bug was
    built on) — the only way in is FamilyCircle.invite_token.
    """
    ROLE_CHOICES = [('creator', 'Creator'), ('member', 'Member')]
    circle = models.ForeignKey(FamilyCircle, on_delete=models.CASCADE, related_name='members')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='family_memberships')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='member')
    joined_at = models.DateTimeField(auto_now_add=True)
    # NULL = invited, not yet accepted. Nothing about this member — location,
    # membership listing beyond "pending" — is visible to the rest of the
    # circle until this is set, via a POST-gated join page that explains what
    # accepting means (never a state-changing GET).
    accepted_at = models.DateTimeField(null=True, blank=True)
    # Accepting an invite is not by itself consent to broadcast a live
    # position — a separate, always-revisable switch. Also gates whether the
    # geofence checker evaluates this member at all (tracker/family_tasks.py).
    share_location = models.BooleanField(default=False)

    class Meta:
        unique_together = ['circle', 'user']

    @property
    def is_accepted(self):
        return self.accepted_at is not None

    def __str__(self):
        return f"{self.user.username} in {self.circle.name}"


class FamilyPlace(models.Model):
    """A named geofence shared across a FamilyCircle — e.g. "School", "Home".

    Deliberately not CustomPlace: that model is private/per-user and every
    existing consumer (_find_nearby_locations, _place_membership, search,
    the data table) assumes single-owner semantics. Self-serve circle
    membership (any accepted member may create/edit) makes a shared,
    circle-scoped place a different enough shape to warrant its own model
    rather than threading a nullable circle FK through code that was never
    written to expect shared visibility.
    """
    circle = models.ForeignKey(FamilyCircle, on_delete=models.CASCADE, related_name='places')
    # Attribution only — the place persists if its creator later leaves the
    # circle, exactly as AdventureBlurb.author persists past a departed member.
    creator = models.ForeignKey(User, on_delete=models.CASCADE, related_name='family_places_created')
    name = models.CharField(max_length=200)
    latitude = models.FloatField()
    longitude = models.FloatField()
    radius_m = models.FloatField(default=150)
    color = models.CharField(max_length=20, blank=True)  # auto-assigned from the clay palette
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        indexes = [models.Index(fields=['circle'], name='tracker_famplace_circle_idx')]

    def __str__(self):
        return f"{self.name} ({self.circle.name})"


class FamilyPlaceAlert(models.Model):
    """One member's own subscription to be notified when someone enters or
    exits a FamilyPlace. Self-serve, per requirement: any accepted circle
    member configures their own alerts, independent of who created the place.
    """
    place = models.ForeignKey(FamilyPlace, on_delete=models.CASCADE, related_name='alerts')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='family_place_alerts')
    on_enter = models.BooleanField(default=True)
    on_exit = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['place', 'user']

    def __str__(self):
        return f"{self.user.username} <- {self.place.name}"


class FamilyMemberPlaceState(models.Model):
    """Was this member last seen inside this place? The transition-state
    cache tracker/family_tasks.py compares each new fix against, so an
    enter/exit can be told apart from "still inside" / "still outside".

    A derived cache, not user content it can't reconstruct from Location —
    excluded from backups (like StatsSnapshot/fog:{user}); a restore simply
    lets the next push reseed it silently, the same "first observation is not
    a transition" rule a brand-new row gets.
    """
    place = models.ForeignKey(FamilyPlace, on_delete=models.CASCADE, related_name='member_states')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='family_place_states')
    is_inside = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['place', 'user']


class FamilyPushToken(models.Model):
    """One registered Firebase Cloud Messaging token for one app install.

    Not an FK to Device: token registration (on app launch) can race ahead of
    the first location push that lazily creates a Device row, and a
    family-only member may never enable GPS tracking at all.

    A live per-device credential, not user content — excluded from backups,
    the same tier as APIKey.key.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='family_push_tokens')
    token = models.CharField(max_length=255, unique=True)
    device_label = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=200, blank=True, default='')

    def __str__(self):
        return f"{self.user.username} push token"


class LocationShare(models.Model):
    """A link that exposes a slice of one user's track to anyone who has it.

    The token IS the credential — the same trust model as ``Adventure.invite_token``
    and ``UserProfile.email_unsub_token`` — so there is no login on the viewing
    side and the page must never expose anything beyond the track itself.

    Temporary and permanent are one code path, not two: a permanent share is
    simply one with no ``expires_at``. That is only safe because revocation
    exists, which is why the management UI is not optional here.

    ``window_hours`` is what bounds the disclosure. A link shares "the last N
    hours", evaluated when it is opened, not a fixed date range — so a permanent
    "watch me get there" link keeps working for the next trip without ever
    exposing history from before it.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='location_shares')
    token = models.CharField(max_length=64, unique=True, db_index=True)
    label = models.CharField(max_length=120, blank=True)
    # NULL = every device this user owns.
    device = models.ForeignKey('Device', on_delete=models.CASCADE, null=True, blank=True,
                               related_name='location_shares')
    window_hours = models.IntegerField(default=24)
    # NULL = permanent (until revoked).
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_viewed_at = models.DateTimeField(null=True, blank=True)
    view_count = models.IntegerField(default=0)

    # Access control. ``pin_hash`` blank = no PIN. With ``require_login`` AND a
    # PIN, the PIN is asked once per account and remembered (LocationShareGrant).
    require_login = models.BooleanField(default=False)
    pin_hash = models.CharField(max_length=128, blank=True, default='')
    # Hours the viewer may pick between; 0 = "live only" (no history). Always
    # a subset of what the sharer ticked — the data API rejects anything else.
    allowed_windows = models.JSONField(default=list, blank=True)
    default_window_hours = models.IntegerField(default=0)
    view_style = models.CharField(max_length=8, default='lines')  # lines | dots | both

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', '-created_at'], name='tracker_share_user_idx')]

    @property
    def has_pin(self):
        return bool(self.pin_hash)

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = secrets.token_urlsafe(32)
        super().save(*args, **kwargs)

    @property
    def is_active(self):
        if self.revoked_at:
            return False
        if self.expires_at and self.expires_at <= timezone.now():
            return False
        return True

    @property
    def is_permanent(self):
        return self.expires_at is None

    def __str__(self):
        return f"share {self.token[:8]}… for {self.user.username}"


class LocationShareGrant(models.Model):
    """An account that has entered a login+PIN share's PIN once."""
    share = models.ForeignKey(LocationShare, on_delete=models.CASCADE, related_name='grants')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='location_share_grants')
    granted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['share', 'user']


class LocationShareView(models.Model):
    """One visit to a share link (username, if signed in, and time). Deduped at
    write time so a viewer leaving the tab open does not flood the log. No IP."""
    share = models.ForeignKey(LocationShare, on_delete=models.CASCADE, related_name='views')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='+')
    viewed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-viewed_at']
        indexes = [models.Index(fields=['share', '-viewed_at'], name='tracker_shview_idx')]


# ─────────────────────────────────────────────────────────────────────────────
# Cell coverage
#
# Which cell towers the phone camps on, per SIM, with signal strength and band.
# Roamly otherwise knows where you were but nothing about how you were
# connected. Structurally this is Health Connect, not a Location extension: an
# optional, separately-permissioned, off-by-default stream with its own table,
# endpoint, cache generation, upload path and backup section.
#
# ONE TABLE, AND NO DERIVED-TOWER TABLE. A tower is a GROUP BY over these rows
# (signal-weighted centroid, first/last seen, sample count) — see
# views.cell_towers_api — so it can never drift from the samples and needs no
# rebuild job. A second table would be a cache with no invalidation story.
#
# Non-spatial, and therefore defined once rather than behind the HAS_POSTGIS
# branch: that split exists only to keep a geometry column and its GiST index
# off SQLite, and nothing here queries spatially — the tower layer is all-time
# and sparse, the sample layer is date-ranged like track_api, not viewport
# driven. If a viewport-driven cell layer is ever wanted, THAT is the moment a
# geography column and the dual definition earn their cost.
#
# VOLUME IS BY DESIGN. An ungated scan (serving + neighbours, dual SIM, at the
# 30s capture interval) is ~29,000 rows/day — 10x Location itself, for a
# feature that is off by default. The phone gates hard before writing anything:
# a 60s scan floor decoupled from the capture interval, then per-cell "the
# identity changed, OR you moved 150m, OR a heartbeat elapsed" (see
# tracking/CellScanner.kt). That lands at ~1,500-2,300 rows/day, under what
# Location already produces. Do not read the size of this table as a bug.

CELL_RATS = [
    ('lte', 'LTE'),
    ('nr', '5G NR'),
    ('wcdma', 'WCDMA'),
    ('gsm', 'GSM'),
]

CELL_ROLES = [
    ('serving', 'Serving'),
    ('secondary', 'Secondary serving'),
    ('neighbour', 'Neighbour'),
]


class CellSample(models.Model):
    """One observation of one cell tower from one position."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='cell_samples')
    # A plain CharField, not a Device FK — same reasoning as HealthSample's:
    # the identifier is whatever the phone reported, and a cell sample must not
    # depend on a Device row existing.
    device_id = models.CharField(max_length=100, blank=True, default='')
    # Phone-minted idempotency key (Activity's client_id pattern). The uploader
    # re-sends routinely — the 4xx single-point fallback and the replace=true
    # wedged-backlog recovery both do — and retrofitting uniqueness onto a
    # table that already has duplicates is far worse than paying for it now.
    client_id = models.CharField(max_length=32)
    timestamp = models.DateTimeField()
    # Position of the GPS fix this reading was taken alongside.
    latitude = models.FloatField()
    longitude = models.FloatField()
    accuracy = models.FloatField(null=True, blank=True)
    rat = models.CharField(max_length=8, choices=CELL_RATS)
    role = models.CharField(max_length=10, choices=CELL_ROLES)
    # -1 = unknown, which is what a phone reports when READ_PHONE_STATE was
    # declined: the feature degrades to the default subscription rather than
    # breaking. Subscription id is deliberately NOT stored — it is unstable
    # across SIM re-insertion and eSIM reprovisioning, so it would fragment a
    # tower's history. IMSI/ICCID/IMEI are never read at all.
    sim_slot = models.SmallIntegerField(default=-1)
    carrier = models.CharField(max_length=64, blank=True, default='')
    mcc = models.CharField(max_length=3, blank=True, default='')
    mnc = models.CharField(max_length=3, blank=True, default='')
    tac = models.IntegerField(null=True, blank=True)      # TAC / LAC
    cid = models.BigIntegerField(null=True, blank=True)   # CI / NCI / CID — the global id
    pci = models.IntegerField(null=True, blank=True)      # PCI / PSC / BSIC
    earfcn = models.IntegerField(null=True, blank=True)   # EARFCN / NRARFCN / UARFCN / ARFCN
    # API 30+ only (CellIdentityLte.getBands()). NULL on 26-29, where earfcn is
    # kept instead — an ARFCN->band lookup table is ~50 rows of hand
    # transcribed 3GPP data that goes stale with every new allocation, for a
    # cosmetic label. Honest beats fabricated.
    band = models.SmallIntegerField(null=True, blank=True)
    dbm = models.SmallIntegerField(null=True, blank=True)   # RSRP / SS-RSRP / RSCP / RSSI
    asu = models.SmallIntegerField(null=True, blank=True)
    level = models.SmallIntegerField(null=True, blank=True)  # 0-4 bars; always available
    rsrq = models.SmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Deliberately NO `ordering`, for the reason HealthSample.Meta
        # documents — and it bites harder here, because the tower view IS a
        # .values().annotate(): Django appends Meta.ordering columns to the
        # GROUP BY, which would shatter the aggregation into one group per row.
        unique_together = ['user', 'client_id']
        indexes = [
            # ASCENDING, matching how the sample layer reads it. A btree on
            # ('user', '-timestamp') serves neither (user ASC, ts ASC) nor
            # (user ASC, ts DESC) — the tracker_loc_dev_ts_idx lesson from
            # migration 0083.
            models.Index(fields=['user', 'timestamp'], name='tracker_cs_user_ts_idx'),
            # The tower aggregation's grouping key, in the same column order.
            # That is what makes the GROUP BY a grouped index scan rather than
            # a hash aggregate over the user's whole history.
            models.Index(fields=['user', 'mcc', 'mnc', 'tac', 'cid'], name='tracker_cs_user_cell_idx'),
        ]

    def __str__(self):
        return f"{self.rat} {self.mcc}-{self.mnc}/{self.tac}/{self.cid} @ {self.timestamp}"


class BatterySample(models.Model):
    """One battery snapshot from the Android app (Settings → GPS → "Log battery
    use", off by default), taken during an upload run the phone was making anyway.

    The phone-wide columns (level, charge counter, current) say how fast the
    battery drained; ``app`` holds Roamly's own cumulative counters (CPU, GPS,
    wakelock and radio time from Android's per-app health stats, network bytes)
    and ``settings`` the tracking settings in effect, so consecutive samples can
    be turned into "this many mAh an hour at these settings". Counters are
    stored raw and cumulative; ``battery_analysis`` takes the deltas.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='battery_samples')
    # Plain CharField like CellSample: whatever the phone reported.
    device_id = models.CharField(max_length=100, blank=True, default='')
    # Phone-minted idempotency key; the phone re-sends a batch it got no answer for.
    client_id = models.CharField(max_length=40)
    timestamp = models.DateTimeField()
    level = models.FloatField(null=True, blank=True)                 # percent
    status = models.CharField(max_length=16, blank=True, default='')  # charging/discharging/full/not_charging
    plugged = models.CharField(max_length=10, blank=True, default='')  # ac/usb/wireless/dock, blank on battery
    temperature_c = models.FloatField(null=True, blank=True)
    voltage_mv = models.IntegerField(null=True, blank=True)
    # As the phone reports them: units and sign vary by manufacturer (µA on
    # most, mA on some), so they are kept raw and normalised when read.
    current_now = models.BigIntegerField(null=True, blank=True)
    current_avg = models.BigIntegerField(null=True, blank=True)
    charge_counter_uah = models.BigIntegerField(null=True, blank=True)
    energy_nwh = models.BigIntegerField(null=True, blank=True)
    screen_on = models.BooleanField(null=True, blank=True)
    power_save = models.BooleanField(null=True, blank=True)
    device_idle = models.BooleanField(null=True, blank=True)
    app_version = models.CharField(max_length=20, blank=True, default='')
    device = models.JSONField(default=dict, blank=True)    # model, Android version, standby bucket, exemption
    app = models.JSONField(default=dict, blank=True)       # Roamly's own cumulative counters
    settings = models.JSONField(default=dict, blank=True)  # tracking settings at sample time
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'client_id']
        indexes = [
            models.Index(fields=['user', 'device_id', 'timestamp'], name='tracker_bat_user_dev_ts_idx'),
        ]

    def __str__(self):
        return f"{self.device_id} {self.level}% @ {self.timestamp}"


class HardwareTracker(models.Model):
    """A paired Roamly hardware tracker (the ESP32 + GPS device in /trackerhw).

    Not a new kind of location source: its points land in ``Location`` under an
    ordinary ``Device``, so the map, stats and backups need nothing new. This row
    is only the *pairing* — which key the tracker authenticates with, and the
    last status it reported, for Settings to show.

    It owns its own ``APIKey`` rather than sharing the account's app key, so
    unpairing one tracker revokes exactly that tracker and nothing else.
    ``app_api_key`` excludes these keys for the same reason: it hands the phone
    the account's *oldest* key, and a phone that adopted a tracker's key would
    stop tracking the moment the tracker was unpaired.

    Operational/pairing state ⇒ excluded from backups (a restore re-mints API
    keys anyway, so a tracker re-pairs after one regardless).
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='hardware_trackers')
    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name='hardware_tracker')
    api_key = models.OneToOneField(APIKey, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='hardware_tracker')
    # The ESP32's factory MAC, upper-case hex without separators. Stable across
    # reflashes, so re-pairing the same board reuses this row and its Device.
    hw_id = models.CharField(max_length=32)
    model = models.CharField(max_length=64, blank=True)
    firmware = models.CharField(max_length=32, blank=True)
    paired_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_upload_at = models.DateTimeField(null=True, blank=True)
    # Whatever the tracker last reported about itself (battery, points still
    # stored on it, uptime...). Display-only; nothing reads it for logic.
    last_status = models.JSONField(default=dict, blank=True)
    points_uploaded = models.PositiveBigIntegerField(default=0)

    class Meta:
        unique_together = ['user', 'hw_id']
        ordering = ['-paired_at']

    def __str__(self):
        return f"{self.device} ({self.hw_id})"


FLIGHT_SEAT_CLASSES = [
    ('economy', 'Economy'), ('premium', 'Premium economy'), ('business', 'Business'),
    ('first', 'First'), ('private', 'Private'),
]
FLIGHT_SEAT_TYPES = [('window', 'Window'), ('middle', 'Middle'), ('aisle', 'Aisle')]
FLIGHT_REASONS = [('leisure', 'Leisure'), ('business', 'Business'), ('crew', 'Crew'), ('other', 'Other')]


class Flight(models.Model):
    """One flight in the user's personal flight log (the Flights page).

    Entered by hand or filled in from AeroDataBox by flight number and date.
    Both airports are stored **denormalised** — code, name, city, country,
    position and zone — so a flight never depends on a lookup table that can
    change underneath it, and a backup restores it whole.

    Deliberately not linked to Location: a flight is a record of a journey the
    user took, whether or not their phone tracked it, and nothing in the GPS
    aggregates reads this table. Non-spatial, so defined once rather than
    behind HAS_POSTGIS.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='flights')
    flight_number = models.CharField(max_length=10, blank=True, default='')
    # Local departure date — what the boarding pass says, and what AeroDataBox
    # and Flightradar24 both key a flight by.
    date = models.DateField()
    airline_name = models.CharField(max_length=120, blank=True, default='')
    airline_iata = models.CharField(max_length=3, blank=True, default='')
    airline_icao = models.CharField(max_length=4, blank=True, default='')

    dep_iata = models.CharField(max_length=3, blank=True, default='')
    dep_icao = models.CharField(max_length=4, blank=True, default='')
    dep_name = models.CharField(max_length=200, blank=True, default='')
    dep_city = models.CharField(max_length=120, blank=True, default='')
    dep_country = models.CharField(max_length=2, blank=True, default='')
    dep_lat = models.FloatField(null=True, blank=True)
    dep_lon = models.FloatField(null=True, blank=True)
    dep_tz = models.CharField(max_length=64, blank=True, default='')

    arr_iata = models.CharField(max_length=3, blank=True, default='')
    arr_icao = models.CharField(max_length=4, blank=True, default='')
    arr_name = models.CharField(max_length=200, blank=True, default='')
    arr_city = models.CharField(max_length=120, blank=True, default='')
    arr_country = models.CharField(max_length=2, blank=True, default='')
    arr_lat = models.FloatField(null=True, blank=True)
    arr_lon = models.FloatField(null=True, blank=True)
    arr_tz = models.CharField(max_length=64, blank=True, default='')

    # UTC instants. "Actual" prefers the runway/revised time AeroDataBox gives.
    sched_dep = models.DateTimeField(null=True, blank=True)
    sched_arr = models.DateTimeField(null=True, blank=True)
    actual_dep = models.DateTimeField(null=True, blank=True)
    actual_arr = models.DateTimeField(null=True, blank=True)

    aircraft_model = models.CharField(max_length=120, blank=True, default='')
    registration = models.CharField(max_length=16, blank=True, default='')
    seat = models.CharField(max_length=8, blank=True, default='')
    seat_class = models.CharField(max_length=10, choices=FLIGHT_SEAT_CLASSES, blank=True, default='')
    seat_type = models.CharField(max_length=8, choices=FLIGHT_SEAT_TYPES, blank=True, default='')
    reason = models.CharField(max_length=10, choices=FLIGHT_REASONS, blank=True, default='')
    notes = models.TextField(blank=True, default='')

    # Great-circle airport-to-airport distance, recomputed on save.
    distance_km = models.FloatField(null=True, blank=True)
    SOURCE_CHOICES = [('manual', 'Manual'), ('aerodatabox', 'AeroDataBox'),
                      ('boarding_pass', 'Boarding pass')]
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES, default='manual')

    # From a scanned boarding pass (the app's scanner, IATA BCBP barcode).
    # Kept because the pass carries them, shown under "Advanced" on the web.
    # The booking reference can manage the booking, so none of this — and in
    # particular the pass photo — is ever served outside the owner's own
    # requests (see flight_pass_api).
    booking_ref = models.CharField(max_length=8, blank=True, default='')
    passenger_name = models.CharField(max_length=64, blank=True, default='')
    checkin_seq = models.CharField(max_length=5, blank=True, default='')
    ticket_number = models.CharField(max_length=16, blank=True, default='')
    frequent_flyer = models.CharField(max_length=24, blank=True, default='')
    # The barcode text exactly as read, so nothing the parser skipped is lost.
    bcbp_raw = models.TextField(blank=True, default='')
    boarding_pass_image = models.ImageField(upload_to='boarding_passes/', blank=True, null=True)

    # The recorded GPS track of this flight, if the user's history has one:
    # a *link* (device + window), never a copy, so editing or deleting those
    # points can't leave a stale duplicate here. Found by
    # flight_detect.match_track on save (and on demand). track_auto=False means
    # the user unlinked it, so saves stop re-matching.
    track_device = models.ForeignKey('Device', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='flight_tracks')
    track_start = models.DateTimeField(null=True, blank=True)
    track_end = models.DateTimeField(null=True, blank=True)
    # Distance along the recorded points, as against distance_km (airport to airport).
    track_distance_km = models.FloatField(null=True, blank=True)
    track_auto = models.BooleanField(default=True)

    # The aircraft's 24-bit ICAO transponder address (lowercase hex), from
    # AeroDataBox (aircraft.modeS) or found via OpenSky's departures list.
    # It is what OpenSky indexes tracks by.
    icao24 = models.CharField(max_length=6, blank=True, default='')
    # A track fetched from the OpenSky Network (opensky.py): stored on the
    # flight, deliberately NOT as Location rows, so it never appears in the
    # user's own history, map or distance. [[unix_s, lat, lon, alt_m], ...].
    # Shown only when there is no recorded track — a recording of the user's
    # own, or a KML they uploaded, always wins.
    opensky_track = models.JSONField(null=True, blank=True)
    # '' never tried / 'ok' / 'pending' (not landed long enough ago) /
    # 'none' (OpenSky has nothing) / 'too_old' (past its 30-day window) /
    # 'no_aircraft' (no icao24 and none found) / 'error'.
    opensky_status = models.CharField(max_length=16, blank=True, default='')
    opensky_message = models.CharField(max_length=200, blank=True, default='')
    opensky_attempts = models.PositiveSmallIntegerField(default=0)
    opensky_checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date', '-sched_dep']
        indexes = [models.Index(fields=['user', 'date'], name='tracker_flight_user_date_idx')]

    def save(self, *args, **kwargs):
        from .airports import great_circle_km
        if None not in (self.dep_lat, self.dep_lon, self.arr_lat, self.arr_lon):
            self.distance_km = round(great_circle_km(self.dep_lat, self.dep_lon,
                                                     self.arr_lat, self.arr_lon), 1)
        else:
            self.distance_km = None
        super().save(*args, **kwargs)

    @property
    def fr24_url(self):
        num = ''.join(self.flight_number.split()).lower()
        return f'https://www.flightradar24.com/data/flights/{num}' if num else ''

    def __str__(self):
        return f"{self.flight_number or 'Flight'} {self.dep_iata}-{self.arr_iata} {self.date}"


class DismissedFlightSuggestion(models.Model):
    """A detected flight the user said was not one (or did not want logged).

    Suggestions themselves are derived on the fly by flight_detect.py; this is
    the only state worth keeping, the same shape as DismissedSuggestion for
    places. ``key`` is the suggestion's own ``"<date>:<dep>:<arr>"``. User
    intent, not content ⇒ excluded from backups, like DismissedSuggestion.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='dismissed_flight_suggestions')
    key = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'key']


# ─────────────────────────────────────────────────────────────────────────────
# Trip blog
# ─────────────────────────────────────────────────────────────────────────────

class TripBlog(models.Model):
    """A shared travel blog: posts by the travelling members, followed by
    friends and family through share links (TripShareLink).

    Deliberately not an Adventure. An Adventure is a recorded journey whose
    public page draws every member's GPS track; a trip blog shows posts, and
    GPS only feeds the header ("now in …") and the fuzzed traveller spots —
    tracks are never sent to a viewer.
    """
    name = models.CharField(max_length=200)
    subtitle = models.CharField(max_length=300, blank=True, default='')
    creator = models.ForeignKey(User, on_delete=models.CASCADE, related_name='trip_blogs_created')
    cover_image = models.ImageField(upload_to='tripblog/covers/', null=True, blank=True)
    cover_thumbnail = models.ImageField(upload_to='tripblog/covers/thumbs/', null=True, blank=True)
    # Local dates. After end_date the blog is an archive: no live spots, no "now in".
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    # Same shape as FamilyCircle.invite_token — join is by link only.
    invite_token = models.CharField(max_length=32, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # The shared doc: one page every member edits (itinerary, bookings, packing
    # list) and every viewer reads. Plain text in a small markdown subset,
    # never HTML: trip-blog.js escapes it before adding any markup.
    # doc_revision is the save guard: a save names the revision it started
    # from and loses (409) if someone else saved in between.
    doc = models.TextField(blank=True, default='')
    doc_revision = models.PositiveIntegerField(default=0)
    doc_updated_at = models.DateTimeField(null=True, blank=True)
    doc_updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='+')

    class Meta:
        ordering = ['-start_date', '-id']

    def __str__(self):
        return self.name


class TripBlogMember(models.Model):
    """A traveller on a TripBlog — AdventureMember/FamilyMembership's consent
    shape (migration 0082): NULL ``accepted_at`` = invited, nothing shown;
    ``share_location`` is a separate opt-in for the header city + map spot."""
    ROLE_CHOICES = [('owner', 'Owner'), ('member', 'Member')]
    blog = models.ForeignKey(TripBlog, on_delete=models.CASCADE, related_name='members')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='trip_blog_memberships')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='member')
    joined_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    share_location = models.BooleanField(default=False)
    # The one blog shown as "Trip" in this user's nav (at most one True per user,
    # enforced where it is set).
    featured = models.BooleanField(default=False)

    class Meta:
        unique_together = ['blog', 'user']

    @property
    def is_accepted(self):
        return self.accepted_at is not None

    def __str__(self):
        return f"{self.user.username} on {self.blog.name}"


class TripPost(models.Model):
    blog = models.ForeignKey(TripBlog, on_delete=models.CASCADE, related_name='posts')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='trip_posts')
    # Minted by the composer so a retried submit (app queue, flaky wifi) is one post.
    client_id = models.CharField(max_length=64, blank=True, default='')
    text = models.TextField(blank=True, default='')
    # When the moment happened (photo EXIF time, else post time) — what the
    # feed groups and sorts by.
    taken_at = models.DateTimeField(default=timezone.now)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    place_name = models.CharField(max_length=200, blank=True, default='')
    city = models.CharField(max_length=200, blank=True, default='')
    state = models.CharField(max_length=200, blank=True, default='')
    country = models.CharField(max_length=200, blank=True, default='')
    country_code = models.CharField(max_length=2, blank=True, default='')
    # Local day of taken_at in the zone at the post's location (else the
    # author's) — stored so the feed groups by day without a zone lookup per row.
    local_date = models.DateField(null=True, blank=True)
    # A post is a draft until submitted, so media can upload (and EXIF be
    # read) before the author decides where it was.
    published = models.BooleanField(default=False)
    # When it went live — what the daily digest compares against, since a draft
    # can be created long before it is published.
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-taken_at', '-id']
        indexes = [models.Index(fields=['blog', 'published', '-local_date'], name='tracker_tpost_feed_idx')]
        constraints = [models.UniqueConstraint(
            fields=['author', 'client_id'], condition=~Q(client_id=''),
            name='tracker_tpost_client_uniq')]

    @property
    def has_location(self):
        return self.latitude is not None and self.longitude is not None

    def __str__(self):
        return f"post {self.id} on {self.blog_id}"


class TripPostMedia(models.Model):
    """A photo or video on a TripPost. Videos are transcoded to 1080p H.264
    (tracker/video_tasks.py); ``video`` holds the upload until that succeeds,
    then the transcode, so a failed transcode still plays the original."""
    post = models.ForeignKey(TripPost, on_delete=models.CASCADE, related_name='media')
    order = models.PositiveIntegerField(default=0)
    media_type = models.CharField(max_length=10, default='image')  # 'image' | 'video'
    image = models.ImageField(upload_to='tripblog/photos/', blank=True)
    thumbnail = models.ImageField(upload_to='tripblog/photos/thumbs/', null=True, blank=True)
    video = models.FileField(upload_to='tripblog/videos/', null=True, blank=True)
    poster = models.ImageField(upload_to='tripblog/videos/posters/', null=True, blank=True)
    # ready | uploading (chunks arriving) | pending | processing | failed
    status = models.CharField(max_length=12, default='ready')
    width = models.IntegerField(null=True, blank=True)
    height = models.IntegerField(null=True, blank=True)
    duration_s = models.FloatField(null=True, blank=True)
    # Chunked video upload state; cleared once assembled.
    upload_id = models.CharField(max_length=32, blank=True, default='')
    chunks_received = models.IntegerField(default=0)
    total_chunks = models.IntegerField(default=0)
    error = models.CharField(max_length=300, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'id']


class TripComment(models.Model):
    post = models.ForeignKey(TripPost, on_delete=models.CASCADE, related_name='comments')
    # A member comments as themselves; a viewer with a typed name.
    member = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    guest_name = models.CharField(max_length=60, blank=True, default='')
    text = models.TextField()
    # Hash of the viewer's browser key — lets a viewer delete their own comment.
    viewer_key = models.CharField(max_length=64, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']


class TripReaction(models.Model):
    EMOJI = ['❤️', '😂', '😮', '😢', '👏']
    post = models.ForeignKey(TripPost, on_delete=models.CASCADE, related_name='reactions')
    emoji = models.CharField(max_length=8)
    # Viewer key hash, or "u<user id>" for a member.
    viewer_key = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['post', 'viewer_key', 'emoji']


class TripShareLink(models.Model):
    """A link that lets anyone holding it follow a TripBlog. Same trust model
    as LocationShare (the token is the credential), plus ``max_uses``: each
    new browser that opens it spends one use; that browser keeps access."""
    blog = models.ForeignKey(TripBlog, on_delete=models.CASCADE, related_name='share_links')
    token = models.CharField(max_length=64, unique=True, db_index=True)
    label = models.CharField(max_length=120, blank=True, default='')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    expires_at = models.DateTimeField(null=True, blank=True)  # NULL = forever
    max_uses = models.IntegerField(null=True, blank=True)       # NULL = unlimited
    use_count = models.IntegerField(default=0)
    pin_hash = models.CharField(max_length=128, blank=True, default='')
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = secrets.token_urlsafe(32)
        super().save(*args, **kwargs)

    @property
    def has_pin(self):
        return bool(self.pin_hash)

    @property
    def is_active(self):
        if self.revoked_at:
            return False
        if self.expires_at and self.expires_at <= timezone.now():
            return False
        return True


class TripShareUse(models.Model):
    """One browser that has opened a TripShareLink (who viewed). No IP."""
    link = models.ForeignKey(TripShareLink, on_delete=models.CASCADE, related_name='uses')
    viewer_key = models.CharField(max_length=64)
    guest_name = models.CharField(max_length=60, blank=True, default='')
    first_at = models.DateTimeField(auto_now_add=True)
    last_at = models.DateTimeField(default=timezone.now)
    visits = models.IntegerField(default=1)

    class Meta:
        unique_together = ['link', 'viewer_key']
        ordering = ['-last_at']


class TripSubscriber(models.Model):
    """A viewer who asked for the daily digest. Double opt-in (anyone holding a
    link could type anyone's address), and tied to the link they came through
    so revoking the link stops the mail too."""
    blog = models.ForeignKey(TripBlog, on_delete=models.CASCADE, related_name='subscribers')
    link = models.ForeignKey(TripShareLink, on_delete=models.CASCADE, related_name='subscribers')
    email = models.EmailField()
    token = models.CharField(max_length=32, unique=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['blog', 'email']

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = secrets.token_hex(16)
        super().save(*args, **kwargs)


class AskChat(models.Model):
    """A saved conversation in the AI Ask tab. Holds only the dialogue (and the
    AskProposals it made) — the assistant is read-only, and a proposal changes
    nothing until the user approves it. Config-adjacent private text ⇒ excluded
    from backups, like the AI provider settings."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ask_chats')
    title = models.CharField(max_length=120, blank=True)
    # Set once the model has named the chat, so a later turn doesn't rename it
    # and a title the user typed is never overwritten.
    titled = models.BooleanField(default=False)
    pinned = models.BooleanField(default=False)
    mode = models.CharField(max_length=16, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['user', '-updated_at'], name='tracker_askchat_user_idx')]


class AskMessage(models.Model):
    """One turn of an AskChat. ``cards`` are the map cards the assistant showed
    (small parameter dicts, not geometry — the map re-reads the user's own
    points when a card is opened, so a card can never go stale or leak)."""
    ROLES = [('user', 'user'), ('assistant', 'assistant')]
    chat = models.ForeignKey(AskChat, on_delete=models.CASCADE, related_name='messages')
    role = models.CharField(max_length=10, choices=ROLES)
    content = models.TextField(blank=True)
    cards = models.JSONField(default=list, blank=True)
    # {"sources": [what it looked at], "followups": [suggested next questions]}
    meta = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']


class AskProposal(models.Model):
    """A change the Ask assistant proposed and the user has to approve.

    The model can never write: its ``propose_*`` tools only validate and return
    a draft, which the chat stores here and shows as a card. Approving applies
    exactly ``payload`` to one record (see ``tracker/ask_edits.py``), after
    checking the record still matches ``before``, so a change the user didn't
    see can never ride along. Chat-adjacent ⇒ excluded from backups."""
    KINDS = [('flight_add', 'Add flight'), ('flight_update', 'Edit flight'),
             ('journal', 'Journal entry'), ('place_add', 'Add place'), ('trip_add', 'Plan trip')]
    STATUSES = [('pending', 'Pending'), ('approved', 'Approved'), ('denied', 'Denied'),
                ('failed', 'Failed')]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ask_proposals')
    chat = models.ForeignKey(AskChat, on_delete=models.CASCADE, related_name='proposals')
    # Set when the assistant's reply is saved; a regenerate that deletes the
    # reply deletes its proposals with it.
    message = models.ForeignKey(AskMessage, on_delete=models.CASCADE, null=True, blank=True,
                                related_name='proposals')
    kind = models.CharField(max_length=16, choices=KINDS)
    target_id = models.IntegerField(null=True, blank=True)  # flight id; None for a new record
    target_key = models.CharField(max_length=20, blank=True)  # journal date
    summary = models.CharField(max_length=200)
    # What approving applies, and what the touched fields held when proposed.
    payload = models.JSONField(default=dict)
    before = models.JSONField(default=dict, blank=True)
    # [{"label", "before", "after"}] — what the card shows.
    rows = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='pending')
    error = models.CharField(max_length=300, blank=True)
    result_id = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['id']


class SummaryEmailLog(models.Model):
    """One AI recap email Roamly sent (or tried to send) to this user.

    Written by ``summary_email_tasks._record_sent`` after each send, best-effort:
    a failure to log never fails or retries the send. Read only by the Raw data
    page's "Recap emails" source. A copy of mail that already reached the
    user's inbox, so it is a log ⇒ excluded from backups, and pruned to
    ``RETENTION_DAYS`` / ``MAX_PER_USER`` on every write.
    """
    PERIODS = [('daily', 'Daily'), ('weekly', 'Weekly'), ('monthly', 'Monthly'), ('yearly', 'Yearly')]
    STATUSES = [('sent', 'Sent'), ('failed', 'Failed')]
    RETENTION_DAYS = 400
    MAX_PER_USER = 500
    MAX_BODY_CHARS = 200_000   # an HTML body past this is not stored (the text one still is)

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='summary_email_logs')
    period = models.CharField(max_length=10, choices=PERIODS)
    # The local dates the recap covers, both inclusive.
    period_start = models.DateField()
    period_end = models.DateField()
    subject = models.CharField(max_length=200)
    body_text = models.TextField(blank=True)
    body_html = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='sent')
    # The Settings "Send test" button, as opposed to a scheduled send.
    is_test = models.BooleanField(default=False)
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['user', '-sent_at', '-id'], name='tracker_sumlog_user_idx')]


class YearAgoRecap(models.Model):
    """One "a year ago" line the header chip showed, saved for good.

    Written by ``year_ago.build_year_ago`` (on demand or by the 2am
    pre-generation sweep in ``year_ago_tasks``), one row per account and day.
    It is also the chip's cache: a saved row is served instead of asking the
    provider again, unless the journal consent it was written under no longer
    matches (then it is rewritten in place). Read by the Raw data page's "Year
    ago recaps" source. AI-written from data the backup already carries, so it
    is excluded from backups like ``SummaryEmailLog``.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='year_ago_recaps')
    # The date last year the line is about.
    day = models.DateField()
    headline = models.CharField(max_length=80)
    summary = models.TextField(blank=True)
    distance = models.CharField(max_length=40, blank=True)
    # Top places, joined with " · ".
    places = models.CharField(max_length=500, blank=True)
    journal_used = models.BooleanField(default=False)
    # ``ai_allow_journals`` when this was written: a row from the other setting
    # is rewritten rather than served.
    journal_consent = models.BooleanField(default=False)
    generated_at = models.DateTimeField(default=timezone.now)
    # Last time the chip showed it; the 2am sweep only writes ahead for
    # accounts that looked at the chip in the last two weeks.
    viewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'day'], name='tracker_yearago_user_day_uniq')]
        indexes = [models.Index(fields=['user', '-generated_at', '-id'], name='tracker_yearago_user_idx'),
                   models.Index(fields=['viewed_at'], name='tracker_yearago_viewed_idx')]
