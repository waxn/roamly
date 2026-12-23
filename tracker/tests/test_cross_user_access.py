"""Another user's ids get a 403/404 everywhere, and change nothing."""
import json
from datetime import date, datetime, timezone as dt_tz

import pytest

from tracker.models import (
    Activity, ActivityPhoto, ActivityVersion, Adventure, AdventureBlurb, CustomPlace, Device, FamilyCircle,
    FamilyMembership, FamilyPlace, Flight, JournalEntry, Location, TrashedLocation,
)

WHEN = datetime(2025, 6, 1, 12, tzinfo=dt_tz.utc)
APP = {'HTTP_X_ROAMLY_CLIENT': 'app'}


@pytest.fixture
def world(django_user_model, client):
    owner = django_user_model.objects.create_user('xo_owner', password='pw')
    stranger = django_user_model.objects.create_user('xo_stranger', password='pw')
    device = Device.objects.create(user=owner, device_id='xo-dev')
    Device.objects.create(user=stranger, device_id='xo-dev-s')
    loc = Location.objects.create(device=device, latitude=1, longitude=1, timestamp=WHEN)
    adv = Adventure.objects.create(device=device, name='Secret', creator=owner,
                                   start_time=WHEN, end_time=WHEN)
    blurb = AdventureBlurb.objects.create(adventure=adv, author=owner, title='Hut', text='')
    act = Activity.objects.create(user=owner, device=device, client_id='c1', title='Ride',
                                  start_time=WHEN, end_time=WHEN)
    ver = ActivityVersion.objects.create(activity=act, number=1)
    aphoto = ActivityPhoto.objects.create(activity=act, image='activities/xo.jpg')
    JournalEntry.objects.create(user=owner, date=date(2025, 6, 1), title='Diary')
    flight = Flight.objects.create(user=owner, date=date(2025, 6, 1), flight_number='XO1')
    circle = FamilyCircle.objects.create(name='Fam', creator=owner)
    FamilyMembership.objects.create(circle=circle, user=owner)
    fplace = FamilyPlace.objects.create(circle=circle, creator=owner, name='Home',
                                        latitude=1, longitude=1)
    place = CustomPlace.objects.create(user=owner, name='Home', latitude=1, longitude=1)
    trashed = TrashedLocation.objects.create(user=owner, device=device, original_id=999,
                                             latitude=2, longitude=2, timestamp=WHEN)
    client.force_login(stranger)
    return dict(owner=owner, loc=loc, adv=adv, blurb=blurb, act=act, ver=ver, aphoto=aphoto, flight=flight,
                circle=circle, fplace=fplace, place=place, trashed=trashed)


DENIED = [
    ('get', '/api/trips/{adv}/'),
    ('post', '/api/trips/{adv}/update/'),
    ('post', '/api/trips/{adv}/delete/'),
    ('get', '/api/trips/{adv}/timeline/'),
    ('get', '/api/trips/{adv}/visits/'),
    ('post', '/api/trips/{adv}/blurbs/{blurb}/update/'),
    ('post', '/api/trips/{adv}/blurbs/{blurb}/delete/'),
    ('post', '/api/trips/{adv}/invite/'),
    ('get', '/api/activities/{act}/'),
    ('get', '/api/activities/{act}/track/'),
    ('get', '/api/activities/{act}/gpx/'),
    ('post', '/api/activities/{act}/update/'),
    ('post', '/api/activities/{act}/delete/'),
    ('get', '/api/activities/{act}/versions/'),
    ('post', '/api/activities/{act}/versions/{ver}/restore/'),
    ('post', '/api/activities/{act}/photos/'),
    ('get', '/api/activities/{act}/share/'),
    ('post', '/api/activities/{act}/share/'),
    ('post', '/api/activities/{act}/share/revoke/'),
    ('post', '/api/activities/photos/{aphoto}/update/'),
    ('post', '/api/activities/photos/{aphoto}/delete/'),
    ('post', '/api/flights/{flight}/track/'),
    ('get', '/api/flights/{flight}/track/points/'),
    ('post', '/api/flights/{flight}/kml/'),
    ('post', '/api/flights/{flight}/update/'),
    ('post', '/api/flights/{flight}/delete/'),
    ('get', '/api/flights/{flight}/pass/'),
    ('get', '/api/family/circles/{circle}/'),
    ('get', '/api/family/circles/{circle}/locations/'),
    ('get', '/api/family/circles/{circle}/places/'),
    ('post', '/api/family/circles/{circle}/rename/'),
    ('post', '/api/family/circles/{circle}/delete/'),
    ('post', '/api/family/places/{fplace}/update/'),
    ('post', '/api/family/places/{fplace}/delete/'),
    ('get', '/api/places/{place}/'),
    ('get', '/api/places/{place}/points/'),
    ('post', '/api/places/{place}/update/'),
    ('post', '/api/places/{place}/delete/'),
    ('post', '/api/editor/points/{loc}/move/'),
]


def _ids(w):
    return {k: getattr(v, 'id', None) for k, v in w.items()}


def _call(client, method, url, body=None):
    if method == 'get':
        return client.get(url, **APP)
    return client.post(url, json.dumps(body or {'name': 'pwned', 'title': 'pwned'}),
                       content_type='application/json', **APP)


@pytest.mark.django_db
@pytest.mark.parametrize('method,url', DENIED)
def test_another_users_object_is_denied(client, world, method, url):
    r = _call(client, method, url.format(**_ids(world)))
    assert r.status_code in (403, 404), (url, r.status_code, r.content[:200])


@pytest.mark.django_db
def test_nothing_of_the_owners_changed(client, world):
    ids = _ids(world)
    for method, url in DENIED:
        _call(client, method, url.format(**ids))
    # Endpoints that take ids in the body only act on the caller's own rows.
    _call(client, 'post', '/api/editor/delete/', {'ids': [ids['loc']]})
    _call(client, 'post', '/api/trash/restore/', {'ids': [ids['trashed']]})
    _call(client, 'post', '/api/trash/empty/', {})
    assert Location.objects.filter(id=ids['loc'], latitude=1).exists()
    assert TrashedLocation.objects.filter(id=ids['trashed']).exists()
    assert Adventure.objects.get(id=ids['adv']).name == 'Secret'
    assert AdventureBlurb.objects.get(id=ids['blurb']).title == 'Hut'
    assert Activity.objects.get(id=ids['act']).title == 'Ride'
    assert ActivityPhoto.objects.get(id=ids['aphoto']).caption == ''
    assert Flight.objects.get(id=ids['flight']).flight_number == 'XO1'
    assert FamilyCircle.objects.get(id=ids['circle']).name == 'Fam'
    assert FamilyPlace.objects.filter(id=ids['fplace']).exists()
    assert CustomPlace.objects.get(id=ids['place']).name == 'Home'
    assert JournalEntry.objects.get(user=world['owner']).title == 'Diary'


@pytest.mark.django_db
def test_lists_show_none_of_the_owners_rows(client, world):
    body = b''.join(client.get(u, **APP).content for u in (
        '/api/trips/', '/api/activities/', '/api/flights/', '/api/places/',
        '/api/journals/', '/api/journals/2025-06-01/', '/api/trash/', '/api/family/circles/'))
    for secret in (b'Secret', b'Ride', b'XO1', b'Diary', b'Fam'):
        assert secret not in body, secret
