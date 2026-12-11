"""Adventure endpoints answer a null or oversized text field with a 400.

``data.get('title', '').strip()`` raised on null, and a milestone emoji past
ten characters or a title past 200 was refused by Postgres as a 500.
"""
import json
from datetime import datetime, timezone as dt_tz

import pytest

from tracker.models import Adventure, AdventureMilestone, Device

pytestmark = pytest.mark.django_db

WHEN = datetime(2024, 5, 1, 12, 0, tzinfo=dt_tz.utc)


@pytest.fixture
def owner(django_user_model, client):
    user = django_user_model.objects.create_user('adv-owner', password='pw-123456')
    client.force_login(user)
    return user


@pytest.fixture
def trip(owner):
    device = Device.objects.create(user=owner, device_id='ab1')
    return Adventure.objects.create(device=device, name='Coast', creator=owner,
                                    start_time=WHEN, end_time=WHEN)


def post(client, url, body):
    return client.post(url, json.dumps(body), content_type='application/json')


@pytest.mark.parametrize('body', [{'title': None}, {'title': 5}, {'title': 'ok', 'emoji': ['x']}])
def test_milestone_bad_fields_are_400(client, trip, body):
    assert post(client, f'/api/trips/{trip.id}/milestones/create/', body).status_code == 400
    assert not AdventureMilestone.objects.exists()


def test_milestone_long_fields_are_cut(client, trip):
    r = post(client, f'/api/trips/{trip.id}/milestones/create/',
             {'title': 't' * 300, 'emoji': '🏔' * 20})
    assert r.status_code == 200
    m = AdventureMilestone.objects.get()
    assert len(m.title) == 200 and len(m.emoji) == 10 and m.description == ''


def test_add_member_null_username_is_400(client, trip):
    assert post(client, f'/api/trips/{trip.id}/members/add/', {'username': None}).status_code == 400


def test_create_trip_null_start_is_400(client, trip):
    # `trip` creates device ab1: create_trip looks the device up (404) first.
    r = post(client, '/api/trips/create/', {'device_id': 'ab1', 'name': 'X', 'start_time': None})
    assert r.status_code == 400


@pytest.mark.parametrize('start', ['9999-12-31', '0001-01-01T00:00'])
def test_create_trip_edge_year_is_400(client, trip, start):
    r = post(client, '/api/trips/create/', {'device_id': 'ab1', 'name': 'X', 'start_time': start})
    assert r.status_code == 400


def test_update_trip_edge_year_keeps_the_old_start(client, trip):
    r = post(client, f'/api/trips/{trip.id}/update/', {'start_time': '9999-12-31T23:59'})
    assert r.status_code == 200
    trip.refresh_from_db()
    assert trip.start_time == WHEN


def test_create_trip_accepts_the_apps_form_post(client, trip):
    # The Android app's createTrip is @FormUrlEncoded and sends its API key.
    r = client.post('/api/trips/create/', {
        'name': 'Phone trip', 'device_id': 'ab1',
        'start_time': '2026-03-01T10:00:00Z', 'end_time': '',
    }, HTTP_X_ROAMLY_CLIENT='android')
    assert r.status_code == 200, r.content
    created = Adventure.objects.get(id=r.json()['trip_id'])
    assert created.name == 'Phone trip' and created.end_time.year >= 2099


def test_create_trip_form_without_api_header_is_refused(client, trip):
    # A plain cross-site form can't add the header, so it stays a 403.
    r = client.post('/api/trips/create/', {'name': 'X', 'device_id': 'ab1', 'start_time': '2026-03-01'})
    assert r.status_code == 403


def test_create_trip_end_before_start_is_400(client, trip):
    r = post(client, '/api/trips/create/', {'device_id': 'ab1', 'name': 'X',
                                            'start_time': '2026-03-05', 'end_time': '2026-03-01'})
    assert r.status_code == 400


def test_update_trip_end_before_start_is_400(client, trip):
    r = post(client, f'/api/trips/{trip.id}/update/', {'end_time': '2020-01-01T00:00:00Z'})
    assert r.status_code == 400
    trip.refresh_from_db()
    assert trip.end_time == WHEN


def test_update_trip_date_only_end_covers_that_day(client, trip):
    r = post(client, f'/api/trips/{trip.id}/update/', {'end_time': '2024-05-03'})
    assert r.status_code == 200
    trip.refresh_from_db()
    # 23:59:59 in the user's zone; seconds don't depend on which zone.
    assert trip.end_time.second == 59


def test_create_trip_installed_app_now_now_is_ongoing(client, trip):
    # Installed app builds send start = end = the current instant.
    now = '2026-03-01T10:00:00.123Z'
    r = client.post('/api/trips/create/', {
        'name': 'Old app trip', 'device_id': 'ab1', 'start_time': now, 'end_time': now,
    }, HTTP_X_ROAMLY_CLIENT='android')
    assert r.status_code == 200, r.content
    assert Adventure.objects.get(id=r.json()['trip_id']).end_time.year >= 2099
