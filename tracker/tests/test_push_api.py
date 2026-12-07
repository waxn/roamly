"""Location uploads: what is refused, what is kept for a retry.

The phone drops a point only when the server says that point can never be
stored (400 with a JSON error, or the batch's ``rejected`` count). Anything the
server failed to write must come back as an error so it stays queued.
"""
import json

import pytest
from django.core.cache import cache
from django.db import OperationalError

from tracker.models import APIKey, Location

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    cache.clear()
    monkeypatch.setattr('tracker.views.ensure_auto_geocode', lambda *a, **k: None)
    monkeypatch.setattr('tracker.views.ensure_family_geofence_check', lambda *a, **k: None)
    yield
    cache.clear()


@pytest.fixture
def auth(django_user_model):
    user = django_user_model.objects.create_user('pusher', password='pw-123456')
    key = APIKey.objects.create(user=user, name='phone', key='k' * 40)
    return {'HTTP_AUTHORIZATION': f'Bearer {key.key}'}


def _point(**over):
    return {'device_id': 'p1', 'latitude': 51.5, 'longitude': -0.1,
            'timestamp': '2026-11-20T10:00:00Z', **over}


def _post(client, url, body, auth):
    return client.post(url, data=json.dumps(body), content_type='application/json', **auth)


@pytest.mark.parametrize('body', [
    _point(timestamp='yesterday'),
    {'_type': 'location', 'tid': 'p1', 'lat': 51.5, 'lon': -0.1, 'tst': 'soon'},
    _point(device_id='x' * 101),
    _point(latitude=123),
    [1, 2],
])
def test_unstorable_point_is_a_400_with_json_error(client, auth, body):
    r = _post(client, '/api/push/', body, auth)
    assert r.status_code == 400
    assert r.json()['error']
    assert not Location.objects.exists()


def test_duplicate_single_push_succeeds(client, auth):
    for _ in range(2):
        assert _post(client, '/api/push/', _point(), auth).status_code == 200
    assert Location.objects.count() == 1


def test_batch_skips_and_counts_bad_points(client, auth):
    body = [_point(), 'junk', _point(timestamp='never'), _point(latitude='north')]
    r = _post(client, '/api/push/batch/', body, auth)
    assert r.status_code == 200
    assert r.json()['rejected'] == 3
    assert Location.objects.count() == 1


def test_batch_that_cannot_be_written_is_not_a_success(client, auth, monkeypatch):
    def boom(*a, **k):
        raise OperationalError('disk full')
    monkeypatch.setattr(Location.objects, 'bulk_create', boom)
    monkeypatch.setattr(Location, 'save', boom)
    r = _post(client, '/api/push/batch/', [_point()], auth)
    assert r.status_code == 503


@pytest.mark.parametrize('reason, status', [('standby', 503), ('fenced', 503), ('active', 200)])
def test_read_only_node_checks_get_pushes_too(client, auth, monkeypatch, reason, status):
    monkeypatch.setattr('tracker.ha.config.read_only_reason', lambda: reason)
    r = client.get('/api/push/', {'device_id': 'p1', 'latitude': '1', 'longitude': '2'}, **auth)
    assert r.status_code == status


def test_api_key_in_the_query_only_works_on_the_owntracks_endpoint(client, auth):
    key = auth['HTTP_AUTHORIZATION'][7:]
    r = client.post(f'/api/push/?api_key={key}', data=json.dumps(_point()),
                    content_type='application/json')
    assert r.status_code == 200, r.content
    r = client.post(f'/api/push/batch/?api_key={key}', data=json.dumps([_point(latitude=51.6)]),
                    content_type='application/json')
    assert r.status_code == 401


def test_inactive_user_key_is_refused(client, auth, django_user_model):
    django_user_model.objects.filter(username='pusher').update(is_active=False)
    assert _post(client, '/api/push/', _point(), auth).status_code == 401
    assert _post(client, '/api/push/batch/', [_point()], auth).status_code == 401


def test_last_used_is_stamped_at_most_every_five_minutes(client, auth, django_assert_max_num_queries):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    _post(client, '/api/push/', _point(), auth)
    stamped = APIKey.objects.get().last_used
    assert stamped is not None
    with CaptureQueriesContext(connection) as ctx:
        _post(client, '/api/push/', _point(latitude=51.7), auth)
    assert not [q for q in ctx.captured_queries if 'UPDATE' in q['sql'] and 'apikey' in q['sql'].lower()]
    assert APIKey.objects.get().last_used == stamped


@pytest.mark.parametrize('url,body', [('/api/push/', _point()), ('/api/push/batch/', [_point()])])
@pytest.mark.parametrize('headers', [{}, {'HTTP_AUTHORIZATION': 'Bearer nope'},
                                     {'HTTP_AUTHORIZATION': 'Basic ' + 'k' * 40}])
def test_missing_or_wrong_key_is_401(client, auth, url, body, headers):
    assert _post(client, url, body, headers).status_code == 401
    assert not Location.objects.exists()


@pytest.mark.parametrize('lat', ['nan', 'inf', '-Infinity', None, 'north'])
def test_non_finite_or_missing_coordinates_are_refused(client, auth, lat):
    assert _post(client, '/api/push/', _point(latitude=lat), auth).status_code == 400
    r = _post(client, '/api/push/batch/', [_point(latitude=lat)], auth)
    assert r.status_code == 200 and r.json()['rejected'] == 1
    assert not Location.objects.exists()


def test_owntracks_payload_is_stored(client, auth):
    body = {'_type': 'location', 'tid': 'ot', 'lat': 51.5, 'lon': -0.1, 'tst': 1763632800,
            'alt': 'NaN', 'acc': 7, 'batt': 80}
    assert _post(client, '/api/push/', body, auth).status_code == 200
    loc = Location.objects.get()
    assert (loc.device.device_id, loc.accuracy, loc.altitude, loc.battery) == ('ot', 7.0, None, 80.0)


def test_batch_limits_and_shape(client, auth):
    assert _post(client, '/api/push/batch/', [_point()] * 501, auth).status_code == 400
    assert _post(client, '/api/push/batch/', {'points': []}, auth).status_code == 400
    assert _post(client, '/api/push/batch/', [], auth).status_code == 200
    assert not Location.objects.exists()


def test_a_key_only_writes_to_its_own_account(client, auth, django_user_model):
    other = django_user_model.objects.create_user('other-pusher', password='pw-123456')
    assert _post(client, '/api/push/', _point(device_id='shared-name'), auth).status_code == 200
    from tracker.models import Device
    assert Device.objects.get(device_id='shared-name').user.username == 'pusher'
    assert not Device.objects.filter(user=other).exists()
