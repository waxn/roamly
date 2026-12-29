"""battery_analysis: drain intervals, resets, charging and grouping by settings."""
from datetime import datetime, timedelta, timezone

import pytest

from tracker import battery_analysis as ba

T0 = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
SLOW = {'interval_s': 30, 'priority': 'auto', 'cell_logging': False}
FAST = {'interval_s': 5, 'priority': 'high', 'cell_logging': False}


def sample(minutes, level, cc_mah, *, settings=SLOW, status='discharging', plugged='',
           screen_on=False, on_batt_ms=None, screen_off_ms=None, cpu_ms=0, gps_ms=0,
           radio_ms=0, wl_ms=0, power_mams=0, proc_start=1000, proc_cpu=0, elapsed=None,
           tx=0, rx=0, saved=0, device='phone'):
    ms = minutes * 60000
    return {
        'device_id': device, 'timestamp': T0 + timedelta(minutes=minutes),
        'level': level, 'status': status, 'plugged': plugged,
        'charge_counter_uah': cc_mah * 1000 if cc_mah is not None else None,
        'current_now': -250000, 'current_avg': None, 'screen_on': screen_on,
        'temperature_c': 30.0, 'settings': settings,
        'app': {
            'process_start_ms': proc_start, 'process_cpu_ms': proc_cpu,
            'elapsed_ms': elapsed if elapsed is not None else 10**8 + ms,
            'uid_tx_bytes': tx, 'uid_rx_bytes': rx,
            'capture': {'saved': saved},
            'health': {
                'm': {
                    'MEASUREMENT_REALTIME_BATTERY_MS': on_batt_ms if on_batt_ms is not None else 10**7 + ms,
                    'MEASUREMENT_REALTIME_SCREEN_OFF_BATTERY_MS': screen_off_ms if screen_off_ms is not None else 10**7 + ms,
                    'MEASUREMENT_USER_CPU_TIME_MS': cpu_ms,
                    'MEASUREMENT_SYSTEM_CPU_TIME_MS': 0,
                    'MEASUREMENT_CPU_POWER_MAMS': power_mams,
                },
                't': {'TIMER_GPS_SENSOR': [1, gps_ms], 'TIMER_MOBILE_RADIO_ACTIVE': [1, radio_ms * 1000]},
                'tm': {'TIMERS_WAKELOCKS_PARTIAL': [3, wl_ms, 2]},
            },
        },
    }


def test_radio_timer_is_microseconds():
    # The phone sends the radio timer in µs: 60,000,000 is one minute, not 16 hours.
    a = sample(0, 80, 3000)
    b = sample(60, 78, 2900, radio_ms=60000)
    assert b['app']['health']['t']['TIMER_MOBILE_RADIO_ACTIVE'][1] == 60_000_000
    assert ba.analyse([a, b])['overall']['app_radio_min_per_h'] == 1.0


def test_timer_longer_than_the_interval_is_unknown():
    # 2 h of GPS in a 1 h interval is a bad reading, and the estimate cannot use it.
    a = sample(0, 80, 3000)
    b = sample(60, 78, 2900, gps_ms=2 * 3_600_000)
    iv, _ = ba.build_interval(a, b)
    assert iv['gps_ms'] is None and iv['model_mah'] is None


def test_one_hour_screen_off_at_one_setting():
    a = sample(0, 80, 3000)
    b = sample(60, 78, 2900, cpu_ms=36000, gps_ms=6 * 60000, radio_ms=60000, wl_ms=12 * 60000,
               power_mams=3_600_000 * 4, tx=512 * 1024, rx=512 * 1024, saved=120)
    r = ba.analyse([b, a])   # order does not matter
    o = r['overall']
    assert r['intervals'] == 1
    assert o['pct_per_h'] == 2.0
    assert o['mah_per_h'] == 100.0
    assert o['screen_off_share'] == 1.0 and o['screen_off_pct_per_h'] == 2.0
    assert o['app_cpu_s_per_h'] == 36.0
    assert o['app_gps_min_per_h'] == 6.0
    assert o['app_radio_min_per_h'] == 1.0
    assert o['app_wakelock_min_per_h'] == 12.0
    assert o['app_kb_per_h'] == 1024.0
    assert o['app_mah_per_h'] == 4.0
    assert o['app_share'] == 0.04
    assert o['capture_per_h']['saved'] == 120.0
    assert o['capture_per_h']['upload_runs'] == 0.0   # never sent: the app leaves zeros out
    assert len(r['groups']) == 1 and r['groups'][0]['settings'] == SLOW


