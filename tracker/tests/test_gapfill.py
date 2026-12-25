"""Auto-fill of missed fixes: only on snapped roads, inferred only, speed-ramped."""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache

from tracker import gapfill_tasks, roads
from tracker.models import Device, InferredLocation, Location, UserProfile

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr('tracker.stats_tasks.start_stats_compute', lambda user_id: None)
    cache.clear()
    yield
    cache.clear()


def row(i, secs, lng):
    return {'id': i, 'lat': 44.0, 'lng': lng, 'accuracy': 5, 'speed': 15.0,
            'transport_mode': 'vehicle', 'timestamp': T0 + timedelta(seconds=secs)}


def fake_snap(profile, pts):
    return {p['id']: (p['lng'], p['lat']) for p in pts}


def fake_route(profile, a, b, mode=''):
    return [a, b]


def ctx(rows):
    """Wrap a two-fix gap in 10 s fixes either side, so it has a cadence and the
    road gates are what decide."""
    a, b = rows
    before = row(90, -10, a['lng'] - 0.0005)
    before['timestamp'] = a['timestamp'] - timedelta(seconds=10)
    after = row(91, 0, b['lng'] + 0.0005)
    after['timestamp'] = b['timestamp'] + timedelta(seconds=10)
    return [before, a, b, after]


def test_road_gates_see_a_real_candidate():
    assert gapfill_tasks.find_candidates(ctx([row(1, 0, -69.0), row(2, 30, -68.996)])) == [(1, 2)]


@pytest.fixture
def road(monkeypatch):
    monkeypatch.setattr(roads, 'snap_points', fake_snap)
    monkeypatch.setattr(roads, 'route_between', fake_route)


def test_one_missed_fix_gets_one_point_at_mid_time(road):
    rows = [row(1, 0, -69.000), row(2, 10, -68.999), row(3, 30, -68.997), row(4, 40, -68.996)]
    out = gapfill_tasks.fill_window(None, rows, [])
    assert len(out) == 1
    lng, lat, when, speed = out[0]
    assert when == T0 + timedelta(seconds=20)
    assert -68.999 < lng < -68.997
    assert speed == 15.0


def test_speed_ramps_between_the_real_fixes(road):
    """30 s gap at a 10 s cadence, 40 mph down to 10 mph: two points, 30 and 20 mph,
    and the slowing car covers less road in the second stretch than the first."""
    mph = 0.44704
    rows = [row(1, 0, -69.000), row(2, 10, -68.9955), row(3, 40, -68.990), row(4, 50, -68.9895)]
    rows[1]['speed'], rows[2]['speed'] = 40 * mph, 10 * mph
    out = gapfill_tasks.fill_window(None, rows, [])
    assert [round(p[3] / mph) for p in out] == [30, 20]
    assert [p[2] for p in out] == [T0 + timedelta(seconds=20), T0 + timedelta(seconds=30)]
    x = [-68.9955, out[0][0], out[1][0], -68.990]
    steps = [x[k + 1] - x[k] for k in range(3)]
    assert steps[0] > steps[1] > steps[2] > 0


def test_missing_speed_spreads_points_evenly(road):
    # No speed and no fix before it to read one from.
    rows = [row(2, 10, -68.999), row(3, 40, -68.995), row(4, 50, -68.994)]
    rows[0]['speed'] = None
    out = gapfill_tasks.fill_window(None, rows, [])
    assert len(out) == 2
    assert out[0][0] - (-68.999) == pytest.approx(out[1][0] - out[0][0])


@pytest.mark.parametrize('bad', [None, 0.0])
def test_speedless_fix_beside_a_gap_ramps_from_the_tracks_own_speed(road, bad):
    """A fix with no speed (or 0 at driving pace) before a gap: the ramp starts
    from distance over time to the fix before it, not from 0."""
    rows = [row(1, 0, -69.000), row(2, 10, -68.999), row(3, 30, -68.997), row(4, 40, -68.996)]
    rows[1]['speed'] = bad
    derived = roads._haversine_m(-69.000, 44.0, -68.999, 44.0) / 10
    assert gapfill_tasks.anchor_speed(rows, 1, 0) == pytest.approx(derived)
    (_lng, _lat, _when, speed), = gapfill_tasks.fill_window(None, rows, [])
    assert speed == pytest.approx((derived + 15.0) / 2, abs=0.01)


def test_a_real_stop_keeps_its_zero(road):
    # Stopped at a light: the fix before is a metre away, so 0 is believed.
    rows = [row(1, 0, -69.00001), row(2, 10, -69.000), row(3, 30, -68.999)]
    rows[1]['speed'] = 0.0
    assert gapfill_tasks.anchor_speed(rows, 1, 0) == 0.0


def test_steady_slow_recording_gets_nothing(road):
    # Adaptive interval drives at one fix a minute: that is the rhythm, not a miss.
    rows = [row(i, i * 60, -69.0 + i * 0.01) for i in range(6)]
    rows.append(row(9, 5 * 60 + 90, -69.0 + 5 * 0.01 + 0.015))
    assert gapfill_tasks.fill_window(None, rows, []) == []


