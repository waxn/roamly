"""A JSON body of the wrong type, or a non-finite number, is a 400 not a 500."""
import json
from datetime import datetime, timezone as dt_tz

import pytest

from tracker.models import Adventure, AdventureBlurb, Device, JournalEntry

WHEN = datetime(2025, 6, 1, 12, tzinfo=dt_tz.utc)
APP = {'HTTP_X_ROAMLY_CLIENT': 'app'}


@pytest.fixture
def owner(django_user_model, client):
    user = django_user_model.objects.create_user('jb_owner', password='pw')
    client.force_login(user)
    return user


@pytest.fixture
def adventure(owner):
    device = Device.objects.create(user=owner, device_id='jb1')
    return Adventure.objects.create(device=device, name='Alps', creator=owner,
                                    start_time=WHEN, end_time=WHEN, subtitle='keep',
                                    public_slug='alps')


def _post(client, url, body, **extra):
    raw = body if isinstance(body, str) else json.dumps(body)
    return client.post(url, raw, content_type='application/json', **APP, **extra)


@pytest.mark.django_db
@pytest.mark.parametrize('body', ['[1, 2]', '"text"', '7', 'null'])
def test_non_object_bodies_are_rejected(client, adventure, body):
    assert _post(client, f'/api/trips/{adventure.id}/update/', body).status_code == 400
    assert _post(client, '/api/journals/2025-01-01/save/', body).status_code == 400
    assert not JournalEntry.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize('field,value', [
    ('subtitle', 12), ('name', ['x']), ('start_time', 5), ('end_time', {}),
    ('public_slug', 3), ('description', 1.5),
])
def test_update_trip_rejects_wrong_types(client, adventure, field, value):
    r = _post(client, f'/api/trips/{adventure.id}/update/', {field: value})
    assert r.status_code == 400, r.content
    adventure.refresh_from_db()
    assert adventure.subtitle == 'keep' and adventure.name == 'Alps'


@pytest.mark.django_db
def test_update_trip_still_saves_good_values(client, adventure):
    r = _post(client, f'/api/trips/{adventure.id}/update/',
              {'subtitle': 's' * 500, 'name': 'Dolomites', 'end_time': None})
    assert r.status_code == 200, r.content
    adventure.refresh_from_db()
    assert adventure.subtitle == 's' * 400 and adventure.name == 'Dolomites'


@pytest.mark.django_db
@pytest.mark.parametrize('body', [
    '{"latitude": NaN}', '{"longitude": Infinity}', '{"latitude": "nan"}',
    '{"latitude": "north"}', '{"latitude": 91}', '{"title": 4}', '{"latitude": true}',
])
def test_update_blurb_rejects_bad_values(client, adventure, owner, body):
    blurb = AdventureBlurb.objects.create(adventure=adventure, author=owner, title='Hut',
                                          text='', latitude=46.0, longitude=11.0)
    r = _post(client, f'/api/trips/{adventure.id}/blurbs/{blurb.id}/update/', body)
    assert r.status_code == 400, r.content
    blurb.refresh_from_db()
    assert (blurb.title, blurb.latitude, blurb.longitude) == ('Hut', 46.0, 11.0)


@pytest.mark.django_db
def test_update_blurb_accepts_numbers_and_clears(client, adventure, owner):
    blurb = AdventureBlurb.objects.create(adventure=adventure, author=owner, title='Hut', text='')
    r = _post(client, f'/api/trips/{adventure.id}/blurbs/{blurb.id}/update/',
              {'latitude': '46.5', 'longitude': 11, 'location_name': None})
    assert r.status_code == 200, r.content
    blurb.refresh_from_db()
    assert (blurb.latitude, blurb.longitude, blurb.location_name) == (46.5, 11.0, '')


@pytest.mark.django_db
def test_create_blurb_rejects_non_finite_coordinates(client, adventure):
    r = client.post(f'/api/trips/{adventure.id}/blurbs/create/',
                    {'title': 'Hut', 'latitude': 'nan', 'longitude': '11'}, **APP)
    assert r.status_code == 400
    assert not AdventureBlurb.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize('body', [
    {'title': 5}, {'body': ['x']}, {'quick_note': {}}, {'pin': [11, 'NaN']},
    {'pin': [200, 45]}, {'mood': 3},
])
def test_journal_save_rejects_wrong_types(client, owner, body):
    r = _post(client, '/api/journals/2025-01-01/save/', body)
    assert r.status_code == 400, r.content
    assert not JournalEntry.objects.exists()


@pytest.mark.django_db
def test_journal_save_still_saves(client, owner):
    r = _post(client, '/api/journals/2025-01-01/save/',
              {'title': 'Day', 'body': None, 'pin': [11.5, 46.1], 'is_favorite': 1})
    assert r.status_code == 200, r.content
    e = JournalEntry.objects.get()
    assert (e.title, e.body, e.pin_longitude, e.pin_latitude, e.is_favorite) == \
        ('Day', '', 11.5, 46.1, True)
