"""Editing a recorded activity: crop, expand into history, cut, pauses, versions.

The recording (ActivityTrack.raw) and history are never rewritten; an edit is an
overlay, every edit keeps the previous state as a version, and the figures are
recomputed from whatever is in the window now.
"""
import math
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache

from tracker import activity_track
from tracker.editor_tasks import _make_location
from tracker.models import Activity, ActivityTrack, ActivityVersion, Device, Location, UserProfile

T0 = datetime(2025, 6, 10, 10, 0, tzinfo=dt_timezone.utc)
SPEED = 5.0                       # m/s, a steady jog
LAT = 10.0                        # not 0: the pipeline drops (0, 0) as a null fix
DEG_PER_M = 1.0 / (111195.0 * math.cos(math.radians(LAT)))   # eastward


# ── pure interval maths (no database) ────────────────────────────────────────

def test_edit_plan_splits_sources_and_elapsed():
    p = activity_track.edit_plan((0, 100), cuts=[(40, 45)], recorded=(10, 90),
                                 pauses=[(20, 30, True), (50, 60, False)])
    assert p['excluded'] == [(40.0, 45.0), (50.0, 60.0)]
    assert p['recorded'] == [(10.0, 20.0), (30.0, 40.0), (45.0, 50.0), (60.0, 90.0)]
    # Before and after the recording, and the kept pause, come from history.
    assert p['history'] == [(0.0, 10.0), (20.0, 30.0), (90.0, 100.0)]
    assert p['active_s'] == 85.0


def test_edit_plan_without_a_track_reads_history_minus_cuts():
    p = activity_track.edit_plan((0, 100), cuts=[(10, 20)])
    assert p['recorded'] == []
    assert p['history'] == [(0.0, 10.0), (20.0, 100.0)]


def test_split_segments_breaks_at_a_short_cut():
    pts = [(t, 0, 0, None, 5, None) for t in range(0, 20)]
    assert len(activity_track.split_segments(pts)) == 1
    segs = activity_track.split_segments(pts, breaks=[9.5, 12.5])
    assert [len(s) for s in segs] == [10, 3, 7]


def test_interval_helpers():
    assert activity_track.merge_intervals([(5, 6), (1, 3), (2, 4), (7, 7)]) == [(1.0, 4.0), (5.0, 6.0)]
    assert activity_track.subtract_intervals([(0, 10)], [(2, 3), (5, 12)]) == [(0.0, 2.0), (3.0, 5.0)]
    assert activity_track.intersect_intervals([(0, 5), (8, 12)], [(3, 9)]) == [(3.0, 5.0), (8.0, 9.0)]
    iv = [(0.0, 1.0), (5.0, 6.0)]
    assert activity_track.in_any(5.5, iv) and not activity_track.in_any(3, iv)


# ── endpoints ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('rider', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def client_in(client, user):
    client.force_login(user)
    return client


@pytest.fixture
def device(user):
    return Device.objects.create(user=user, device_id='phone', name='Phone')


def _lon_at(t_s):
    """Longitude after jogging east for ``t_s`` seconds from lon 0."""
    return t_s * SPEED * DEG_PER_M


def _ride(user, device, seconds=600, pauses=()):
    act = Activity.objects.create(
        user=user, device=device, client_id='r1', kind='run',
        start_time=T0, end_time=T0 + timedelta(seconds=seconds),
        recorded_start=T0, recorded_end=T0 + timedelta(seconds=seconds),
        pauses=[list(p) for p in pauses])
    paused = [(a - T0.timestamp(), b - T0.timestamp()) for a, b, _k in pauses]
    rows = [[int((T0.timestamp() + s) * 1000), LAT, _lon_at(s), 10.0, 5.0, SPEED]
            for s in range(seconds + 1) if not any(a < s < b for a, b in paused)]
    ActivityTrack.objects.create(activity=act, raw=activity_track.pack(rows), raw_count=len(rows),
                                 chunks_received=1, complete=True)
    return act


def _history(device, start_s, end_s, step=5):
    """Ordinary tracking fixes, continuing the same jog, ``start_s``..``end_s`` from T0."""
    objs = [_make_location(device, _lon_at(s), LAT, T0 + timedelta(seconds=s),
                           altitude=10.0, accuracy=5.0, speed=SPEED)
            for s in range(start_s, end_s + 1, step)]
    Location.objects.bulk_create(objs)


def _get(client, act):
    return client.get(f'/api/activities/{act.id}/').json()['activity']


def _post(client, act, body):
    return client.post(f'/api/activities/{act.id}/update/', body, content_type='application/json')


def _iso(s):
    return (T0 + timedelta(seconds=s)).isoformat()