def test_charging_and_gaps_are_left_out():
    rows = [
        sample(0, 50, 2000),
        sample(30, 55, 2100, status='charging', plugged='usb'),
        sample(60, 60, 2200),
        sample(60 + 3 * 60, 58, 2150),     # 3 hours later: too long to vouch for
    ]
    r = ba.analyse(rows)
    assert r['intervals'] == 0
    assert r['skipped'] == {'charging': 2, 'gap': 1}


def test_level_rise_or_short_on_battery_clock_means_it_charged():
    r = ba.analyse([sample(0, 50, 2000), sample(30, 52, 2050)])
    assert r['skipped'] == {'charged': 1}
    # Unplugged at both ends, but Android's on-battery clock barely moved.
    r = ba.analyse([sample(0, 50, 2000, on_batt_ms=10**7), sample(30, 50, 1990, on_batt_ms=10**7 + 60000)])
    assert r['skipped'] == {'charged': 1}


def test_counter_reset_is_unknown_not_negative():
    a = sample(0, 80, 3000, cpu_ms=500000, gps_ms=900000, proc_start=1000, proc_cpu=9000)
    b = sample(30, 79, 2950, cpu_ms=100, gps_ms=50, proc_start=1000, proc_cpu=12000,
               on_batt_ms=10**7 + 30 * 60000)
    iv, _ = ba.build_interval(a, b)
    assert iv['gps_ms'] is None              # health reset: GPS unknown
    assert iv['cpu_ms'] == 3000              # but the process CPU clock carried on
    # A new process: its CPU clock restarted too.
    c = sample(30, 79, 2950, cpu_ms=100, proc_start=5000, proc_cpu=10)
    iv, _ = ba.build_interval(a, c)
    assert iv['cpu_ms'] is None


def test_groups_by_settings_and_names_what_changed():
    rows = [
        sample(0, 90, 4000), sample(60, 88, 3900),                     # slow: 2 %/h
        sample(120, 88, 3900, settings=FAST),                           # change happens in here
        sample(180, 84, 3700, settings=FAST),                           # fast: 4 %/h
    ]
    r = ba.analyse(rows)
    assert r['skipped'].get('settings_changed') == 1
    by = {g['settings']['interval_s']: g for g in r['groups']}
    assert by[30]['pct_per_h'] == 2.0 and by[5]['pct_per_h'] == 4.0
    assert by[5]['mah_per_h'] == 200.0
    assert r['varying_keys'] == ['interval_s', 'priority']
    assert r['changes'][0]['changed'] == {'interval_s': [30, 5], 'priority': ['auto', 'high']}


def test_screen_on_and_off_are_split():
    rows = [
        sample(0, 90, 4000, screen_on=True, screen_off_ms=10**7),
        sample(60, 80, 3500, screen_on=True, screen_off_ms=10**7),          # screen on all hour
        sample(120, 79, 3450, screen_on=False, screen_off_ms=10**7 + 60 * 60000),  # off all hour
    ]
    o = ba.analyse(rows)['overall']
    assert o['screen_on_pct_per_h'] == 10.0 and o['screen_on_mah_per_h'] == 500.0
    assert o['screen_off_pct_per_h'] == 1.0 and o['screen_off_mah_per_h'] == 50.0
    assert o['screen_off_share'] == 0.5


def test_devices_are_paired_separately():
    rows = [sample(0, 80, 3000, device='a'), sample(10, 70, 2000, device='b'),
            sample(60, 79, 2950, device='a'), sample(70, 69, 1950, device='b')]
    r = ba.analyse(rows)
    assert r['intervals'] == 2
    assert r['overall']['pct_per_h'] == 1.0


@pytest.mark.parametrize('raw,ma', [(-250000, 250.0), (250000, 250.0), (-480, 480.0), (None, None)])
def test_current_units(raw, ma):
    assert ba.current_ma(raw) == ma


