"""Chronicle's calendar view data (GET /api/layout/calendar/): login required,
only the requesting user's days, local days, newest-first month buckets."""
from datetime import date, datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import tz_utils
from tracker.models import Device, Flight, JournalEntry, Location, UserProfile

pytestmark = pytest.mark.django_db

URL = '/api/layout/calendar/'
NOW = datetime(2026, 6, 19, 18, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(timezone, 'now', lambda: NOW)
    monkeypatch.setattr(tz_utils, 'zone_name_for_user', lambda u: 'America/New_York')
    cache.clear()
    yield
    cache.clear()


def _user(django_user_model, name):
    u = django_user_model.objects.create_user(name, password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def user(django_user_model):
    return _user(django_user_model, 'linus')


@pytest.fixture
def client(user, client):
    client.force_login(user)
    return client


def _points(user, when, n=5):
    dev, _ = Device.objects.get_or_create(user=user, device_id='phone', defaults={'name': 'Phone'})
    for i in range(n):
        Location.objects.create(device=dev, latitude=40.7 + i * 0.001, longitude=-74.0,
                                timestamp=when + timedelta(minutes=i), accuracy=5.0)


def test_requires_login():
    from django.test import Client
    assert Client().get(URL).status_code in (302, 401, 403)


def test_empty_account_has_empty_months(client):
    body = client.get(URL + '?months=2').json()
    assert body['earliest'] is None
    assert list(body['months']) == ['2026-06', '2026-05']
    assert body['months'] == {'2026-06': {}, '2026-05': {}}
    assert body['today'] == '2026-06-19'


def test_bad_params_are_400(client):
    assert client.get(URL + '?from=june').status_code == 400
    assert client.get(URL + '?months=many').status_code == 400


def test_per_day_aggregates_are_local_days(client, user):
    # 02:00 UTC on Jun 10 is 22:00 on Jun 9 in New York.
    _points(user, datetime(2026, 6, 10, 2, 0, tzinfo=dt_timezone.utc), n=4)
    JournalEntry.objects.create(user=user, date=date(2026, 6, 12), title='Coast', quick_note='Swam')
    JournalEntry.objects.create(user=user, date=date(2026, 6, 13), quick_note='Only a note')
    Flight.objects.create(user=user, date=date(2026, 6, 11), flight_number='BA117',
                          dep_iata='LHR', arr_iata='JFK')
    june = client.get(URL + '?from=2026-06&months=1').json()['months']['2026-06']
    assert june['2026-06-09']['p'] == 4
    assert '2026-06-10' not in june
    assert june['2026-06-12'] == {'j': 1, 'n': 1}
    assert june['2026-06-13'] == {'n': 1}
    assert june['2026-06-11'] == {'f': 1}


def test_months_are_newest_first_and_future_is_clamped(client, user):
    _points(user, datetime(2026, 4, 5, 15, 0, tzinfo=dt_timezone.utc))
    body = client.get(URL + '?from=2027-01&months=3').json()
    assert list(body['months']) == ['2026-06', '2026-05', '2026-04']
    assert list(body['months']['2026-04']) == ['2026-04-05']
    assert body['earliest'] == '2026-04'


def test_only_the_requesting_users_data(client, user, django_user_model):
    other = _user(django_user_model, 'mallory')
    _points(other, datetime(2026, 6, 5, 15, 0, tzinfo=dt_timezone.utc))
    JournalEntry.objects.create(user=other, date=date(2026, 6, 6), title='Secret')
    Flight.objects.create(user=other, date=date(2026, 6, 7), flight_number='XX1')
    body = client.get(URL + '?from=2026-06&months=1').json()
    assert body['months']['2026-06'] == {}
    assert body['earliest'] is None
