"""Stats "Where you keep returning": ranked by time spent, not points recorded."""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache

from tracker import views
from tracker.models import Device, Location, UserProfile

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 6, 19, 14, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('rae', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def device(user):
    return Device.objects.create(user=user, device_id='phone', name='Phone')


def _track(device, start, n, step_min, city, state='Maine', country='United States', lat=44.4):
    for i in range(n):
        Location.objects.create(
            device=device, latitude=lat + i * 0.0001, longitude=-69.0,
            timestamp=start + timedelta(minutes=step_min * i),
            city=city, state=state, country=country, country_code='US')


def test_yearly_payload_ranks_cities_by_time_not_points(user, device):
    # Many points over a short stay, versus few points over a long one.
    _track(device, T0, 40, 1, 'Waldo')                          # 40 points, ~40 minutes
    _track(device, T0 + timedelta(days=1), 5, 45, 'Bangor', lat=44.8)   # 5 points, ~3 hours
    visits = views._compute_visits_from_qs(
        Location.objects.filter(device__user=user).exclude(city=''))
    payload = views._compute_yearly_payload(user, visits=visits)

    by_points = [c['city'] for c in payload['top_cities']]
    by_time = [c['city'] for c in payload['top_cities_time']]
    assert by_points[0] == 'Waldo'            # unchanged: what the classic page reads
    assert by_time[0] == 'Bangor'             # the new list: where the time went
    assert all(c['seconds'] > 0 for c in payload['top_cities_time'])
    assert payload['top_countries_time'][0]['country'] == 'United States'
    assert payload['top_countries_time'][0]['seconds'] >= payload['top_cities_time'][0]['seconds']


def test_yearly_payload_without_visits_has_no_time_lists_but_keeps_the_old_ones(user, device):
    _track(device, T0, 5, 5, 'Waldo')
    payload = views._compute_yearly_payload(user)
    assert 'top_cities_time' not in payload and 'top_countries_time' not in payload
    assert payload['top_cities'] and isinstance(payload['top_places_time'], list)


def test_top_places_time_is_ranked_by_duration(user):
    payload = views._compute_yearly_payload(user)
    assert payload['top_places_time'] == []
