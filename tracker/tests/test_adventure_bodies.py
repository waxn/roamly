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
