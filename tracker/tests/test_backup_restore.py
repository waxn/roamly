"""Restore: a bad row costs only itself, and what was exported comes back."""
import io
import json
import os
import zipfile
from datetime import datetime, timedelta, timezone as dt_tz

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from tracker.models import (
    Adventure, AdventureBlurb, AdventureMilestone, Device, DeviceOverlap,
    JournalEntry, Location, TrashedLocation, TripBlog, UserProfile,
)

pytestmark = pytest.mark.django_db

WHEN = datetime(2024, 5, 1, 12, 0, tzinfo=dt_tz.utc)


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('restorer', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


def _restore(client, user, doc, media=None):
    """POST a backup: plain JSON, or a zip carrying ``media`` {name: bytes}."""
    client.force_login(user)
    if media is None:
        upload = SimpleUploadedFile('backup.json', json.dumps(doc).encode())
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('backup.json', json.dumps(doc))
            for name, content in media.items():
                zf.writestr(f'media/{name}', content)
        upload = SimpleUploadedFile('backup.zip', buf.getvalue())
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
    r = _restore(client, user, doc, media={'tripblog/photos/a.jpg': b'jpg'})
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
    r = _restore(client, other, json.loads(raw), media={f'{cover_prefix}a.jpg': b'jpg'})
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content

    back = Adventure.objects.get()
    assert back.cover_image.name == f'{cover_prefix}a.jpg'
    assert back.created_at == WHEN
    assert back.blurbs.get().created_at == WHEN
    assert back.milestones.get().created_at == WHEN
    profile = UserProfile.objects.get(user=other)
    assert (profile.distance_unit, profile.summary_weekly, profile.journal_auto_weather) == ('mph', True, False)
    assert profile.ai_api_key == '' and profile.totp_secret == ''


def test_locations_stream_writes_every_field_in_order(user, django_user_model):
    """The exact JSON of the locations section: field names, order and values."""
    from tracker.views import _write_backup_json

    phone = Device.objects.create(user=user, device_id='p1', name='Phone')
    watch = Device.objects.create(user=user, device_id='w1', name='Watch')
    stranger = django_user_model.objects.create_user('stranger', password='pw-123456')
    theirs = Device.objects.create(user=stranger, device_id='x1')
    when = WHEN.replace(microsecond=123456)

    Location.objects.create(
        device=watch, latitude=-33.5, longitude=151.25, timestamp=when + timedelta(minutes=1))
    first = Location.objects.create(
        device=phone, latitude=59.5, longitude=18.25, accuracy=4.5, speed=0.0, battery=80.0,
        timestamp=when, city='Malmö', state='Skåne', country='Sverige', country_code='SE',
        place_name='Café "Ä" \\ 東京\n2')
    Location.objects.filter(pk=first.pk).update(altitude=float('nan'))
    Location.objects.create(device=theirs, latitude=1.0, longitude=2.0, timestamp=when)
    overlap = DeviceOverlap.objects.create(
        user=user, device_a=phone, device_b=watch, start_time=WHEN, end_time=WHEN)
    for reason, minute in (('overlap', -5), ('deleted', -4)):
        TrashedLocation.objects.create(
            user=user, device=watch, original_id=1, latitude=10.0, longitude=20.0,
            altitude=3.0, timestamp=when + timedelta(minutes=minute), reason=reason,
            overlap=overlap if reason == 'overlap' else None)

    buf = io.BytesIO()
    _write_backup_json(user, buf)
    doc = dict(json.loads(buf.getvalue(), object_pairs_hook=list))

    def expected(device_id, lat, lon, ts, altitude=None, accuracy=None, speed=None,
                 battery=None, city='', state='', country='', code='', place=''):
        return [('device_id', device_id), ('latitude', lat), ('longitude', lon),
                ('altitude', altitude), ('accuracy', accuracy), ('speed', speed),
                ('battery', battery), ('timestamp', ts), ('city', city), ('state', state),
                ('country', country), ('country_code', code), ('place_name', place)]

    # Visible points oldest first, then overlap-hidden ones; trash stays out.
    assert doc['locations'] == [
        expected('p1', 59.5, 18.25, '2024-05-01T12:00:00.123Z', accuracy=4.5, speed=0.0,
                 battery=80.0, city='Malmö', state='Skåne', country='Sverige', code='SE',
                 place='Café "Ä" \\ 東京\n2'),
        expected('w1', -33.5, 151.25, '2024-05-01T12:01:00.123Z'),
        expected('w1', 10.0, 20.0, '2024-05-01T11:55:00.123Z', altitude=3.0)
        + [('hidden', 'overlap'), ('overlap_ref', overlap.id)],
    ]
    assert dict(doc['counts'])['locations'] == 3


def test_restore_cannot_claim_a_file_it_does_not_carry(client, user, django_user_model, settings):
    """A backup naming another account's file must not attach it to the
    restorer's rows (from where "remove picture" would delete it)."""
    victim = django_user_model.objects.create_user('victim', password='pw-123456')
    path = os.path.join(settings.MEDIA_ROOT, 'profiles', 'victim.jpg')
    os.makedirs(os.path.dirname(path))
    with open(path, 'wb') as fh:
        fh.write(b'original')
    UserProfile.objects.create(user=victim, profile_picture='profiles/victim.jpg')
    doc = {'meta': {'version': 28}, 'profile': {'profile_picture': 'profiles/victim.jpg'},
           'journals': [{'date': '2024-05-01', 'photos': [{'image': 'journals/x.jpg'}]}]}

    assert _restore(client, user, doc).status_code == 200
    assert not UserProfile.objects.get(user=user).profile_picture

    # Carrying a file under the victim's name does not help either: the name
    # is in use, so it is neither attached nor written over.
    r = _restore(client, user, doc, media={'profiles/victim.jpg': b'evil'})
    assert r.status_code == 200
    assert not UserProfile.objects.get(user=user).profile_picture
    with open(path, 'rb') as fh:
        assert fh.read() == b'original'


def test_restore_extracts_only_files_its_rows_use(client, user, settings):
    doc = {'meta': {'version': 28},
           'journals': [{'date': '2024-05-01', 'photos': [{'image': 'journals/kept.jpg'}]}]}
    r = _restore(client, user, doc, media={'journals/kept.jpg': b'jpg', 'journals/stray.jpg': b'x'})
    assert r.status_code == 200, r.content
    assert r.json()['restored']['media_files'] == 1
    assert JournalEntry.objects.get(user=user).photos.get().image.name == 'journals/kept.jpg'
    assert os.path.exists(os.path.join(settings.MEDIA_ROOT, 'journals', 'kept.jpg'))
    assert not os.path.exists(os.path.join(settings.MEDIA_ROOT, 'journals', 'stray.jpg'))


def test_interrupted_media_write_leaves_no_truncated_file(client, user, settings, monkeypatch):
    """A file cut short mid-restore used to stay at its final path, and the
    next restore refused to replace it: a broken photo forever."""
    import shutil
    doc = {'meta': {'version': 28},
           'journals': [{'date': '2024-05-01', 'photos': [{'image': 'journals/p.jpg'}]}]}
    real_copy = shutil.copyfileobj

    def dies_halfway(src, dst, *a, **k):
        dst.write(src.read(2))
        raise OSError('disk full')

    monkeypatch.setattr(shutil, 'copyfileobj', dies_halfway)
    r = _restore(client, user, doc, media={'journals/p.jpg': b'full-photo'})
    assert r.status_code == 200 and r.json()['errors'] == 1
    folder = os.path.join(settings.MEDIA_ROOT, 'journals')
    assert os.listdir(folder) == []

    monkeypatch.setattr(shutil, 'copyfileobj', real_copy)
    JournalEntry.objects.all().delete()
    r = _restore(client, user, doc, media={'journals/p.jpg': b'full-photo'})
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content
    with open(os.path.join(folder, 'p.jpg'), 'rb') as fh:
        assert fh.read() == b'full-photo'


def test_restore_never_acts_for_another_account(client, user, django_user_model):
    """Names in a backup are user-supplied: nobody else may be made a creator,
    author, member or alert recipient by restoring a file."""
    from tracker.models import (
        AdventureComment, AdventureMember, FamilyCircle, FamilyMembership,
        FamilyPlaceAlert, HealthSample, TripBlogMember, TripComment, TripPost,
    )
    victim = django_user_model.objects.create_user('victim', password='pw-123456')
    doc = {
        'meta': {'version': 28, 'username': 'old-me'},
        'devices': [{'device_id': 'p1'}],
        'adventures': [{
            'device_id': 'p1', 'name': 'A', 'start_time': WHEN.isoformat(),
            'creator_username': 'victim',
            'members': [{'username': 'victim', 'role': 'creator'},
                        {'username': 'old-me', 'role': 'boss', 'accepted_at': WHEN.isoformat()}],
            'blurbs': [{'title': 'B', 'author_username': 'victim',
                        'comments': [{'author_username': 'victim', 'text': 'hi'}]}],
        }],
        'family_circles': [{
            'name': 'Fam',
            'members': [{'username': 'victim', 'role': 'creator'}, {'username': 'restorer', 'role': 'creator'}],
            'places': [{'name': 'Home', 'latitude': 1, 'longitude': 2, 'creator_username': 'victim',
                        'alerts': [{'username': 'victim'}, {'username': 'restorer'}]}],
        }],
        'trip_blogs': [{
            'name': 'T', 'start_date': '2024-05-01',
            'members': [{'username': 'victim'}],
            'posts': [{'author_username': 'victim', 'text': 'p',
                       'comments': [{'member_username': 'victim', 'text': 'c'}]}],
        }],
        'health_samples': [{'kind': 'evil', 'start_time': WHEN.isoformat(), 'external_id': 'x', 'value': 1}],
    }
    r = _restore(client, user, doc)
    assert r.status_code == 200, r.content

    adv = Adventure.objects.get()
    assert adv.creator == user
    assert list(AdventureMember.objects.values_list('user__username', 'role')) == [('restorer', 'member')]
    assert adv.blurbs.get().author == user
    comment = AdventureComment.objects.get()
    assert comment.author is None and comment.guest_name == 'victim'

    circle = FamilyCircle.objects.get()
    assert list(FamilyMembership.objects.filter(circle=circle).values_list('user__username', flat=True)) == ['restorer']
    assert list(FamilyPlaceAlert.objects.values_list('user__username', flat=True)) == ['restorer']
    assert circle.places.get().creator == user

    assert list(TripBlogMember.objects.values_list('user__username', 'role')) == [('restorer', 'owner')]
    assert TripPost.objects.get().author == user
    tc = TripComment.objects.get()
    assert tc.member is None and tc.guest_name == 'victim'

    assert not HealthSample.objects.exists()
    assert not victim.adventure_memberships.exists() and not victim.family_memberships.exists()


def test_round_trip_keeps_every_user_content_section(client, user, django_user_model, settings):
    """Export, wipe the account, restore into a fresh one: each section comes back."""
    from datetime import date

    from django.contrib.auth.models import User
    from tracker.models import (
        Activity, ActivityVersion, AdventureDayNote, CustomPlace, FamilyCircle,
        FamilyMembership, FamilyPlace, FamilyPlaceAlert, Flight, HealthSample, HealthWorkout,
        PlannedStop,
    )
    from tracker.views import _write_backup_json

    device = Device.objects.create(user=user, device_id='p1', name='Phone')
    Location.objects.create(device=device, latitude=50.0, longitude=1.0, timestamp=WHEN)
    act = Activity.objects.create(user=user, device=device, client_id='c1', kind='ride',
                                  title='Ride', start_time=WHEN, end_time=WHEN + timedelta(hours=1))
    ActivityVersion.objects.create(activity=act, number=1, reason='edit',
                                   snapshot={'title': 'Before'})
    pass_name = 'boarding_passes/0123456789ab.jpg'   # restore only takes generated names
    Flight.objects.create(user=user, date=date(2024, 5, 2), flight_number='LH123',
                          dep_iata='MUC', arr_iata='LHR', seat='12A', booking_ref='ABC123',
                          boarding_pass_image=pass_name)
    circle = FamilyCircle.objects.create(name='Fam', creator=user)
    FamilyMembership.objects.create(circle=circle, user=user)
    fplace = FamilyPlace.objects.create(circle=circle, creator=user, name='School',
                                        latitude=50.1, longitude=1.1)
    FamilyPlaceAlert.objects.create(place=fplace, user=user, on_enter=True)
    HealthSample.objects.create(user=user, kind='steps', value=4321, start_time=WHEN,
                                end_time=WHEN + timedelta(hours=1), external_id='hs1')
    HealthWorkout.objects.create(user=user, external_id='hw1', start_time=WHEN,
                                 end_time=WHEN + timedelta(hours=1), title='Swim')
    CustomPlace.objects.create(user=user, name='Office', latitude=50.2, longitude=1.2,
                               radius_m=80, notes='desk')
    adv = Adventure.objects.create(device=device, name='Alps', creator=user,
                                   start_time=WHEN, end_time=WHEN + timedelta(days=3))
    AdventureDayNote.objects.create(adventure=adv, author=user, date=date(2024, 5, 2),
                                    title='Day 2', body='Rain')
    PlannedStop.objects.create(adventure=adv, name='Hut', nights=2, latitude=46.5, longitude=11.3)

    buf = io.BytesIO()
    _write_backup_json(user, buf)
    doc = json.loads(buf.getvalue())
    User.objects.filter(pk=user.pk).delete()
    assert not Activity.objects.exists() and not Flight.objects.exists()

    fresh = django_user_model.objects.create_user('fresh2', password='pw-123456')
    r = _restore(client, fresh, doc, media={pass_name: b'jpg'})
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content

    assert Location.objects.filter(device__user=fresh).count() == 1
    act = Activity.objects.get(user=fresh)
    assert (act.kind, act.title) == ('ride', 'Ride')
    ver = act.versions.get()
    assert (ver.number, ver.reason, ver.snapshot['title']) == (1, 'edit', 'Before')
    flight = Flight.objects.get(user=fresh)
    assert (flight.flight_number, flight.dep_iata, flight.seat, flight.booking_ref) == \
        ('LH123', 'MUC', '12A', 'ABC123')
    assert flight.boarding_pass_image.name == pass_name
    assert os.path.exists(os.path.join(settings.MEDIA_ROOT, pass_name))
    circle = FamilyCircle.objects.get(creator=fresh)
    assert circle.name == 'Fam'
    assert FamilyMembership.objects.filter(circle=circle, user=fresh).exists()
    place = FamilyPlace.objects.get(circle=circle)
    assert place.name == 'School'
    assert FamilyPlaceAlert.objects.filter(place=place, user=fresh, on_enter=True).exists()
    assert HealthSample.objects.get(user=fresh).value == 4321
    assert HealthWorkout.objects.get(user=fresh).title == 'Swim'
    cp = CustomPlace.objects.get(user=fresh)
    assert (cp.name, cp.radius_m, cp.notes) == ('Office', 80, 'desk')
    adv = Adventure.objects.get(device__user=fresh)
    note = adv.day_notes.get()
    assert (note.date, note.title, note.body, note.author_id) == (date(2024, 5, 2), 'Day 2', 'Rain', fresh.id)
    stop = adv.planned_stops.get()
    assert (stop.name, stop.nights) == ('Hut', 2)


@pytest.mark.parametrize('as_zip', [True, False], ids=['data-only zip', 'legacy json'])
def test_restore_without_media_keeps_photos_whose_files_are_on_disk(
        client, user, django_user_model, settings, as_zip):
    """A data-only zip or a .json carries no files. When MEDIA_ROOT still has
    them, the photo rows come back with captions, order and Story ids;
    restore used to drop every one of them."""
    from datetime import date

    from django.contrib.auth.models import User
    from tracker.models import AdventureBlurbPhoto, JournalPhoto
    from tracker.views import _write_backup_json

    def put(name):
        path = os.path.join(settings.MEDIA_ROOT, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as fh:
            fh.write(b'jpg')
        return name

    device = Device.objects.create(user=user, device_id='p1', name='Phone')
    entry = JournalEntry.objects.create(user=user, date=date(2024, 5, 1), title='Day')
    JournalPhoto.objects.create(entry=entry, image=put('journals/a.jpg'),
                                thumbnail=put('journals/thumbs/a.jpg'), caption='Lake', order=1)
    JournalPhoto.objects.create(entry=entry, image=put('journals/b.jpg'), caption='Hill', order=0)
    adv = Adventure.objects.create(device=device, name='Alps', creator=user,
                                   start_time=WHEN, end_time=WHEN + timedelta(days=1))
    blurb = AdventureBlurb.objects.create(adventure=adv, author=user, title='Hut', text='')
    photo = AdventureBlurbPhoto.objects.create(blurb=blurb, image=put('adventures/blurbs/h.jpg'))
    adv.body = [{'type': 'photo_grid', 'content': {'photo_ids': [photo.id]}}]
    adv.save(update_fields=['body'])
    # Another account's file, also unchanged on disk: never attachable.
    victim = django_user_model.objects.create_user('victim', password='pw-123456')
    v_entry = JournalEntry.objects.create(user=victim, date=date(2024, 5, 1))
    JournalPhoto.objects.create(entry=v_entry, image=put('journals/victim.jpg'))

    buf = io.BytesIO()
    _write_backup_json(user, buf)
    doc = json.loads(buf.getvalue())
    doc['journals'][0]['photos'].append({'image': 'journals/victim.jpg', 'caption': 'stolen'})
    User.objects.filter(pk=user.pk).delete()   # rows go, the files stay

    fresh = django_user_model.objects.create_user('fresh3', password='pw-123456')
    r = _restore(client, fresh, doc, media={} if as_zip else None)
    assert r.status_code == 200, r.content

    photos = JournalPhoto.objects.filter(entry__user=fresh).order_by('order')
    assert [(p.image.name, p.caption) for p in photos] == [('journals/b.jpg', 'Hill'), ('journals/a.jpg', 'Lake')]
    assert photos[1].thumbnail.name == 'journals/thumbs/a.jpg'
    adv = Adventure.objects.get(device__user=fresh)
    new_photo = AdventureBlurbPhoto.objects.get(blurb__adventure=adv)
    assert new_photo.image.name == 'adventures/blurbs/h.jpg'
    assert adv.body[0]['content']['photo_ids'] == [new_photo.id]
    assert JournalPhoto.objects.filter(image='journals/victim.jpg').count() == 1
    assert r.json()['restored']['media_files'] == 0


def test_restore_without_media_still_drops_photos_whose_files_are_gone(client, user):
    """No file in the archive and none on disk: the row is not created, so its
    free name cannot later be filled by someone else's restore."""
    from tracker.models import JournalPhoto
    doc = {'meta': {'version': 28},
           'journals': [{'date': '2024-05-01', 'photos': [{'image': 'journals/gone.jpg'}]}]}
    assert _restore(client, user, doc, media={}).status_code == 200
    assert not JournalPhoto.objects.exists()