@pytest.mark.django_db
def test_crop_recomputes_and_keeps_a_version(client_in, user, device):
    act = _ride(user, device)
    before = _get(client_in, act)
    assert before['distance_km'] == pytest.approx(3.0, rel=0.05)

    r = _post(client_in, act, {'end': _iso(300)})
    assert r.status_code == 200, r.content
    after = r.json()['activity']
    assert after['elapsed_seconds'] == 300
    assert after['distance_km'] == pytest.approx(1.5, rel=0.06)
    assert after['revision'] == 1
    # The recording itself is untouched.
    assert ActivityTrack.objects.get(activity=act).raw_count == 601
    v = ActivityVersion.objects.get(activity=act)
    assert v.number == 1 and v.reason == 'edit'
    assert v.snapshot['end'] == (T0 + timedelta(seconds=600)).isoformat()
    # The detail cache does not serve the old figures.
    assert _get(client_in, act)['distance_km'] == pytest.approx(1.5, rel=0.06)


@pytest.mark.django_db
def test_restore_puts_a_version_back_and_keeps_the_current_one(client_in, user, device):
    act = _ride(user, device)
    _post(client_in, act, {'end': _iso(300), 'title': 'Short'})
    v1 = ActivityVersion.objects.get(activity=act)
    r = client_in.post(f'/api/activities/{act.id}/versions/{v1.id}/restore/',
                       content_type='application/json')
    assert r.status_code == 200, r.content
    a = r.json()['activity']
    assert a['title'] == '' and a['elapsed_seconds'] == 600
    assert a['distance_km'] == pytest.approx(3.0, rel=0.05)
    vs = client_in.get(f'/api/activities/{act.id}/versions/').json()['versions']
    assert [v['number'] for v in vs] == [2, 1]
    assert vs[0]['reason'] == 'restore' and vs[0]['title'] == 'Short'


@pytest.mark.django_db
def test_expanding_past_the_recording_adopts_history(client_in, user, device):
    act = _ride(user, device)
    _history(device, -300, -5)
    r = _post(client_in, act, {'start': _iso(-300)})
    a = r.json()['activity']
    assert a['elapsed_seconds'] == 900
    assert a['distance_km'] == pytest.approx(4.5, rel=0.06)
    track = client_in.get(f'/api/activities/{act.id}/track/').json()
    assert track['start'][0] == pytest.approx(_lon_at(-300), abs=1e-4)


@pytest.mark.django_db
def test_the_mirror_of_a_recording_is_not_read_back_from_history(client_in, user, device):
    """History inside the recording (the mirrored copy) must not double the line."""
    act = _ride(user, device)
    _history(device, 0, 600)  # what _mirror_activity_to_history would have written
    _post(client_in, act, {'start': _iso(-60)})
    a = _get(client_in, act)
    assert a['distance_km'] == pytest.approx(3.0, rel=0.05)


@pytest.mark.django_db
def test_cutting_a_middle_section(client_in, user, device):
    act = _ride(user, device)
    r = _post(client_in, act, {'cuts': [{'start': _iso(200), 'end': _iso(230)}]})
    a = r.json()['activity']
    assert a['elapsed_seconds'] == 570
    # 30 s of jogging gone; the cut is not bridged with a straight line.
    assert a['distance_km'] == pytest.approx(2.85, rel=0.05)
    assert len(a['cuts']) == 1


@pytest.mark.django_db
def test_kept_pause_is_filled_from_history_and_a_dropped_one_is_not(client_in, user, device):
    t = T0.timestamp()
    kept = _ride(user, device, pauses=[(t + 200, t + 300, True)])
    _history(device, 205, 295)
    a = _get(client_in, kept)
    assert a['elapsed_seconds'] == 600
    assert a['distance_km'] == pytest.approx(3.0, rel=0.06)

    Activity.objects.filter(pk=kept.pk).update(pauses=[[t + 200, t + 300, False]], stats_computed_at=None)
    ActivityTrack.objects.filter(activity=kept).update(algo_version=0)
    a = _get(client_in, kept)
    assert a['elapsed_seconds'] == 500
    assert a['distance_km'] == pytest.approx(2.5, rel=0.06)


@pytest.mark.django_db
def test_mirror_copies_the_recording_only(user, device):
    from tracker import views
    t = T0.timestamp()
    act = _ride(user, device, pauses=[(t + 200, t + 300, True)])
    _history(device, 205, 295)
    sm = views._activity_recorded_smoothed(act)
    assert sm and not any(t + 200 < p[0] < t + 300 for p in sm)