def test_lone_gap_with_no_cadence_is_left_alone(road):
    assert gapfill_tasks.fill_window(None, [row(1, 0, -69.0), row(2, 30, -68.996)], []) == []


def test_count_follows_the_phones_cadence(road):
    # 5 s cadence: a 20 s gap is three missed fixes.
    rows = [row(1, 0, -69.000), row(2, 5, -68.9995), row(3, 10, -68.999),
            row(4, 30, -68.997), row(5, 35, -68.9965)]
    assert len(gapfill_tasks.fill_window(None, rows, [])) == 3


@pytest.mark.parametrize('gap', [14, 91])
def test_gap_outside_bounds_is_left_alone(road, gap):
    rows = ctx([row(1, 0, -69.000), row(2, gap, -68.996)])
    assert gapfill_tasks.fill_window(None, rows, []) == []


def test_unsnapped_neighbour_does_nothing(monkeypatch):
    # Everything on the road but the fix after the gap.
    monkeypatch.setattr(roads, 'snap_points',
                        lambda p, pts: {q['id']: (q['lng'], q['lat']) for q in pts if q['id'] != 2})
    monkeypatch.setattr(roads, 'route_between', fake_route)
    rows = ctx([row(1, 0, -69.000), row(2, 30, -68.996)])
    assert gapfill_tasks.fill_window(None, rows, []) == []


def test_no_route_does_nothing(monkeypatch):
    monkeypatch.setattr(roads, 'snap_points', fake_snap)
    monkeypatch.setattr(roads, 'route_between', lambda *a, **k: None)
    assert gapfill_tasks.fill_window(None, ctx([row(1, 0, -69.0), row(2, 30, -68.996)]), []) == []


def test_detour_route_does_nothing(monkeypatch):
    monkeypatch.setattr(roads, 'snap_points', fake_snap)
    monkeypatch.setattr(roads, 'route_between',
                        lambda p, a, b, m='': [a, (a[0], a[1] + 0.01), b])
    assert gapfill_tasks.fill_window(None, ctx([row(1, 0, -69.0), row(2, 30, -68.996)]), []) == []


def test_already_filled_gap_is_skipped(road):
    rows = ctx([row(1, 0, -69.000), row(2, 30, -68.996)])
    assert gapfill_tasks.fill_window(None, rows, [T0 + timedelta(seconds=15)]) == []


def test_scan_user_creates_inferred_batch_once(road, monkeypatch):
    monkeypatch.setattr(UserProfile, 'road_provider_resolved', property(lambda s: 'local'))
    user = User.objects.create_user('gf', password='pw-gapfill-1')
    UserProfile.objects.create(user=user, fill_missed_fixes=True)
    dev = Device.objects.create(user=user, device_id='gf1', name='Phone')
    now = datetime.now(dt_timezone.utc) - timedelta(hours=1)
    for secs, lng in [(0, -69.0), (10, -68.999), (40, -68.995), (50, -68.994)]:
        Location.objects.create(device=dev, latitude=44.0, longitude=lng, accuracy=5,
                                speed=15.0, transport_mode='vehicle',
                                timestamp=now + timedelta(seconds=secs))
    assert gapfill_tasks.scan_user(user.id) == 2
    pts = InferredLocation.objects.filter(device=dev, batch__kind='auto')
    assert pts.count() == 2
    assert all(p.speed == 15.0 for p in pts)
    assert gapfill_tasks.scan_user(user.id) == 0
    assert Location.objects.count() == 4


def test_scan_user_without_snapping_does_nothing(road, monkeypatch):
    monkeypatch.setattr(UserProfile, 'road_provider_resolved', property(lambda s: ''))
    user = User.objects.create_user('gf2', password='pw-gapfill-1')
    UserProfile.objects.create(user=user, fill_missed_fixes=True)
    dev = Device.objects.create(user=user, device_id='gf2', name='Phone')
    now = datetime.now(dt_timezone.utc) - timedelta(hours=1)
    for secs, lng in [(0, -69.0), (30, -68.996)]:
        Location.objects.create(device=dev, latitude=44.0, longitude=lng,
                                timestamp=now + timedelta(seconds=secs))
    assert gapfill_tasks.scan_user(user.id) == 0


def test_filled_rows_never_share_an_id_with_a_location(road, monkeypatch):
    from tracker import editor_tasks
    user = User.objects.create_user('gf3', password='pw-gapfill-1')
    UserProfile.objects.create(user=user, fill_missed_fixes=True)
    dev = Device.objects.create(user=user, device_id='gf3', name='Phone')
    loc = Location.objects.create(device=dev, latitude=44.0, longitude=-69.0, timestamp=T0)
    editor_tasks.create_batch(user, dev, 'auto', [(-69.0, 44.0, T0 + timedelta(seconds=5), 12.0)])
    editor_tasks.create_batch(user, dev, 'route', [(-69.0, 44.0, T0 + timedelta(seconds=6))])
    rows = gapfill_tasks.filled_rows([dev.id])
    assert len(rows) == 1                      # the editor's own point is not merged
    assert rows[0]['id'] < 0 and rows[0]['id'] != loc.id
    assert rows[0]['filled'] and rows[0]['speed'] == 12.0


