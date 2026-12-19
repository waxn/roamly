"""Battery logging endpoints: push, the Diagnostics tab's feed and export."""
import json
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from tracker.models import BatterySample

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(client):
    u = User.objects.create_user('battuser', password='pw-batt-1')
    client.force_login(u)
    return u


def _row(i, level, cc_mah, minutes, **kw):
    ts = timezone.now() - timedelta(minutes=minutes)
    row = {
        'client_id': f'c{i}', 'device_id': 'pixel', 'timestamp': ts.isoformat(),
        'battery': {'level': level, 'status': 'discharging', 'plugged': '',
                    'charge_counter_uah': cc_mah * 1000, 'current_now': -300000,
                    'temperature_c': 31.5, 'voltage_mv': 3900},
        'device': {'screen_on': False, 'power_save': False, 'device_idle': True, 'model': 'Pixel'},
        'app': {'process_cpu_ms': 1000 + i, 'process_start_ms': 5, 'elapsed_ms': 10**8 + i * 1000,
                'health': {'m': {'MEASUREMENT_REALTIME_BATTERY_MS': 10**7 + (120 - minutes) * 60000}}},
        'settings': {'interval_s': 30, 'priority': 'auto'},
    }
    row.update(kw)
    return row


def _push(client, rows, **headers):
    return client.post('/api/battery/push/', json.dumps({'samples': rows}),
                       content_type='application/json', **headers)


def test_push_stores_and_ignores_resends(client, user):
    rows = [_row(1, 80, 3000, 60), _row(2, 79, 2950, 30)]
    r = _push(client, rows, HTTP_X_ROAMLY_VERSION='1.60.0')
    assert r.status_code == 200 and r.json()['accepted'] == 2
    s = BatterySample.objects.get(client_id='c1')
    assert (s.level, s.charge_counter_uah, s.screen_on, s.app_version) == (80, 3000000, False, '1.60.0')
    assert s.settings == {'interval_s': 30, 'priority': 'auto'}
    r = _push(client, rows)
    assert r.status_code == 200 and r.json()['accepted'] == 0
    assert BatterySample.objects.count() == 2


def test_push_skips_bad_rows_and_clamps_values(client, user):
    bad_ts = _row(3, 50, 1000, 10, timestamp='yesterday-ish')
    weird = _row(4, 150, 1000, 5)
    weird['battery']['status'] = 'exploding'
    r = _push(client, [bad_ts, weird, 'nope', {'timestamp': timezone.now().isoformat()}])
    assert r.json() == {'status': 'ok', 'submitted': 4, 'accepted': 1, 'skipped': 3}
    s = BatterySample.objects.get()
    assert s.level is None and s.status == 'unknown'


def test_push_needs_json_and_a_login(client):
    assert _push(client, []).status_code in (302, 401, 403)
    User.objects.create_user('x', password='pw-x-12345')
    client.login(username='x', password='pw-x-12345')
    r = client.post('/api/battery/push/', 'samples=1', content_type='application/x-www-form-urlencoded')
    assert r.status_code in (403, 415)


def test_feed_reads_only_your_own_samples(client, user):
    _push(client, [_row(1, 80, 3000, 61), _row(2, 79, 2950, 31), _row(3, 78, 2900, 1)])
    other = User.objects.create_user('other', password='pw-other-1')
    BatterySample.objects.create(user=other, device_id='pixel', client_id='o1',
                                 timestamp=timezone.now(), level=5)
    d = client.get('/api/battery/?hours=24').json()
    assert d['samples'] == 3 and d['intervals'] == 2
    assert d['overall']['mah_per_h'] == 100.0
    assert d['latest']['client_id'] == 'c3'
    assert d['devices'] == [{'device_id': 'pixel', 'name': 'pixel'}]
    assert client.get('/api/battery/?device_id=nothere').json()['samples'] == 0


def test_export_csv_and_json(client, user):
    _push(client, [_row(1, 80, 3000, 60), _row(2, 79, 2950, 30)])
    r = client.get('/api/battery/export/?all=1')
    assert r['Content-Type'].startswith('text/csv')
    head, *lines = r.content.decode().strip().splitlines()
    assert 'settings.interval_s' in head and 'health.MEASUREMENT_REALTIME_BATTERY_MS' in head
    assert len(lines) == 2
    data = json.loads(client.get('/api/battery/export/?all=1&format=json').content)
    assert [d['client_id'] for d in data] == ['c1', 'c2']
    assert data[0]['app']['process_start_ms'] == 5
