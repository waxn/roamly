"""Restore: a bad row costs only itself, and what was exported comes back."""
import io
import json
from datetime import datetime, timedelta, timezone as dt_tz

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from tracker.models import (
    Adventure, AdventureBlurb, AdventureMilestone, Device, JournalEntry,
    Location, TripBlog, UserProfile,
)

pytestmark = pytest.mark.django_db

WHEN = datetime(2024, 5, 1, 12, 0, tzinfo=dt_tz.utc)


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('restorer', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


def _restore(client, user, doc):
    client.force_login(user)
    upload = SimpleUploadedFile('backup.json', json.dumps(doc).encode())
    return client.post('/api/import/backup/', {'file': upload}, HTTP_X_CSRFTOKEN='x')


def _loc(n, **over):
    return {'device_id': 'p1', 'latitude': 50 + n / 1000, 'longitude': 1.0,
            'timestamp': (WHEN + timedelta(minutes=n)).isoformat(), **over}


def test_one_rejected_record_does_not_roll_back_the_restore(client, user):
    doc = {
        'meta': {'version': 27},
        'devices': [{'device_id': 'p1'}],
        'locations': [_loc(1), _loc(2, altitude='high'), _loc(3)],
        'journals': [{'date': '2024-05-01', 'title': 'kept'}],
        'trip_blogs': [{
            'name': 'Trip', 'start_date': '2024-05-01', 'members': [],
            'posts': [
                {'author_username': 'restorer', 'text': 'bad',
                 'media': [{'media_type': 'image', 'image': 'tripblog/photos/a.jpg', 'width': 'wide'}]},
                {'author_username': 'restorer', 'text': 'good'},
            ],
        }],
    }
    r = _restore(client, user, doc)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body['errors'] >= 2
    assert body['restored']['locations'] == Location.objects.count() == 2
    assert JournalEntry.objects.get(user=user).title == 'kept'
    assert [p.text for p in TripBlog.objects.get().posts.all()] == ['good']


def test_restoring_twice_does_not_count_duplicates(client, user):
    doc = {'meta': {'version': 27}, 'devices': [{'device_id': 'p1'}], 'locations': [_loc(1)]}
    assert _restore(client, user, doc).json()['restored']['locations'] == 1
    assert _restore(client, user, doc).json()['restored']['locations'] == 0


def test_round_trip_keeps_covers_timestamps_and_preferences(client, user, django_user_model):
    from tracker.views import _write_backup_json

    device = Device.objects.create(user=user, device_id='p1', name='Phone')
    adv = Adventure.objects.create(device=device, name='Alps', creator=user,
                                   start_time=WHEN, end_time=WHEN)
    Adventure.objects.filter(pk=adv.pk).update(created_at=WHEN)
    cover_prefix = Adventure._meta.get_field('cover_image').upload_to
    Adventure.objects.filter(pk=adv.pk).update(cover_image=f'{cover_prefix}a.jpg')
    blurb = AdventureBlurb.objects.create(adventure=adv, author=user, title='Hut', text='x',
                                          latitude=1.0, longitude=2.0)
    stone = AdventureMilestone.objects.create(adventure=adv, author=user, title='Top', date=WHEN)
    AdventureBlurb.objects.filter(pk=blurb.pk).update(created_at=WHEN)
    AdventureMilestone.objects.filter(pk=stone.pk).update(created_at=WHEN)
    UserProfile.objects.filter(user=user).update(
        distance_unit='mph', summary_weekly=True, journal_auto_weather=False,
        ai_api_key='secret-key', totp_secret='SECRETSECRET')

    buf = io.BytesIO()
    _write_backup_json(user, buf)
    raw = buf.getvalue()
    assert b'secret-key' not in raw and b'SECRETSECRET' not in raw

    Adventure.objects.all().delete()
    Device.objects.all().delete()
    other = django_user_model.objects.create_user('fresh', password='pw-123456')
    r = _restore(client, other, json.loads(raw))
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content

    back = Adventure.objects.get()
    assert back.cover_image.name == f'{cover_prefix}a.jpg'
    assert back.created_at == WHEN
    assert back.blurbs.get().created_at == WHEN
    assert back.milestones.get().created_at == WHEN
    profile = UserProfile.objects.get(user=other)
    assert (profile.distance_unit, profile.summary_weekly, profile.journal_auto_weather) == ('mph', True, False)
    assert profile.ai_api_key == '' and profile.totp_secret == ''
