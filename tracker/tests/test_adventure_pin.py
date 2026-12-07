"""Adventure PIN: stored hashed, locked out across IPs, revoked on change."""
import importlib
import json
from datetime import datetime, timezone as dt_tz

import pytest
from django.apps import apps as django_apps
from django.core.cache import cache

from tracker.models import Adventure, Device
from tracker.views import _ADVENTURE_PIN_PLACEHOLDER

pytestmark = pytest.mark.django_db

WHEN = datetime(2024, 5, 1, 12, 0, tzinfo=dt_tz.utc)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user('owner', password='pw-123456')


@pytest.fixture
def trip(owner):
    device = Device.objects.create(user=owner, device_id='p1')
    return Adventure.objects.create(device=device, name='Alps', creator=owner, start_time=WHEN,
                                    end_time=WHEN, public_slug='alps')


def _set_pin(client, owner, trip, pin):
    client.force_login(owner)
    r = client.post(f'/api/trips/{trip.id}/update/', content_type='application/json',
                    data=json.dumps({'access_pin': pin}))
    assert r.status_code == 200, r.content
    client.logout()
    trip.refresh_from_db()


def _verify(client, pin, ip='10.0.0.1'):
    return client.post('/api/trip/alps/verify-pin/', content_type='application/json',
                       data=json.dumps({'pin': pin}), REMOTE_ADDR=ip)


def _public(client):
    return client.get('/api/trip/alps/detail/')


def test_pin_is_stored_hashed_and_shown_as_a_placeholder(client, owner, trip):
    _set_pin(client, owner, trip, '4321')
    assert trip.access_pin and '4321' not in trip.access_pin
    client.force_login(owner)
    payload = client.get(f'/api/trips/{trip.id}/').json()
    assert payload['access_pin'] == _ADVENTURE_PIN_PLACEHOLDER and payload['has_pin'] is True
    # A settings save echoes the placeholder back: the PIN stays.
    before = trip.access_pin
    _set_pin(client, owner, trip, _ADVENTURE_PIN_PLACEHOLDER)
    assert trip.access_pin == before
    _set_pin(client, owner, trip, '')
    assert trip.access_pin == ''


def test_unlock_works_and_a_pin_change_revokes_it(client, owner, trip):
    _set_pin(client, owner, trip, '4321')
    assert _public(client).status_code == 403
    assert _verify(client, '0000').status_code == 403
    assert _verify(client, '4321').status_code == 200
    assert _public(client).status_code == 200
    _set_pin(client, owner, trip, '9999')
    assert _public(client).status_code == 403


def test_non_ascii_pin_is_a_wrong_pin_not_a_crash(client, owner, trip):
    _set_pin(client, owner, trip, '4321')
    assert _verify(client, 'ü€').status_code == 403
    # Plain PIN left over from before the migration: the bytes compare too.
    Adventure.objects.filter(pk=trip.pk).update(access_pin='4321')
    assert _verify(client, 'ü€', ip='10.0.0.2').status_code == 403
    assert _verify(client, '4321', ip='10.0.0.3').status_code == 200


def test_wrong_pins_from_many_ips_lock_the_adventure(client, owner, trip):
    _set_pin(client, owner, trip, '4321')
    for i in range(30):
        assert _verify(client, f'{i:04d}', ip=f'10.1.{i}.1').status_code == 403
    assert _verify(client, '4321', ip='10.9.9.9').status_code == 429


def test_migration_hashes_plain_pins_once(trip):
    from django.contrib.auth.hashers import check_password
    mod = importlib.import_module('tracker.migrations.0127_hash_adventure_pin')
    Adventure.objects.filter(pk=trip.pk).update(access_pin='1234')
    mod.hash_existing_pins(django_apps, None)
    trip.refresh_from_db()
    hashed = trip.access_pin
    assert check_password('1234', hashed)
    mod.hash_existing_pins(django_apps, None)
    trip.refresh_from_db()
    assert trip.access_pin == hashed


@pytest.mark.parametrize('version, stored', [(28, '2468'), (29, None)])
def test_restore_takes_plain_and_hashed_pins(client, django_user_model, version, stored):
    from django.contrib.auth.hashers import check_password, make_password
    user = django_user_model.objects.create_user('restorer', password='pw-123456')
    pin = stored or make_password('2468')
    doc = {'meta': {'version': version}, 'devices': [{'device_id': 'p1'}],
           'adventures': [{'device_id': 'p1', 'name': 'Trip', 'start_time': WHEN.isoformat(),
                           'end_time': WHEN.isoformat(), 'access_pin': pin}]}
    from django.core.files.uploadedfile import SimpleUploadedFile
    client.force_login(user)
    r = client.post('/api/import/backup/', {'file': SimpleUploadedFile('b.json', json.dumps(doc).encode())})
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content
    adv = Adventure.objects.get(name='Trip')
    assert adv.access_pin != '2468' and check_password('2468', adv.access_pin)


def test_backup_exports_the_hash_as_format_29(owner, trip, client):
    import io
    from tracker.views import _write_backup_json
    _set_pin(client, owner, trip, '4321')
    buf = io.BytesIO()
    _write_backup_json(owner, buf)
    doc = json.loads(buf.getvalue())
    assert doc['meta']['version'] == 29
    assert doc['adventures'][0]['access_pin'] == trip.access_pin


@pytest.mark.parametrize('plain', ['argon2', 'scrypt', 'pbkdf2_sha256', 'md5'])
def test_a_pin_spelled_like_a_hasher_is_still_a_plain_pin(client, django_user_model, owner, trip, plain):
    """identify_hasher alone read these as already hashed: a restore stored
    them unhashed and the PIN could never be entered."""
    from django.contrib.auth.hashers import check_password, make_password
    from django.core.files.uploadedfile import SimpleUploadedFile
    from tracker.views import _is_pin_hash
    assert not _is_pin_hash(plain) and _is_pin_hash(make_password(plain))

    # Left plain at rest (0127 skips it): the plain comparison still unlocks.
    Adventure.objects.filter(pk=trip.pk).update(access_pin=plain)
    assert _verify(client, 'nope').status_code == 403
    assert _verify(client, plain).status_code == 200

    # An old-format backup carrying it: hashed on restore, then unlockable.
    user = django_user_model.objects.create_user('restorer', password='pw-123456')
    doc = {'meta': {'version': 28}, 'devices': [{'device_id': 'p2'}],
           'adventures': [{'device_id': 'p2', 'name': 'Trip', 'start_time': WHEN.isoformat(),
                           'end_time': WHEN.isoformat(), 'access_pin': plain}]}
    client.force_login(user)
    r = client.post('/api/import/backup/', {'file': SimpleUploadedFile('b.json', json.dumps(doc).encode())})
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content
    adv = Adventure.objects.get(name='Trip')
    assert adv.access_pin != plain and check_password(plain, adv.access_pin)
