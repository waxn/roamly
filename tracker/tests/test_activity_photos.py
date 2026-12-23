"""Photos on activities: upload, limits, ownership, files, backup and restore."""
import io
import json
import os
from datetime import datetime, timezone as dt_tz

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from tracker import activity_photos
from tracker.backup_tasks import _build_activities_data, _get_user_media_files
from tracker.models import Activity, ActivityPhoto, Device, UserProfile
from tracker.tests.test_backup_restore import _restore

pytestmark = pytest.mark.django_db
WHEN = datetime(2025, 6, 1, 12, tzinfo=dt_tz.utc)


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('ph_owner', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


def _activity(user, cid='c1'):
    dev, _ = Device.objects.get_or_create(user=user, device_id=f'd-{user.id}')
    return Activity.objects.create(user=user, device=dev, client_id=cid, kind='walk',
                                   start_time=WHEN, end_time=WHEN)


def _jpeg(size=(400, 200), exif=None, name='p.jpg'):
    buf = io.BytesIO()
    Image.new('RGB', size, (200, 80, 20)).save(buf, 'JPEG', **({'exif': exif} if exif else {}))
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


def _add(client, act, *files):
    return client.post(f'/api/activities/{act.id}/photos/', {'photos': list(files)}, HTTP_X_ROAMLY_CLIENT='app')


def test_add_caption_and_remove(client, user, settings):
    client.force_login(user)
    act = _activity(user)
    r = _add(client, act, _jpeg(), _jpeg())
    assert r.status_code == 200, r.content
    assert len(r.json()['photos']) == 2 and r.json()['rejected'] == []
    # On the activity at once, though its detail payload is cached for a day.
    got = client.get(f'/api/activities/{act.id}/').json()['activity']['photos']
    assert [p['id'] for p in got] == [p['id'] for p in r.json()['photos']]
    assert client.get(got[0]['url']).status_code == 200

    pid = got[0]['id']
    r = client.post(f'/api/activities/photos/{pid}/update/', json.dumps({'caption': ' Bridge '}),
                    content_type='application/json')
    assert r.json()['photo']['caption'] == 'Bridge'

    p = ActivityPhoto.objects.get(pk=pid)
    paths = [p.image.path, p.thumbnail.path]
    assert client.post(f'/api/activities/photos/{pid}/delete/', HTTP_X_ROAMLY_CLIENT='app').status_code == 200
    assert not any(os.path.exists(x) for x in paths)
    assert act.photos.count() == 1


def test_stored_upright_and_without_metadata(client, user):
    client.force_login(user)
    act = _activity(user)
    exif = Image.Exif()
    exif[0x0112] = 6                       # taken with the phone on its side
    exif.get_ifd(0x8825)[1] = 'N'          # GPS
    exif.get_ifd(0x8825)[2] = (42.0, 17.0, 0.0)
    _add(client, act, _jpeg(exif=exif.tobytes()))
    p = act.photos.get()
    for f in (p.image, p.thumbnail):
        im = Image.open(f.path)
        assert im.height > im.width
        assert not dict(im.getexif()) and not im.getexif().get_ifd(0x8825)


def test_one_bad_file_does_not_stop_the_others_and_is_reported(client, user, monkeypatch):
    client.force_login(user)
    act = _activity(user)
    bad = SimpleUploadedFile('x.jpg', b'<svg onload=alert(1)>', content_type='image/jpeg')
    r = _add(client, act, bad, _jpeg())
    assert r.status_code == 200
    assert len(r.json()['photos']) == 1 and r.json()['rejected'][0]['name'] == 'x.jpg'
    assert _add(client, act, bad).status_code == 400

    monkeypatch.setattr(activity_photos, 'MAX_PHOTOS', 2)
    r = _add(client, act, _jpeg(), _jpeg())
    assert len(r.json()['photos']) == 1 and '2 photos' in r.json()['rejected'][0]['error']


def test_files_are_the_owners_only(client, user, django_user_model):
    client.force_login(user)
    act = _activity(user)
    _add(client, act, _jpeg())
    p = act.photos.get()
    client.force_login(django_user_model.objects.create_user('ph_other', password='pw-123456'))
    for name in (p.image.name, p.thumbnail.name):
        assert client.get(f'/media/{name}').status_code == 404
    assert _add(client, act, _jpeg()).status_code == 404
    client.logout()
    assert client.get(f'/media/{p.image.name}').status_code == 404


def test_deleting_the_activity_removes_its_files(client, user):
    client.force_login(user)
    act = _activity(user)
    _add(client, act, _jpeg())
    p = act.photos.get()
    assert client.post(f'/api/activities/{act.id}/delete/', HTTP_X_ROAMLY_CLIENT='app').status_code == 200
    assert not os.path.exists(p.image.path) and not os.path.exists(p.thumbnail.path)


def test_backup_carries_photos_and_restore_brings_them_back(client, user, settings):
    client.force_login(user)
    act = _activity(user)
    _add(client, act, _jpeg())
    p = act.photos.get()
    ActivityPhoto.objects.filter(pk=p.pk).update(caption='Bridge')
    names = [p.image.name, p.thumbnail.name]
    assert set(names) <= set(_get_user_media_files(user))
    doc = json.loads(json.dumps({'meta': {'version': 32}, 'devices': [{'device_id': act.device.device_id, 'name': 'd'}],
                                 'activities': _build_activities_data(user)}, default=str))
    files = {n: open(os.path.join(settings.MEDIA_ROOT, n), 'rb').read() for n in names}
    client.post(f'/api/activities/{act.id}/delete/', HTTP_X_ROAMLY_CLIENT='app')

    r = _restore(client, user, doc, media=files)
    assert r.status_code == 200, r.content
    back = Activity.objects.get(user=user, client_id='c1').photos.get()
    assert back.caption == 'Bridge' and [back.image.name, back.thumbnail.name] == names


def test_restore_refuses_a_path_outside_the_activity_folder(client, user):
    act = _activity(user, cid='gone')
    doc = json.loads(json.dumps({'meta': {'version': 32}, 'devices': [{'device_id': act.device.device_id, 'name': 'd'}],
                                 'activities': _build_activities_data(user)}, default=str))
    act.delete()
    doc['activities'][0]['photos'] = [{'image': '../../etc/passwd'}, {'image': 'journals/x.jpg'}]
    assert _restore(client, user, doc, media={'journals/x.jpg': b'x'}).status_code == 200
    assert not ActivityPhoto.objects.exists()
