"""Battery use per app version: only like for like, and only with enough data."""
from datetime import datetime, timedelta, timezone

import pytest
from django.contrib.auth.models import User
from django.utils import timezone as djtz

from tracker import battery_analysis as ba
from tracker.models import BatterySample

T0 = datetime(2026, 12, 19, tzinfo=timezone.utc)
MINE = {'interval_s': 10, 'max_accuracy_m': 50, 'priority': 'high', 'tracking_active': True,
        'tracking_paused': False, 'boost': False, 'recording': ''}


def stretch(version, start_h, hours, mah_per_h, *, settings=MINE, saved_per_h=360, gps_min=60, cpu_s=60,
            level=90.0, cc=4000.0, off=1.0, step_min=30, charge=True, start=T0):
    """One unplugged stretch on one version, a sample every half hour, with
    Android's counters running from zero (it resets them on unplugging)."""
    out = []
    for i in range(int(hours * 60 / step_min) + 1):
        h = i * step_min / 60.0
        ms = h * 3_600_000
        out.append({
            'timestamp': start + timedelta(hours=start_h + h), 'app_version': version,
            'level': level - h * mah_per_h / 50.0, 'status': 'discharging', 'plugged': '',
            'charge_counter_uah': int((cc - h * mah_per_h) * 1000) if charge else None,
            'screen_on': False, 'settings': settings,
            'app': {'capture': {'saved': int(h * saved_per_h)}, 'capture_since_ms': 1, 'health': {
                'm': {'MEASUREMENT_REALTIME_BATTERY_MS': ms, 'MEASUREMENT_REALTIME_SCREEN_OFF_BATTERY_MS': ms * off,
                      'MEASUREMENT_USER_CPU_TIME_MS': h * cpu_s * 1000},
                't': {'TIMER_GPS_SENSOR': [1, h * gps_min * 60000]}}},
        })
    return out


def compare(*stretches, reference=MINE):
    return ba.compare_versions([s for st in stretches for s in st], reference)


def test_the_new_version_against_the_one_before():
    d = compare(stretch('1.54.0', 0, 10, 50), stretch('1.56.0', 12, 10, 40, cpu_s=30))
    new, old = d['versions']
    assert (new['version'], old['version'], d['baseline']) == ('1.56.0', '1.54.0', '1.54.0')
    assert (old['screen_off_mah_per_h'], new['screen_off_mah_per_h']) == (50.0, 40.0)
    assert d['change']['drain'] == -0.2 and d['change']['cpu_s_per_h'] == -0.5
    assert d['change']['points_per_h'] == 0 and new['points_per_h'] == 360


def test_a_calmer_phone_does_not_make_roamly_look_worse():
    # Same work by Roamly, less drain overall: its share rises, its use does not.
    d = compare(stretch('1.54.0', 0, 10, 50), stretch('1.56.0', 12, 10, 40))
    new, old = d['versions']
    assert new['roamly_share'] > old['roamly_share']
    assert new['roamly_mah_per_h'] == old['roamly_mah_per_h'] and d['change']['roamly_mah_per_h'] == 0


def test_a_test_build_is_compared_with_the_last_finished_release():
    a, b = stretch('1.55.1', 0, 10, 50), stretch('1.56.0-rc1', 12, 10, 40)
    assert compare(a, b, stretch('1.56.0-rc2', 24, 10, 40))['baseline'] == '1.55.1'
    assert compare(b, stretch('1.56.0-rc2', 24, 10, 40))['baseline'] == '1.56.0-rc1'   # nothing finished to use
    assert compare(a, b, stretch('1.56.0', 24, 10, 40))['baseline'] == '1.56.0-rc1'


def test_the_half_hour_of_the_update_itself_belongs_to_neither():
    d = compare(stretch('1.54.0', 0, 10, 50), stretch('1.56.0', 10.5, 10, 40))
    assert [v['hours'] for v in d['versions']] == [10.0, 10.0]


