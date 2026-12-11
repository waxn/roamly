"""Junk numbers in a query string get a 400 or a default, never a 500.

``/api/search/?mode=here&radius=abc`` raised ValueError past the lat/lng
check, and ``/api/dwell/points/?start=nan`` reached ``fromtimestamp(nan)``.
"""
import pytest
from django.contrib.auth.models import User
from django.core.cache import cache

from tracker.models import Device

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(client):
    cache.clear()
    user = User.objects.create_user('qn', password='pw-query-1')
    Device.objects.create(user=user, device_id='qn-phone', name='Phone')
    client.force_login(user)
    yield client
    cache.clear()


@pytest.mark.parametrize('radius', ['abc', 'nan', 'inf', '-5', '1e12'])
def test_search_here_junk_radius_falls_back(client, radius):
    resp = client.get('/api/search/', {'mode': 'here', 'lat': '40', 'lng': '-74', 'radius': radius})
    assert resp.status_code == 200


@pytest.mark.parametrize('lat', ['nan', '91', 'x'])
def test_search_here_bad_lat_is_400(client, lat):
    resp = client.get('/api/search/', {'mode': 'here', 'lat': lat, 'lng': '0'})
    assert resp.status_code == 400


@pytest.mark.parametrize('start,end', [('nan', 'nan'), ('1e20', '1e20'), ('-1', '10')])
def test_dwell_points_junk_epochs_are_400(client, start, end):
    resp = client.get('/api/dwell/points/', {'device_id': 'qn-phone', 'start': start, 'end': end})
    assert resp.status_code == 400