def test_reasons_name_the_gate_that_turned_a_gap_down(monkeypatch):
    monkeypatch.setattr(roads, 'snap_points', fake_snap)
    monkeypatch.setattr(roads, 'route_between', lambda *a, **k: None)
    reasons = gapfill_tasks.Reasons()
    gapfill_tasks.fill_window(None, ctx([row(1, 0, -69.0), row(2, 30, -68.996)]), [], reasons)
    assert reasons.counts == {'no route': 1}
    assert reasons.samples['no route'] == [(T0, T0 + timedelta(seconds=30))]


def test_reasons_tell_a_non_drive_from_an_off_road_fix(monkeypatch):
    monkeypatch.setattr(roads, 'snap_points', lambda p, pts: {})
    monkeypatch.setattr(roads, 'route_between', fake_route)
    rows = ctx([row(1, 0, -69.0), row(2, 30, -68.996)])
    reasons = gapfill_tasks.Reasons()
    gapfill_tasks.fill_window(None, rows, [], reasons)
    assert reasons.counts == {'no road near a neighbour': 1}
    for r in rows:
        r['transport_mode'] = 'walk'
    reasons = gapfill_tasks.Reasons()
    gapfill_tasks.fill_window(None, rows, [], reasons)
    assert reasons.counts == {'not read as a drive': 1}


def test_reasons_count_fills_and_cadence_misses(road):
    reasons = gapfill_tasks.Reasons()
    rows = [row(1, 0, -69.000), row(2, 10, -68.999), row(3, 30, -68.997), row(4, 40, -68.996)]
    assert len(gapfill_tasks.fill_window(None, rows, [], reasons)) == 1
    assert reasons.counts == {'filled': 1}
    reasons = gapfill_tasks.Reasons()
    gapfill_tasks.fill_window(None, [row(1, 0, -69.0), row(2, 30, -68.996)], [], reasons)
    assert reasons.counts == {'no cadence around it': 1}


def _drive(user, name):
    dev = Device.objects.create(user=user, device_id=name, name='Phone')
    now = datetime.now(dt_timezone.utc) - timedelta(hours=1)
    for secs, lng in [(0, -69.0), (10, -68.999), (40, -68.995), (50, -68.994)]:
        Location.objects.create(device=dev, latitude=44.0, longitude=lng, accuracy=5,
                                speed=15.0, transport_mode='vehicle',
                                timestamp=now + timedelta(seconds=secs))
    return dev


def test_scan_user_does_nothing_until_turned_on(road, monkeypatch):
    monkeypatch.setattr(UserProfile, 'road_provider_resolved', property(lambda s: 'local'))
    user = User.objects.create_user('gf4', password='pw-gapfill-1')
    UserProfile.objects.create(user=user)
    _drive(user, 'gf4')
    assert gapfill_tasks.scan_user(user.id) == 0
    assert UserProfile.objects.get(user=user).gapfill_scan_last_id is None
    UserProfile.objects.filter(user=user).update(fill_missed_fixes=True)
    assert gapfill_tasks.scan_user(user.id) == 2


def test_turning_it_off_hides_the_fills(road, monkeypatch):
    from tracker import editor_tasks
    user = User.objects.create_user('gf5', password='pw-gapfill-1')
    UserProfile.objects.create(user=user)
    dev = Device.objects.create(user=user, device_id='gf5', name='Phone')
    editor_tasks.create_batch(user, dev, 'auto', [(-69.0, 44.0, T0, 12.0)])
    assert gapfill_tasks.filled_rows([dev.id]) == []
    UserProfile.objects.filter(user=user).update(fill_missed_fixes=True)
    assert len(gapfill_tasks.filled_rows([dev.id])) == 1


def test_turning_it_on_rescans_recent_history(client):
    user = User.objects.create_user('gf6', password='pw-gapfill-1')
    UserProfile.objects.create(user=user, gapfill_scan_last_id=12345)
    client.force_login(user)
    r = client.post('/api/profile/roads-config/', {'snap_to_roads': True, 'fill_missed_fixes': True},
                    content_type='application/json')
    assert r.json()['fill_missed_fixes'] is True
    profile = UserProfile.objects.get(user=user)
    assert profile.fill_missed_fixes and profile.gapfill_scan_last_id is None
    # A save that leaves it out (an older page) does not turn it off.
    client.post('/api/profile/roads-config/', {'snap_to_roads': True},
                content_type='application/json')
    assert UserProfile.objects.get(user=user).fill_missed_fixes