def test_flatten_for_csv():
    flat = ba.flatten(sample(0, 80, 3000, gps_ms=42))
    assert flat['timestamp'].startswith('2026-12-19T08:00')
    assert flat['settings.interval_s'] == 30
    assert flat['health.TIMER_GPS_SENSOR_ms'] == 42
    assert flat['health.TIMERS_WAKELOCKS_PARTIAL_count'] == 3
    assert flat['capture.saved'] == 0
    assert flat['app.process_start_ms'] == 1000


def _drop(s, *path):
    """The app sends a counter only once it is non-zero: take it out of a sample."""
    d = s
    for k in path[:-1]:
        d = d[k]
    d.pop(path[-1], None)
    return s


def test_a_counter_first_sent_mid_range_counts_from_zero():
    a = _drop(_drop(sample(0, 80, 3000), 'app', 'health', 't', 'TIMER_GPS_SENSOR'), 'app', 'capture', 'saved')
    b = sample(30, 79, 2950, gps_ms=15 * 60000, saved=40)
    b['app']['capture']['upload_runs'] = 6
    o = ba.analyse([a, b])['overall']
    assert o['app_gps_min_per_h'] == 30.0
    assert o['capture_per_h']['saved'] == 80.0
    assert o['capture_per_h']['upload_runs'] == 12.0


def test_a_counter_never_sent_stays_unknown():
    a = _drop(sample(0, 80, 3000), 'app', 'health', 't', 'TIMER_MOBILE_RADIO_ACTIVE')
    b = _drop(sample(60, 78, 2900), 'app', 'health', 't', 'TIMER_MOBILE_RADIO_ACTIVE')
    assert ba.analyse([a, b])['overall']['app_radio_min_per_h'] is None


def test_each_capture_counter_is_rated_over_its_own_hours():
    rows = [sample(0, 80, 3000), sample(60, 79, 2950), sample(120, 78, 2900), sample(180, 77, 2850)]
    for i, r in enumerate(rows):
        r['app']['capture']['upload_runs'] = 12 * i
    rows[2]['app']['capture_since_ms'] = 5    # counters reset in the app between 1 h and 2 h
    rows[3]['app']['capture_since_ms'] = 5
    rows[2]['app']['capture']['upload_runs'] = 0
    rows[3]['app']['capture']['upload_runs'] = 12
    o = ba.analyse(rows)['overall']
    assert o['capture_per_h']['upload_runs'] == 12.0   # the reset hour is left out, not counted as 0


def test_wifi_time_sums_receive_and_transmit():
    a, b = sample(0, 80, 3000), sample(60, 79, 2950)
    b['app']['health']['m']['MEASUREMENT_WIFI_RX_MS'] = 90000
    b['app']['health']['m']['MEASUREMENT_WIFI_TX_MS'] = 30000
    r = ba.analyse([a, b])
    assert r['overall']['app_wifi_min_per_h'] == 2.0
    assert r['rates'][0]['wifi_min_per_h'] == 2.0



def test_modelled_estimate_bills_each_part_once():
    a = sample(0, 80, 3000)
    # One hour: 6 min GPS, 36 s CPU, 1 min mobile radio, 12 min awake, 1 min Wi-Fi.
    b = sample(60, 78, 2900, cpu_ms=36000, gps_ms=6 * 60000, radio_ms=60000, wl_ms=12 * 60000)
    b['app']['health']['m']['MEASUREMENT_WIFI_RX_MS'] = 60000
    r = ba.analyse([a, b])
    o, ma = r['overall'], ba.MODEL_MA
    parts = o['model_parts_per_h']
    assert parts['gps'] == round(0.1 * ma['gps'], 2)
    assert parts['cpu'] == round(0.01 * ma['cpu'], 2)
    assert parts['radio'] == round(ma['radio'] / 60, 2)
    assert parts['wifi'] == round(ma['wifi'] / 60, 2)
    # Wakelock time is billed at the small awake rate, never at the CPU rate.
    assert parts['wakelock'] == round(0.2 * ma['wakelock'], 2)
    total = 0.1 * ma['gps'] + 0.01 * ma['cpu'] + ma['radio'] / 60 + ma['wifi'] / 60 + 0.2 * ma['wakelock']
    assert o['model_mah_per_h'] == round(total, 2)
    assert o['model_share'] == round(round(total, 2) / 100.0, 3)
    assert r['rates'][0]['model_mah_per_h'] == round(total, 2)
    assert r['groups'][0]['model_mah_per_h'] == round(total, 2)