def test_too_little_data_says_so_instead_of_comparing():
    d = compare(stretch('1.54.0', 0, 10, 50), stretch('1.56.0', 12, 3, 40))
    assert d['change'] is None and d['baseline'] == '1.54.0'
    assert [v['enough'] for v in d['versions']] == [False, True]


def test_the_baseline_skips_a_version_that_was_barely_used():
    d = compare(stretch('1.54.0', 0, 10, 50), stretch('1.55.1', 12, 1, 90), stretch('1.56.0', 14, 10, 40))
    assert d['baseline'] == '1.54.0' and d['change']['drain'] == -0.2


@pytest.mark.parametrize('other', [
    {'interval_s': 60}, {'boost': True}, {'recording': 'run'}, {'tracking_paused': True}, {'cell_logging': True},
])
def test_time_at_another_setup_is_left_out(other):
    ref = {**MINE, 'cell_logging': False}
    d = compare(stretch('1.54.0', 0, 10, 50, settings=ref),
                stretch('1.54.0', 12, 5, 5, settings={**ref, **other}), reference=ref)
    v = d['versions'][0]
    assert (v['hours'], v['other_hours'], v['screen_off_mah_per_h']) == (10.0, 5.0, 50.0)


def test_a_setting_only_the_new_version_sends_does_not_split_them():
    d = compare(stretch('1.54.0', 0, 10, 50), stretch('1.56.0', 12, 10, 40, settings={**MINE, 'simple_mode': False}),
                reference={**MINE, 'simple_mode': False, 'brand_new': 1})
    assert d['change']['drain'] == -0.2


def test_a_phone_without_a_charge_counter_compares_by_percent():
    d = compare(stretch('1.54.0', 0, 10, 50, charge=False), stretch('1.56.0', 12, 10, 25, charge=False))
    assert d['change']['drain'] == -0.5 and d['versions'][0]['screen_off_mah_per_h'] is None


def test_screen_on_time_does_not_count_toward_enough():
    assert compare(stretch('1.56.0', 0, 10, 50, off=0.0))['versions'][0]['enough'] is False


def test_nothing_recorded():
    d = compare([])
    assert d['versions'] == [] and d['change'] is None
    assert compare(stretch('', 0, 10, 50))['versions'] == []


@pytest.fixture
def user(client):
    u = User.objects.create_user('battversions', password='pw-batt-1')
    client.force_login(u)
    return u


def store(user, device, samples):
    BatterySample.objects.bulk_create([
        BatterySample(user=user, device_id=device, client_id=f'{device}-{s["app_version"]}-{i}', **s)
        for i, s in enumerate(samples)])


@pytest.mark.django_db
def test_the_endpoint_compares_one_phone_at_its_current_settings(client, user):
    start = djtz.now() - timedelta(hours=30)
    store(user, 'old-phone', stretch('1.40.0', 0, 5, 90, start=start))
    store(user, 'pixel', stretch('1.54.0', 0, 10, 50, start=start) + stretch('1.56.0', 12, 10, 40, start=start)
          + stretch('1.56.0-x', 23, 1, 70, start=start, settings={**MINE, 'interval_s': 60, 'recording': 'run'}))
    stranger = User.objects.create_user('stranger', password='pw-batt-2')
    store(stranger, 'pixel', stretch('9.9.9', 0, 28, 10, start=start))

    d = client.get('/api/battery/versions/').json()
    assert d['device_id'] == 'pixel' and d['settings']['interval_s'] == 10   # not the activity's 60 s
    assert [v['version'] for v in d['versions']] == ['1.56.0-x', '1.56.0', '1.54.0']
    d = client.get('/api/battery/versions/?device_id=old-phone').json()
    assert [v['version'] for v in d['versions']] == ['1.40.0']


@pytest.mark.django_db
def test_the_endpoint_needs_a_login_and_handles_no_data(client, user):
    assert client.get('/api/battery/versions/').json()['versions'] == []
    client.logout()
    assert client.get('/api/battery/versions/').status_code in (302, 401)
