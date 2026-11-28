"""Place detail (/api/places/<id>/): stale-while-revalidate + true day counts.

The aggregate is a full scan of every point inside the geofence, so the
Chronicle page asks with ``?async=1`` and gets either a stored payload or
``{pending: true}`` while a background job computes it. These tests run the job
inline (a real thread would use a second DB connection that cannot see the
test's uncommitted rows).
"""
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import views
from tracker.models import CustomPlace, Device, Location, UserProfile

pytestmark = pytest.mark.django_db

LAT, LON = 51.5007, -0.1246


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cache.clear()
    monkeypatch.setattr(views, '_PLACE_DETAIL_WAIT_S', 0)
    yield
    cache.clear()


@pytest.fixture
def inline_job(monkeypatch):
    """Run the background compute synchronously; returns the list of kicks."""
    kicks = []

    def _start(user_id, place_id):
        if not cache.add(views._place_detail_lock_key(user_id, place_id), 1, 60):
            return False
        kicks.append((user_id, place_id))
        views._place_detail_job(user_id, place_id)
        return True

    monkeypatch.setattr(views, '_start_place_detail_compute', _start)
    return kicks


@pytest.fixture
def alice(django_user_model):
    u = django_user_model.objects.create_user('alice', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def place(alice):
    return CustomPlace.objects.create(user=alice, name='Home', latitude=LAT, longitude=LON, radius_m=200)


def _days_of_points(user, n_days):
    dev = Device.objects.create(user=user, device_id='phone-a', name='Pixel')
    # Noon, so a pair of points five minutes apart never straddles midnight.
    base = (timezone.now() - timedelta(days=n_days + 1)).replace(hour=12, minute=0, second=0, microsecond=0)
    for i in range(n_days):
        t = base + timedelta(days=i)
        for j in range(2):
            Location.objects.create(
                device=dev, latitude=LAT, longitude=LON, accuracy=5, battery=80,
                timestamp=t + timedelta(minutes=j * 5))


def _get(client, user, place, **params):
    client.force_login(user)
    r = client.get('/api/places/%d/' % place.id, params)
    assert r.status_code == 200
    return r.json()


def test_async_returns_pending_then_the_stored_payload(client, alice, place, monkeypatch):
    _days_of_points(alice, 3)
    kicks = []
    monkeypatch.setattr(views, '_start_place_detail_compute', lambda uid, pid: kicks.append((uid, pid)) or True)
    body = _get(client, alice, place, **{'async': 1})
    assert body['pending'] is True and body['computing'] is True
    assert body['name'] == 'Home'
    assert 'point_count' not in body
    assert kicks == [(alice.id, place.id)]

    views._place_detail_job(alice.id, place.id)
    body = _get(client, alice, place, **{'async': 1})
    assert body['pending'] is False and body['computing'] is False
    assert body['point_count'] == 6
    assert body['day_count'] == 3


def test_warm_entry_is_served_without_rescanning(client, alice, place, inline_job):
    _days_of_points(alice, 2)
    _get(client, alice, place, **{'async': 1})
    assert len(inline_job) == 1
    _get(client, alice, place, **{'async': 1})
    _get(client, alice, place, **{'async': 1})
    assert len(inline_job) == 1


def test_stale_generation_serves_old_data_and_refreshes(client, alice, place, monkeypatch):
    _days_of_points(alice, 2)
    views._place_detail_job(alice.id, place.id)
    kicks = []
    monkeypatch.setattr(views, '_start_place_detail_compute', lambda uid, pid: kicks.append(pid) or True)
    cache.set('cache_gen_slow:%d' % alice.id, 5)          # new data landed
    body = _get(client, alice, place, **{'async': 1})
    assert body['pending'] is False
    assert body['point_count'] == 4                       # the stale payload, immediately
    assert kicks == [place.id]


def test_job_failure_releases_the_lock(alice, place, monkeypatch):
    def boom(user, place):
        raise RuntimeError('db down')
    monkeypatch.setattr(views, '_compute_place_detail', boom)
    cache.add(views._place_detail_lock_key(alice.id, place.id), 1, 60)
    views._place_detail_job(alice.id, place.id)
    assert cache.get(views._place_detail_lock_key(alice.id, place.id)) is None
    assert views._place_detail_peek(alice, place) is None


def test_moving_the_place_changes_the_key(alice, place, inline_job):
    views._place_detail_job(alice.id, place.id)
    assert views._place_detail_peek(alice, place) is not None
    place.radius_m = 500
    place.save()
    assert views._place_detail_peek(alice, place) is None


def test_day_count_is_the_true_number_past_100(client, alice, place):
    _days_of_points(alice, 130)
    # Legacy (non-async) clients get the finished payload in one response.
    body = _get(client, alice, place)
    assert body['day_count'] == 130
    assert len(body['days']) == 130
    assert body['point_count'] == 260


def test_other_users_cannot_read_a_place(client, django_user_model, place):
    other = django_user_model.objects.create_user('mallory', password='pw-123456')
    client.force_login(other)
    assert client.get('/api/places/%d/' % place.id, {'async': 1}).status_code == 404