def test_modelled_estimate_needs_health_stats_and_no_reset():
    a, b = sample(0, 80, 3000), sample(60, 78, 2900, gps_ms=60000)
    a['app'].pop('health')
    b['app'].pop('health')
    assert ba.analyse([a, b])['overall']['model_mah_per_h'] is None
    # GPS went backwards while the on-battery clock carried on: unknown, not 0.
    a = sample(0, 80, 3000, gps_ms=900000)
    b = sample(60, 78, 2900, gps_ms=50)
    iv, _ = ba.build_interval(a, b)
    assert iv['model_mah'] is None
    # Never reported at all: the part was not used.
    a = _drop(sample(0, 80, 3000), 'app', 'health', 't', 'TIMER_MOBILE_RADIO_ACTIVE')
    b = _drop(sample(60, 78, 2900, gps_ms=60000), 'app', 'health', 't', 'TIMER_MOBILE_RADIO_ACTIVE')
    iv, _ = ba.build_interval(a, b)
    assert iv['model_parts']['radio'] == 0 and iv['model_mah'] > 0


ON = {**SLOW, 'tracking_active': True, 'tracking_paused': False}
PAUSED = {**SLOW, 'tracking_active': True, 'tracking_paused': True}


def _hours(start_min, n, settings, start_mah, mah_per_h, gps_ms_per_h=0, level=80, screen_on=False):
    """n consecutive one-hour samples (n + 1 rows) at a steady drain."""
    rows = []
    for i in range(n + 1):
        rows.append(sample(start_min + 60 * i, level, start_mah - mah_per_h * i, settings=settings,
                           gps_ms=gps_ms_per_h * i, screen_on=screen_on,
                           screen_off_ms=10**7 + (0 if screen_on else (start_min + 60 * i) * 60000)))
    return rows


def test_tracking_cost_is_screen_off_drain_over_the_paused_baseline():
    rows = _hours(0, 2, ON, 4000, 60) + _hours(180, 2, PAUSED, 3800, 20)
    r = ba.analyse(rows)
    c = r['tracking_cost']
    assert c['on_hours'] == 2.0 and c['off_hours'] == 2.0
    assert c['on_mah_per_h'] == 60.0 and c['off_mah_per_h'] == 20.0
    assert c['unit'] == 'mAh/h' and c['per_h'] == 40.0 and c['share'] == round(40 / 60, 3)
    on_group = next(g for g in r['groups'] if not g['settings']['tracking_paused'])
    paused_group = next(g for g in r['groups'] if g['settings']['tracking_paused'])
    assert on_group['tracking_cost_per_h'] == 40.0
    assert paused_group['tracking_cost_per_h'] is None


def test_tracking_cost_waits_for_enough_paused_hours():
    rows = _hours(0, 3, ON, 4000, 60) + _hours(240, 1, PAUSED, 3800, 20)
    rows = rows[:-1] + [sample(270, 80, 3790, settings=PAUSED, screen_off_ms=10**7 + 270 * 60000)]
    c = ba.analyse(rows)['tracking_cost']
    assert c['off_hours'] == 0.5 and c['off_mah_per_h'] is None
    assert c['per_h'] is None and c['unit'] is None


def test_tracking_cost_below_zero_is_noise():
    rows = _hours(0, 2, ON, 4000, 20) + _hours(180, 2, PAUSED, 3800, 25)
    c = ba.analyse(rows)['tracking_cost']
    assert c['raw_per_h'] == -5.0 and c['per_h'] == 0.0


def test_paused_hours_with_gps_and_screen_on_hours_are_not_baseline():
    rows = (_hours(0, 2, ON, 4000, 60) + _hours(180, 2, PAUSED, 3800, 20, gps_ms_per_h=60000)
            + _hours(360, 2, PAUSED, 3700, 200, screen_on=True))
    c = ba.analyse(rows)['tracking_cost']
    assert c['left_out_not_paused'] == 2
    assert c['off_hours'] == 0.0 and c['per_h'] is None
