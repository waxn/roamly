"""The gap filler's points are drawn in line with the recorded track on every map
that asks for them (?filled=1), and nowhere they could be mistaken for data."""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache

from tracker import editor_tasks, roads, views
from tracker.models import Adventure, Device, Location, UserProfile

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=dt_timezone.utc)
DAY = {'start_date': '2026-03-01', 'end_date': '2026-03-01'}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr('tracker.stats_tasks.start_stats_compute', lambda user_id: None)
    monkeypatch.setattr(views, '_kick_tile_warmup', lambda *a, **k: None)
    monkeypatch.setattr(roads, 'snap_points', lambda profile, pts, **k: {})
    monkeypatch.setattr(roads, 'snap_points_matched', lambda profile, pts, **k: {})
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user():
    u = User.objects.create_user('filler', password='pw-filler-1')
    UserProfile.objects.create(user=u, fill_missed_fixes=True)
    return u


@pytest.fixture
def client(user, client):
    client.force_login(user)
    return client


@pytest.fixture
def drive(user):
    """Two recorded fixes 30 s apart with two filled points between them, plus
    an editor-made point that must stay on the editor's own layer."""
    dev = Device.objects.create(user=user, device_id='car', name='Phone')
    for secs, lng in [(0, -69.000), (30, -68.996)]:
        Location.objects.create(device=dev, latitude=44.4, longitude=lng, accuracy=5,
                                speed=15.0, city='Hallowell', transport_mode='vehicle',
                                timestamp=T0 + timedelta(seconds=secs))
    editor_tasks.create_batch(user, dev, 'auto', [
        (-68.9987, 44.4, T0 + timedelta(seconds=10), 14.0),
        (-68.9973, 44.4, T0 + timedelta(seconds=20), 13.0),
    ])
    editor_tasks.create_batch(user, dev, 'route', [(-68.99, 44.41, T0 + timedelta(seconds=25))])
    return dev


def _track(client, **extra):
    data = client.get('/api/track/', {**DAY, **extra}).json()
    return [p for d in data['devices'] for p in d['points']]


def test_track_merges_filled_points_in_time_order(client, drive):
    pts = _track(client, filled='1')
    assert [p['ts'] for p in pts] == sorted(p['ts'] for p in pts)
    filled = [p for p in pts if p.get('filled')]
    assert len(filled) == 2
    assert all(p['id'] < 0 for p in filled)
    assert [p['speed'] for p in filled] == [14.0, 13.0]
    assert filled[0]['city'] == 'Hallowell'          # from the fix before it


def test_track_without_the_flag_is_recorded_only(client, drive):
    assert not any(p.get('filled') for p in _track(client))


def test_place_filter_leaves_filled_points_out(client, drive):
    assert not any(p.get('filled') for p in _track(client, filled='1', city='Hallowell'))


def test_mode_filter_keeps_them_only_with_driving(client, drive):
    assert any(p.get('filled') for p in _track(client, filled='1', modes='vehicle'))
    assert not any(p.get('filled') for p in _track(client, filled='1', modes='walk'))


def test_detail_points_carry_them_but_the_table_does_not(client, drive):
    box = {'min_lng': -69.1, 'min_lat': 44.3, 'max_lng': -68.9, 'max_lat': 44.5}
    data = client.get('/api/locations/', {**DAY, **box, 'filled': '1'}).json()
    locs = data['devices'][0]['locations']
    assert sum(1 for p in locs if p.get('filled')) == 2
    assert all(row['id'] > 0 for row in data['locations'])   # the data table


def test_generated_layer_skips_them_when_the_track_has_them(client, drive):
    both = client.get('/api/inferred/', DAY).json()
    on_map = client.get('/api/inferred/', {**DAY, 'filled': '1'}).json()
    count = lambda d: sum(len(b['points']) for b in d['batches'])
    assert count(both) == 3
    assert count(on_map) == 1                                  # the editor's own point


def test_trip_lines_run_through_them(client, drive):
    data = client.get('/api/track/lines/', {**DAY, 'filled': '1', 'snap': '0'}).json()
    raw = [c for d in data['devices'] for s in d['segments'] for c in s.get('raw') or []]
    assert any(abs(c[0] - -68.9987) < 1e-6 for c in raw)


def test_adventure_track_includes_them(client, user, drive):
    trip = Adventure.objects.create(device=drive, name='Drive', creator=user,
                                    start_time=T0 - timedelta(minutes=1),
                                    end_time=T0 + timedelta(minutes=1))
    locs = client.get(f'/api/trips/{trip.id}/').json()['locations']
    assert len(locs) == 4
    assert [p.get('filled', False) for p in locs] == [False, True, True, False]


@pytest.mark.skipif(not views.HAS_POSTGIS, reason='vector tiles need PostGIS')
def test_vector_tile_with_filled_points_renders(client, drive):
    z = 12
    x, y = views._tile_coords(44.4, -68.998, z)
    url = f'/api/tiles/{z}/{x}/{y}.pbf'
    assert client.get(url, {**DAY, 'filled': '1'}).status_code == 200
    assert client.get(url, {'all': '1', 'filled': '1'}).status_code == 200


def test_one_auto_batch_is_one_line_per_gap(client, user, drive):
    # A sweep's batch holds every gap it filled: two gaps ten minutes apart.
    editor_tasks.create_batch(user, drive, 'auto', [
        (-68.99, 44.4, T0 + timedelta(minutes=10), 10.0),
        (-68.98, 44.4, T0 + timedelta(minutes=10, seconds=10), 10.0),
        (-68.90, 44.4, T0 + timedelta(minutes=20), 10.0),
    ])
    runs = [b for b in client.get('/api/inferred/', DAY).json()['batches'] if b['kind'] == 'auto']
    assert sorted(len(b['coords']) for b in runs) == [1, 2, 2]
    assert len({b['id'] for b in runs}) == 2          # still two batches to undo
