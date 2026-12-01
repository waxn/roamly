"""Incremental transport detection: the nightly backlog and the map's last 24h."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone

from tracker import transport_tasks
from tracker.models import Device, Location

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr('tracker.stats_tasks.start_stats_compute', lambda user_id: None)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user():
    return User.objects.create_user('walker', password='pw-walker-1')


@pytest.fixture
def client(user, client):
    client.force_login(user)
    return client


@pytest.fixture
def device(user):
    return Device.objects.create(user=user, device_id='phone', name='Phone')


def walk(device, start, minutes=10, mode=''):
    """A fix every 30s at walking pace (Doppler 1.5 m/s), heading east."""
    return [Location.objects.create(
        device=device, latitude=44.4, longitude=-69.0 + i * 0.0006, accuracy=5, speed=1.5,
        timestamp=start + timedelta(seconds=30 * i), transport_mode=mode)
        for i in range(minutes * 2)]


def modes(points):
    return {Location.objects.get(id=p.id).transport_mode for p in points}


def test_classify_since_labels_only_the_window(user, device):
    now = timezone.now()
    old = walk(device, now - timedelta(days=3))
    recent = walk(device, now - timedelta(hours=2))
    gen = transport_tasks.transport_gen(user.id)
    n = transport_tasks.classify_since(user.id, now - timedelta(hours=24))
    assert n == len(recent)
    assert modes(recent) == {'walk'}
    assert modes(old) == {''}
    assert transport_tasks.transport_gen(user.id) == gen + 1


def test_context_is_read_but_not_rewritten(user, device):
    now = timezone.now()
    since = now - timedelta(hours=1)
    # A walk already labelled 'cycle' that runs across the window start keeps
    # its label before it, and the part after is scored with it as context.
    pts = walk(device, since - timedelta(minutes=5), mode='cycle')
    transport_tasks.classify_since(user.id, since)
    before = [p for p in pts if p.timestamp < since]
    after = [p for p in pts if p.timestamp >= since]
    assert modes(before) == {'cycle'}
    assert modes(after) == {'walk'}


def _current_labels(user):
    """A user whose labels were written by the current rules (no one-off relabel)."""
    from tracker.models import UserProfile
    UserProfile.objects.update_or_create(
        user=user, defaults={'transport_labels_version': transport_tasks.CLASSIFIER_VERSION})


def test_backlog_reaches_back_to_the_oldest_unlabelled_point(user, device):
    _current_labels(user)
    now = timezone.now()
    labelled = walk(device, now - timedelta(days=20), mode='vehicle')
    backlog = walk(device, now - timedelta(days=10))
    transport_tasks.classify_backlog(user.id)
    assert modes(backlog) == {'walk'}
    assert modes(labelled) == {'vehicle'}


def test_recent_endpoint_labels_then_skips_until_new_points(client, user, device):
    now = timezone.now()
    pts = walk(device, now - timedelta(hours=3))
    first = client.post('/api/transport/detect/recent/').json()
    assert first == {'classified': len(pts), 'skipped': False}
    assert modes(pts) == {'walk'}
    assert client.post('/api/transport/detect/recent/').json()['skipped'] is True


def test_recent_endpoint_needs_post(client):
    assert client.get('/api/transport/detect/recent/').status_code == 405


def test_older_labels_are_redone_once_then_left_alone(user, device):
    # An old rule called this walk a drive; being labelled is not enough to keep it.
    now = timezone.now()
    old = walk(device, now - timedelta(days=20), mode='vehicle')
    transport_tasks.classify_backlog(user.id)
    assert modes(old) == {'walk'}
    # Stamped: a label set by hand afterwards is no longer touched.
    Location.objects.filter(id__in=[p.id for p in old]).update(transport_mode='vehicle')
    transport_tasks.classify_backlog(user.id)
    assert modes(old) == {'vehicle'}


def _flight(device, start, speed=55.0, minutes=40, alt=True):
    """A northbound light-plane flight, a fix every 10 s, climbing and descending."""
    pts, n = [], minutes * 6
    for i in range(n + 1):
        t = i * 10
        a = None
        if alt:
            ramp = min(t, n * 10 - t, 600)
            a = 100.0 + 2.5 * ramp
        pts.append(Location.objects.create(
            device=device, latitude=44.0 + speed * t / 111195.0, longitude=-70.0, accuracy=5,
            speed=speed, altitude=a, timestamp=start + timedelta(seconds=t)))
    return pts


def test_a_small_plane_is_labelled_plane_not_vehicle(user, device, monkeypatch):
    _current_labels(user)
    monkeypatch.setattr(transport_tasks, '_road_check', lambda sample: 0.1)
    monkeypatch.setattr(transport_tasks, '_airport_check', lambda lat, lon: True)
    now = timezone.now()
    pts = _flight(device, now - timedelta(hours=3))
    transport_tasks.classify_since(user.id, now - timedelta(hours=6))
    assert modes(pts) == {'plane'}


def test_a_fast_train_with_no_proof_is_a_vehicle_not_a_plane(user, device, monkeypatch):
    _current_labels(user)
    monkeypatch.setattr(transport_tasks, '_road_check', lambda sample: 0.0)
    monkeypatch.setattr(transport_tasks, '_airport_check', lambda lat, lon: True)
    now = timezone.now()
    pts = _flight(device, now - timedelta(hours=3), speed=95.0, alt=False)
    transport_tasks.classify_since(user.id, now - timedelta(hours=6))
    assert modes(pts) == {'vehicle'}


def test_an_imported_flight_track_is_all_plane(user):
    _current_labels(user)
    imp = Device.objects.create(user=user, device_id='flight-kml', name='Imported flight tracks')
    now = timezone.now()
    pts = walk(imp, now - timedelta(hours=3))
    transport_tasks.classify_since(user.id, now - timedelta(hours=6))
    assert modes(pts) == {'plane'}


def _run(device, start, speed, minutes):
    """A northbound run at `speed` m/s, a fix every 30 s."""
    return [Location.objects.create(
        device=device, latitude=44.0 + speed * 30 * i / 111195.0, longitude=-70.0, accuracy=5,
        speed=speed, timestamp=start + timedelta(seconds=30 * i))
        for i in range(minutes * 2 + 1)]


def test_a_ferry_crossing_is_a_boat(user, device):
    from django.contrib.gis.geos import LineString
    from tracker.models import WaterFeature
    _current_labels(user)
    WaterFeature.objects.create(
        ref='w1', kind='ferry', geom=LineString((-70.0, 43.95), (-70.0, 44.3), srid=4326))
    cache.delete('water_available')
    now = timezone.now()
    pts = _run(device, now - timedelta(hours=3), 9.0, 30)
    transport_tasks.classify_since(user.id, now - timedelta(hours=6))
    assert modes(pts) == {'boat'}


def test_a_car_on_a_bridge_over_water_stays_a_vehicle(user, device):
    from django.contrib.gis.geos import LineString, Polygon
    from tracker.models import RoadSegment, WaterFeature
    _current_labels(user)
    WaterFeature.objects.create(
        ref='w2', kind='water', geom=Polygon.from_bbox((-70.1, 43.9, -69.9, 44.3)))
    RoadSegment.objects.create(
        way_id=1, highway='primary', geom=LineString((-70.0, 43.95), (-70.0, 44.3), srid=4326))
    cache.delete('water_available')
    now = timezone.now()
    pts = _run(device, now - timedelta(hours=3), 20.0, 20)
    transport_tasks.classify_since(user.id, now - timedelta(hours=6))
    assert modes(pts) == {'vehicle'}


def test_no_water_downloaded_means_no_boats(user, device):
    _current_labels(user)
    now = timezone.now()
    pts = _run(device, now - timedelta(hours=3), 9.0, 30)
    transport_tasks.classify_since(user.id, now - timedelta(hours=6))
    assert modes(pts) == {'vehicle'}


def test_history_is_relabelled_again_once_water_is_ready(user, device):
    from django.contrib.gis.geos import LineString
    from tracker.models import UserProfile, WaterFeature
    _current_labels(user)
    now = timezone.now()
    pts = _run(device, now - timedelta(days=30), 9.0, 30)
    Location.objects.filter(id__in=[p.id for p in pts]).update(transport_mode='vehicle')
    transport_tasks.classify_backlog(user.id)
    assert modes(pts) == {'vehicle'}                 # no water yet: nothing to redo
    WaterFeature.objects.create(
        ref='w3', kind='ferry', geom=LineString((-70.0, 43.95), (-70.0, 44.3), srid=4326))
    cache.delete('water_available')
    transport_tasks.classify_backlog(user.id)
    assert modes(pts) == {'boat'}
    assert UserProfile.objects.get(user=user).transport_labels_version == transport_tasks.BOAT_VERSION
