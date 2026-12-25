"""/api/locations/?sort_key=id — the app's local mirror pages by insertion
order, so points imported with old timestamps still reach it."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone

from tracker.models import Device, Location

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _ids(resp):
    return [p['id'] for d in resp.json()['devices'] for p in d['locations']]


def test_id_sort_returns_backdated_inserts_after_the_cursor(client):
    user = User.objects.create_user('idsync', password='pw-idsync-1')
    client.force_login(user)
    phone = Device.objects.create(user=user, device_id='phone', name='Phone')
    now = timezone.now()
    first = Location.objects.create(device=phone, latitude=1, longitude=1, timestamp=now)
    # Imported afterwards, dated two days earlier: a timestamp cursor at
    # `first` would never return it.
    old = Location.objects.create(device=phone, latitude=2, longitude=2, timestamp=now - timedelta(days=2))

    r = client.get('/api/locations/', {'all': 1, 'sort_key': 'id', 'sort_dir': 'asc',
                                       'before_value': str(first.id), 'limit': 100})
    assert r.status_code == 200
    assert r.json()['sort_key'] == 'id'
    assert _ids(r) == [old.id]


def test_id_sort_pages_in_id_order_with_a_cursor(client):
    user = User.objects.create_user('idsync2', password='pw-idsync-2')
    client.force_login(user)
    phone = Device.objects.create(user=user, device_id='phone', name='Phone')
    now = timezone.now()
    rows = [Location.objects.create(device=phone, latitude=i, longitude=i, timestamp=now - timedelta(hours=i))
            for i in range(5)]

    r = client.get('/api/locations/', {'all': 1, 'sort_key': 'id', 'sort_dir': 'asc',
                                       'before_value': '0', 'limit': 2}).json()
    assert [p['id'] for d in r['devices'] for p in d['locations']] == [rows[0].id, rows[1].id]
    assert r['has_more'] is True
    assert r['next_before_value'] == str(rows[1].id)

    r = client.get('/api/locations/', {'all': 1, 'sort_key': 'id', 'sort_dir': 'asc',
                                       'before_value': r['next_before_value'], 'limit': 10}).json()
    assert [p['id'] for d in r['devices'] for p in d['locations']] == [x.id for x in rows[2:]]
    assert r['has_more'] is False
