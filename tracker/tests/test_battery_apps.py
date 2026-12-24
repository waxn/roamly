"""Other apps on the Battery page: what the phone sends, and what it adds up to."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from django.contrib.auth.models import User
from django.utils import timezone as djtz

from tracker import battery_analysis as ba
from tracker.models import BatterySample

T0 = datetime(2026, 12, 24, tzinfo=timezone.utc)
MIN = 60000


def ms(minute):
    return int((T0 + timedelta(minutes=minute)).timestamp() * 1000)


def sample(minute, mah, *, screen_on=False, apps=None, device='pixel', **kw):
    s = {'timestamp': T0 + timedelta(minutes=minute), 'device_id': device, 'level': 80.0,
         'status': 'discharging', 'plugged': '', 'charge_counter_uah': int(mah * 1000),
         'screen_on': screen_on, 'settings': {}, 'app': {}, 'apps': apps or {}}
    s.update(kw)
    return s


def use(since, until, by, **kw):
    return {'access': True, 'since': ms(since), 'until': ms(until), 'use': by, **kw}


def by_name(d):
    return {a['name']: a for a in d['apps']}


def test_use_adds_up_across_samples():
    d = ba.app_usage([
        sample(0, 4000, apps=use(-5, 0, {'com.maps': [2 * MIN, 5 * MIN]}, names={'com.maps': 'Maps'})),
        sample(5, 3990, apps=use(0, 5, {'com.maps': [3 * MIN, 5 * MIN], 'com.x': [MIN, 0]})),
    ])
    apps = by_name(d)
    assert (apps['Maps']['screen_ms'], apps['Maps']['service_ms']) == (5 * MIN, 10 * MIN)
    assert apps['com.x']['screen_ms'] == MIN          # no label: the package name
    assert [a['name'] for a in d['apps']] == ['Maps', 'com.x']
    assert (d['seen'], d['access'], d['hours'], d['gap_hours']) == (True, True, 0.2, 0.0)


def test_drain_above_the_screen_off_level_is_split_by_screen_time():
    rows = [sample(0, 4000), sample(60, 3950), sample(120, 3900)]      # screen off: 50 mAh/h
    rows.append(sample(120.01, 3900, screen_on=True))
    # 30 minutes with the screen on, 325 mAh, of which 25 is the screen-off level.
    rows.append(sample(150, 3575, screen_on=True,
                       apps=use(120.01, 150, {'com.video': [20 * MIN, 0], 'com.chat': [10 * MIN, 0]})))
    apps = by_name(ba.app_usage(rows))
    assert apps['com.video']['drain'] == pytest.approx(200, abs=1)
    assert apps['com.chat']['drain'] == pytest.approx(100, abs=1)
    assert apps['com.video']['drain_per_h'] == pytest.approx(600, abs=2)


def test_no_drain_without_a_screen_off_level_or_a_matching_interval():
    on = [sample(0, 4000, screen_on=True),
          sample(30, 3700, screen_on=True, apps=use(0, 30, {'com.video': [30 * MIN, 0]}))]
    assert by_name(ba.app_usage(on))['com.video']['drain'] is None      # nothing to compare with
    off = [sample(-90, 4100), sample(-30, 4050)]
    late = [sample(0, 4000, screen_on=True),
            sample(30, 3700, screen_on=True, apps=use(-200, 30, {'com.video': [30 * MIN, 0]}))]
    assert by_name(ba.app_usage(off + late))['com.video']['drain'] is None    # window is longer than the interval
    charging = [sample(0, 4000, screen_on=True, plugged='usb', status='charging'),
                sample(30, 3700, screen_on=True, apps=use(0, 30, {'com.video': [30 * MIN, 0]}))]
    d = ba.app_usage(off + charging)
    assert by_name(d)['com.video']['drain'] is None and by_name(d)['com.video']['screen_ms'] == 30 * MIN


def test_a_short_look_gets_no_drain_figure():
    rows = [sample(0, 4000), sample(90, 3925), sample(90.01, 3925, screen_on=True),
            sample(95, 3900, screen_on=True, apps=use(90.01, 95, {'com.x': [5 * MIN, 0]}))]
    assert by_name(ba.app_usage(rows))['com.x']['drain'] is None


def test_gaps_and_lost_access_are_reported():
    d = ba.app_usage([
        sample(0, 4000, apps=use(-60, 0, {'com.x': [MIN, 0]})),
        sample(180, 3900, apps=use(120, 180, {'com.x': [MIN, 0]})),
        sample(185, 3900, apps={'access': False}),
    ])
    assert (d['hours'], d['gap_hours'], d['seen'], d['access']) == (2.0, 2.0, True, False)


def test_two_phones_do_not_make_a_gap():
    d = ba.app_usage([
        sample(0, 4000, apps=use(-60, 0, {'com.x': [MIN, 0]})),
        sample(300, 3000, device='old', apps=use(240, 300, {'com.x': [MIN, 0]})),
    ])
    assert d['gap_hours'] == 0 and by_name(d)['com.x']['screen_ms'] == 2 * MIN


def test_data_is_counted_over_its_own_hours():
    d = ba.app_usage([sample(0, 4000, apps=use(-5, 0, {}, net={
        'since': ms(-240), 'until': ms(-120), 'by': {'com.x': [900, 100]}}))])
    assert by_name(d)['com.x']['bytes'] == 1000 and d['net_hours'] == 2.0


def test_roamly_itself_is_not_an_other_app():
    d = ba.app_usage([sample(0, 4000), sample(5, 3990, apps=use(0, 5, {'com.roamly': [MIN, 5 * MIN], 'com.x': [MIN, 0]}))])
    assert list(by_name(d)) == ['com.x']


def test_nothing_recorded():
    d = ba.app_usage([sample(0, 4000), sample(5, 3990)])
    assert d['seen'] is False and d['apps'] == []


# ── endpoints ────────────────────────────────────────────────────────────────

@pytest.fixture
def user(client, db):
    u = User.objects.create_user('appsuser', password='pw-apps-1')
    client.force_login(u)
    return u


def push(client, apps, cid='a1'):
    row = {'client_id': cid, 'device_id': 'pixel', 'timestamp': djtz.now().isoformat(),
           'battery': {'level': 80, 'status': 'discharging'}, 'apps': apps}
    return client.post('/api/battery/push/', json.dumps({'samples': [row]}), content_type='application/json')


def test_push_page_and_export(client, user):
    apps = use(0, 5, {'com.maps': [2 * MIN, 0]}, names={'com.maps': 'Maps'})
    assert push(client, apps).json()['accepted'] == 1
    assert BatterySample.objects.get().apps == apps
    d = client.get('/api/battery/?hours=24').json()['apps']
    assert d['access'] and d['apps'][0]['name'] == 'Maps'
    csv = client.get('/api/battery/export/?format=csv&hours=24').content.decode()
    assert 'apps' in csv.splitlines()[0].split(',') and 'com.maps' in csv


def test_push_keeps_only_what_it_expects(client, user):
    push(client, {'access': True, 'since': ms(0), 'until': ms(5), 'note': 'hello', 'use': {
        'ok': [1, 2], 'text': ['a', 2], 'short': [1], 'negative': [-1, 5], 'zero': [0, 0], 'nan': None},
        'names': {'ok': 'n' * 500, 'gone': 'Not used'}, 'net': {'since': 5, 'until': 1, 'by': {'x': [1, 1]}}})
    apps = BatterySample.objects.get().apps
    assert set(apps) == {'access', 'since', 'until', 'use', 'names'}
    assert apps['use'] == {'ok': [1, 2]} and apps['names'] == {'ok': 'n' * 60}


def test_push_keeps_the_most_used_when_there_are_too_many(client, user):
    push(client, use(0, 5, {f'app{i}': [i, 0] for i in range(1, 400)}))
    kept = BatterySample.objects.get().apps['use']
    assert len(kept) == 150 and 'app399' in kept and 'app1' not in kept


@pytest.mark.parametrize('apps', [None, 'x', [], {'access': 'yes'}, {'use': {'a': [1, 1]}}])
def test_a_bad_apps_block_never_costs_the_battery_sample(client, user, apps):
    assert push(client, apps).json()['accepted'] == 1
    s = BatterySample.objects.get()
    assert s.level == 80 and s.apps == {}