@pytest.mark.django_db
def test_create_stores_pauses_and_the_recorded_span(client_in, user, device):
    body = {
        'client_id': 'c-1', 'device_id': 'phone', 'kind': 'walk',
        'start': _iso(0), 'end': _iso(600), 'has_track': True,
        'pauses': [{'start': _iso(100), 'end': _iso(160), 'keep': True},
                   {'start': 'junk', 'end': _iso(10)}],
    }
    r = client_in.post('/api/activities/', body, content_type='application/json')
    assert r.status_code == 201, r.content
    act = Activity.objects.get(client_id='c-1')
    assert act.recorded_start == T0 and act.recorded_end == T0 + timedelta(seconds=600)
    assert act.pauses == [[T0.timestamp() + 100, T0.timestamp() + 160, True]]


@pytest.mark.django_db
def test_edit_validation(client_in, user, device):
    act = _ride(user, device)
    assert _post(client_in, act, {'end': _iso(-10)}).status_code == 400
    assert _post(client_in, act, {'end': _iso(49 * 3600)}).status_code == 400
    assert _post(client_in, act, {'kind': 'teleport'}).status_code == 400
    assert not ActivityVersion.objects.filter(activity=act).exists()
    # No change, no version.
    r = _post(client_in, act, {'title': ''})
    assert r.json()['changed'] is False
    assert not ActivityVersion.objects.filter(activity=act).exists()


@pytest.mark.django_db
def test_rename_is_not_served_stale_from_the_detail_cache(client_in, user, device):
    act = _ride(user, device)
    _get(client_in, act)
    _post(client_in, act, {'title': 'Morning jog'})
    assert _get(client_in, act)['title'] == 'Morning jog'


@pytest.mark.django_db
def test_echoed_times_are_not_a_crop(client_in, user, device):
    """The web editor shows whole seconds; sending them back unchanged must
    not crop the sub-second part off and re-score the activity."""
    act = _ride(user, device)
    Activity.objects.filter(pk=act.pk).update(end_time=T0 + timedelta(seconds=600, milliseconds=400))
    r = _post(client_in, act, {'start': _iso(0), 'end': _iso(600), 'title': 'x'})
    assert r.status_code == 200
    act.refresh_from_db()
    assert act.end_time == T0 + timedelta(seconds=600, milliseconds=400)
    assert ActivityVersion.objects.get(activity=act).snapshot['end'] == act.end_time.isoformat()


@pytest.mark.django_db
def test_a_long_recording_can_still_be_renamed(client_in, user, device):
    act = _ride(user, device, seconds=60)
    long_end = T0 + timedelta(hours=50)
    Activity.objects.filter(pk=act.pk).update(end_time=long_end, recorded_end=long_end)
    assert _post(client_in, act, {'title': 'Ultra'}).status_code == 200
    # Moving the window is allowed up to the recorded span, not beyond.
    assert _post(client_in, act, {'end': (long_end - timedelta(hours=1)).isoformat()}).status_code == 200
    assert _post(client_in, act, {'end': (long_end + timedelta(hours=1)).isoformat()}).status_code == 400


@pytest.mark.django_db
def test_a_snapshot_cannot_replace_the_version_id(client_in, user, device):
    act = _ride(user, device)
    v = ActivityVersion.objects.create(activity=act, number=1, snapshot={'id': 999999, 'number': 7})
    got = client_in.get(f'/api/activities/{act.id}/versions/').json()['versions'][0]
    assert got['id'] == v.id and got['number'] == 1


@pytest.mark.django_db
def test_restore_renumbers_bad_version_numbers(client, user):
    import json as _json
    from django.core.files.uploadedfile import SimpleUploadedFile
    snap = {'title': 'old'}
    doc = {'meta': {'version': 28}, 'devices': [{'device_id': 'phone'}],
           'activities': [{'device_id': 'phone', 'client_id': 'c1', 'kind': 'run',
                           'start_time': T0.isoformat(), 'end_time': (T0 + timedelta(minutes=5)).isoformat(),
                           'revision': 'abc',
                           'versions': [{'number': 2, 'snapshot': snap, 'created_at': '2025-01-02T00:00:00+00:00'},
                                        {'number': 2, 'snapshot': snap},
                                        {'number': 0, 'snapshot': snap},
                                        {'number': 'x', 'snapshot': snap},
                                        {'number': 3, 'snapshot': 'not-a-dict'}]}]}
    client.force_login(user)
    r = client.post('/api/import/backup/', {'file': SimpleUploadedFile('b.json', _json.dumps(doc).encode())})
    assert r.status_code == 200 and r.json()['errors'] == 0, r.content
    act = Activity.objects.get(client_id='c1')
    assert act.revision == 0
    assert sorted(act.versions.values_list('number', flat=True)) == [1, 2, 3, 4]
    assert act.versions.get(number=3).created_at == datetime(2025, 1, 2, tzinfo=dt_timezone.utc)
