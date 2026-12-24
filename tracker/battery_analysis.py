"""Turn raw BatterySample rows into drain rates per settings combination.

Pure Python (no ORM, no Django imports) so it tests without a database. Input
is a list of dicts with the BatterySample column names (``.values()`` output);
everything the phone counts is cumulative, so the interesting numbers are the
differences between consecutive samples of one device.

An *interval* is a pair of consecutive samples. It counts toward the rates only
when the phone was on battery for all of it: neither end charging, the level
did not rise, and (where the phone reports it) Android's on-battery clock
advanced by about as much as the wall clock. Android resets its per-app
counters when it resets battery stats (usually on unplugging after a full
charge) and the process CPU clock restarts with the process, so a counter that
went backwards is treated as unknown for that interval rather than negative.

App counter names are Android's own ``android.os.health.UidHealthStats``
constants, sent by the phone under ``app.health``:
``m`` measurements, ``t`` timers ([count, ms]), ``tm`` timer maps summed
([count, ms, entries]), ``mm`` measurement maps summed.
"""
import json

MAX_GAP_S = 2 * 3600          # longer than this between samples: can't vouch for it
SCREEN_OFF_FRACTION = 0.95    # an interval this screen-off counts as "screen off"

# UidHealthStats names used for the headline figures.
CPU_KEYS = ('MEASUREMENT_USER_CPU_TIME_MS', 'MEASUREMENT_SYSTEM_CPU_TIME_MS')
ON_BATTERY = 'MEASUREMENT_REALTIME_BATTERY_MS'
SCREEN_OFF = 'MEASUREMENT_REALTIME_SCREEN_OFF_BATTERY_MS'
GPS_TIMER = 'TIMER_GPS_SENSOR'
RADIO_TIMER = 'TIMER_MOBILE_RADIO_ACTIVE'
WIFI_ACTIVE_KEYS = ('MEASUREMENT_WIFI_RX_MS', 'MEASUREMENT_WIFI_TX_MS')
WAKELOCKS = 'TIMERS_WAKELOCKS_PARTIAL'
NET_BYTE_KEYS = ('MEASUREMENT_MOBILE_RX_BYTES', 'MEASUREMENT_MOBILE_TX_BYTES',
                 'MEASUREMENT_WIFI_RX_BYTES', 'MEASUREMENT_WIFI_TX_BYTES')
MOBILE_BYTE_KEYS = ('MEASUREMENT_MOBILE_RX_BYTES', 'MEASUREMENT_MOBILE_TX_BYTES')
POWER_SUFFIX = '_POWER_MAMS'   # milliamp-milliseconds; 0 on phones without a power profile

# The app's own (CaptureStats) counters worth a per-hour rate on the page.
CAPTURE_RATES = ('saved', 'dwell', 'cycle_skipped', 'cycle_no_fix', 'cycle_miss', 'cell_scanned', 'cell_recorded',
                 'boost_saved', 'upload_runs',
                 # Fixes per delivery: whether the app gets screen-off fixes in batches
                 # (~6 at 10 s) or one by one (1). Not whether the GPS chip batches.
                 'stream_fixes', 'stream_deliveries', 'batch_fallback', 'late_saved', 'burst_held')

# The modelled Roamly estimate: Roamly's own busy time for each part x a typical
# current for that part while busy. These are typical phone figures, not this
# phone's: Android keeps the real ones in a power profile that apps cannot read,
# so expect the estimate to be off by up to about 2x either way. Each part is
# counted once: CPU time covers the work itself, and wakelock time is billed
# only at the small cost of keeping the phone out of deep sleep.
MODEL_MA = {
    'gps': 30.0,        # GNSS receiver on (TIMER_GPS_SENSOR)
    'cpu': 50.0,        # per second of Roamly's CPU time, mostly on the small cores
    'radio': 150.0,     # mobile radio active (TIMER_MOBILE_RADIO_ACTIVE)
    'wifi': 100.0,      # Wi-Fi receiving or sending for Roamly (WIFI_RX_MS + WIFI_TX_MS)
    'wakelock': 10.0,   # phone held awake by Roamly's partial wakelocks
}
# The measured share: screen-off drain while tracking runs, minus screen-off
# drain while it is paused from the notification (Pause keeps the upload worker,
# and so the snapshots, going; Stop does not). Each side needs this many hours.
TRACKING_COST_MIN_HOURS = 1.0
GROUP_COST_MIN_HOURS = 1.0
MODEL_PARTS = {'gps': 'gps_ms', 'cpu': 'cpu_ms', 'radio': 'radio_ms', 'wifi': 'wifi_ms', 'wakelock': 'wakelock_ms'}


def current_ma(raw):
    """Phones report current in µA, a few in mA, with either sign. Anything a
    running phone could plausibly draw in mA is under 10,000; as µA that would
    be under 10 mA, which a phone awake enough to sample never is."""
    if raw is None:
        return None
    v = abs(raw)
    return round(v / 1000.0 if v >= 10000 else float(v), 1)


def is_charging(s):
    return (s.get('status') in ('charging', 'full')) or bool(s.get('plugged'))


def _health(s):
    app = s.get('app') or {}
    h = app.get('health') or {}
    return h if isinstance(h, dict) else {}


def _measure(s, name):
    v = (_health(s).get('m') or {}).get(name)
    return v if isinstance(v, (int, float)) else None


def _timer_ms(s, name, group='t'):
    v = (_health(s).get(group) or {}).get(name)
    if isinstance(v, (list, tuple)) and len(v) >= 2 and isinstance(v[1], (int, float)):
        return v[1]
    return None


def _delta(a, b):
    """b - a for a counter, or None when either is missing or it went backwards (reset)."""
    if a is None or b is None or b < a:
        return None
    return b - a


def _seen_delta(a, b):
    """Like _delta, for a value the app leaves out while it is zero (health
    stats and capture counters are sent only when non-zero): missing at one end
    means 0 there. Missing at both ends means the phone never reported it."""
    if a is None and b is None:
        return None
    return _delta(a or 0, b or 0)


def _seen_sum(a_vals, b_vals):
    """Sum of _seen_delta over the parts the phone reported at either end; None
    when it reported none of them, or when one went backwards (a reset)."""
    parts = [(x, y) for x, y in zip(a_vals, b_vals) if x is not None or y is not None]
    if not parts:
        return None
    deltas = [_seen_delta(x, y) for x, y in parts]
    return None if any(d is None for d in deltas) else sum(deltas)


def _sum_delta(a_vals, b_vals):
    """Sum of the parts' deltas. One part going backwards means a reset, so the
    whole sum is unknown rather than an undercount."""
    total, seen = 0, False
    for x, y in zip(a_vals, b_vals):
        if x is not None and y is not None and y < x:
            return None
        d = _delta(x, y)
        if d is not None:
            total += d
            seen = True
    return total if seen else None


def _app_value(s, key):
    v = (s.get('app') or {}).get(key)
    return v if isinstance(v, (int, float)) else None


def tracking_running(settings):
    """Was Roamly capturing locations? Paused from the notification, or not
    active, is the baseline; recording an activity always counts as running."""
    st = settings or {}
    if st.get('recording'):
        return True
    return bool(st.get('tracking_active')) and not st.get('tracking_paused')


def signature(settings):
    return json.dumps(settings or {}, sort_keys=True, separators=(',', ':'))


def build_interval(a, b):
    """Metrics for one pair of consecutive samples, or (None, reason) if it can't count."""
    dt = (b['timestamp'] - a['timestamp']).total_seconds()
    if dt <= 0:
        return None, 'order'
    if dt > MAX_GAP_S:
        return None, 'gap'
    if is_charging(a) or is_charging(b):
        return None, 'charging'
    la, lb = a.get('level'), b.get('level')
    if la is not None and lb is not None and lb > la + 0.5:
        return None, 'charged'
    on_batt = _delta(_measure(a, ON_BATTERY), _measure(b, ON_BATTERY))
    health_ok = on_batt is not None
    if health_ok and on_batt < 0.9 * dt * 1000:
        return None, 'charged'

    hours = dt / 3600.0
    iv = {
        'start': a['timestamp'], 'end': b['timestamp'], 'hours': hours,
        'signature': signature(a.get('settings')),
        'settings': a.get('settings') or {},
        'same_settings': signature(a.get('settings')) == signature(b.get('settings')),
        'drain_pct': (la - lb) if la is not None and lb is not None else None,
        'drain_mah': None, 'screen_off': None,
        'cpu_ms': None, 'gps_ms': None, 'radio_ms': None, 'wifi_ms': None, 'wakelock_ms': None,
        'net_bytes': None, 'mobile_bytes': None, 'app_mah': None,
        'model_mah': None, 'model_parts': {},
        'running': tracking_running(a.get('settings'))
                   if tracking_running(a.get('settings')) == tracking_running(b.get('settings')) else None,
        'capture': {},
    }
    ca, cb = a.get('charge_counter_uah'), b.get('charge_counter_uah')
    if ca and cb and ca > 0 and cb > 0 and cb <= ca:
        iv['drain_mah'] = (ca - cb) / 1000.0

    if health_ok:
        off = _delta(_measure(a, SCREEN_OFF), _measure(b, SCREEN_OFF))
        if off is not None and on_batt > 0:
            iv['screen_off'] = min(1.0, off / on_batt)
        iv['cpu_ms'] = _sum_delta([_measure(a, k) for k in CPU_KEYS], [_measure(b, k) for k in CPU_KEYS])
        iv['gps_ms'] = _seen_delta(_timer_ms(a, GPS_TIMER), _timer_ms(b, GPS_TIMER))
        iv['radio_ms'] = _seen_delta(_timer_ms(a, RADIO_TIMER), _timer_ms(b, RADIO_TIMER))
        iv['wakelock_ms'] = _seen_delta(_timer_ms(a, WAKELOCKS, 'tm'), _timer_ms(b, WAKELOCKS, 'tm'))
        iv['wifi_ms'] = _seen_sum([_measure(a, k) for k in WIFI_ACTIVE_KEYS], [_measure(b, k) for k in WIFI_ACTIVE_KEYS])
        iv['mobile_bytes'] = _seen_sum([_measure(a, k) for k in MOBILE_BYTE_KEYS],
                                        [_measure(b, k) for k in MOBILE_BYTE_KEYS])
        power_keys = sorted(k for k in ((_health(b).get('m') or {})) if k.endswith(POWER_SUFFIX))
        mams = _sum_delta([_measure(a, k) for k in power_keys], [_measure(b, k) for k in power_keys])
        if mams:
            iv['app_mah'] = mams / 3_600_000.0
    if iv['screen_off'] is None and a.get('screen_on') is not None and a.get('screen_on') == b.get('screen_on'):
        # Same state at both ends: a fair guess, and the only one without health stats.
        iv['screen_off'] = 0.0 if a['screen_on'] else 1.0

    # Process CPU clock: valid only within one process.
    if iv['cpu_ms'] is None and _app_value(a, 'process_start_ms') == _app_value(b, 'process_start_ms'):
        iv['cpu_ms'] = _delta(_app_value(a, 'process_cpu_ms'), _app_value(b, 'process_cpu_ms'))
    reported = {
        'gps': (_timer_ms(a, GPS_TIMER), _timer_ms(b, GPS_TIMER)),
        'radio': (_timer_ms(a, RADIO_TIMER), _timer_ms(b, RADIO_TIMER)),
        'wakelock': (_timer_ms(a, WAKELOCKS, 'tm'), _timer_ms(b, WAKELOCKS, 'tm')),
        'wifi': tuple(_measure(s, k) for s in (a, b) for k in WIFI_ACTIVE_KEYS),
    }
    reset = any(iv[MODEL_PARTS[p]] is None and any(v is not None for v in vals) for p, vals in reported.items())
    if health_ok and iv['cpu_ms'] is not None and not reset:
        # Within on-battery health stats a part the phone never reported was
        # never used (zeros are left out), so it counts as 0, not unknown; one
        # that went backwards (a reset) makes the whole estimate unknown.
        iv['model_parts'] = {part: (iv[key] or 0) / 3_600_000.0 * MODEL_MA[part]
                             for part, key in MODEL_PARTS.items()}
        iv['model_mah'] = sum(iv['model_parts'].values())
    # Per-uid traffic counters run from boot: valid while the boot clock kept going.
    ea, eb = _app_value(a, 'elapsed_ms'), _app_value(b, 'elapsed_ms')
    if ea is not None and eb is not None and eb > ea:
        iv['net_bytes'] = _sum_delta([_app_value(a, 'uid_tx_bytes'), _app_value(a, 'uid_rx_bytes')],
                                     [_app_value(b, 'uid_tx_bytes'), _app_value(b, 'uid_rx_bytes')])
    if iv['net_bytes'] is None and health_ok:
        iv['net_bytes'] = _sum_delta([_measure(a, k) for k in NET_BYTE_KEYS], [_measure(b, k) for k in NET_BYTE_KEYS])

    app_a, app_b = a.get('app') or {}, b.get('app') or {}
    cap_a, cap_b = app_a.get('capture'), app_b.get('capture')
    if isinstance(cap_a, dict) and isinstance(cap_b, dict) \
            and app_a.get('capture_since_ms') == app_b.get('capture_since_ms'):
        # The app sends every counter that is not zero, so a missing one is 0.
        # A reset in between (Diagnostics' "Reset") changes capture_since_ms.
        for key in CAPTURE_RATES:
            d = _delta(cap_a.get(key, 0), cap_b.get(key, 0))
            if d is not None:
                iv['capture'][key] = d
    return iv, None


class _Acc:
    """Sums for one group; every metric keeps its own hours, since a phone can
    report the charge counter but not GPS time, or the other way round."""

    METRICS = ('drain_pct', 'drain_mah', 'cpu_ms', 'gps_ms', 'radio_ms', 'wifi_ms', 'wakelock_ms',
               'net_bytes', 'mobile_bytes', 'app_mah', 'model_mah')

    def __init__(self):
        self.hours = 0.0
        self.n = 0
        self.sums = {m: 0.0 for m in self.METRICS}
        self.hrs = {m: 0.0 for m in self.METRICS}
        self.off_hours = 0.0
        self.off_sums = {'drain_pct': 0.0, 'drain_mah': 0.0}
        self.off_hrs = {'drain_pct': 0.0, 'drain_mah': 0.0}
        self.on_hours = 0.0
        self.on_sums = {'drain_pct': 0.0, 'drain_mah': 0.0}
        self.on_hrs = {'drain_pct': 0.0, 'drain_mah': 0.0}
        self.screen_off_hours = 0.0
        self.screen_known_hours = 0.0
        self.capture = {}
        self.capture_hours = {}   # per counter: hours of the intervals that measured it
        self.model_parts = {p: 0.0 for p in MODEL_MA}

    def add(self, iv):
        h = iv['hours']
        self.hours += h
        self.n += 1
        for m in self.METRICS:
            if iv[m] is not None:
                self.sums[m] += iv[m]
                self.hrs[m] += h
        so = iv['screen_off']
        if so is not None:
            self.screen_known_hours += h
            self.screen_off_hours += so * h
            if so >= SCREEN_OFF_FRACTION:
                bucket, sums, hrs = 'off', self.off_sums, self.off_hrs
                self.off_hours += h
            elif so <= 1 - SCREEN_OFF_FRACTION:
                bucket, sums, hrs = 'on', self.on_sums, self.on_hrs
                self.on_hours += h
            else:
                bucket = None
            if bucket:
                for m in ('drain_pct', 'drain_mah'):
                    if iv[m] is not None:
                        sums[m] += iv[m]
                        hrs[m] += h
        for p, v in iv['model_parts'].items():
            self.model_parts[p] += v
        for k, v in iv['capture'].items():
            self.capture[k] = self.capture.get(k, 0) + v
            self.capture_hours[k] = self.capture_hours.get(k, 0.0) + h

    @staticmethod
    def _rate(total, hours, scale=1.0, nd=2):
        return round(total * scale / hours, nd) if hours > 0.05 else None

    def result(self):
        r = self._rate
        app_mah_h = r(self.sums['app_mah'], self.hrs['app_mah'], nd=3)
        drain_mah_h = r(self.sums['drain_mah'], self.hrs['drain_mah'], nd=1)
        model_h = self.hrs['model_mah']
        model_mah_h = r(self.sums['model_mah'], model_h, nd=2)
        return {
            'intervals': self.n,
            'hours': round(self.hours, 2),
            'pct_per_h': r(self.sums['drain_pct'], self.hrs['drain_pct']),
            'mah_per_h': drain_mah_h,
            'screen_off_share': round(self.screen_off_hours / self.screen_known_hours, 3)
                                 if self.screen_known_hours > 0 else None,
            'screen_off_hours': round(self.off_hours, 2),
            'screen_off_pct_per_h': r(self.off_sums['drain_pct'], self.off_hrs['drain_pct']),
            'screen_off_mah_per_h': r(self.off_sums['drain_mah'], self.off_hrs['drain_mah'], nd=1),
            'screen_on_hours': round(self.on_hours, 2),
            'screen_on_pct_per_h': r(self.on_sums['drain_pct'], self.on_hrs['drain_pct']),
            'screen_on_mah_per_h': r(self.on_sums['drain_mah'], self.on_hrs['drain_mah'], nd=1),
            'app_cpu_s_per_h': r(self.sums['cpu_ms'], self.hrs['cpu_ms'], 1 / 1000.0, 1),
            'app_gps_min_per_h': r(self.sums['gps_ms'], self.hrs['gps_ms'], 1 / 60000.0, 1),
            'app_radio_min_per_h': r(self.sums['radio_ms'], self.hrs['radio_ms'], 1 / 60000.0, 2),
            'app_wifi_min_per_h': r(self.sums['wifi_ms'], self.hrs['wifi_ms'], 1 / 60000.0, 2),
            'app_wakelock_min_per_h': r(self.sums['wakelock_ms'], self.hrs['wakelock_ms'], 1 / 60000.0, 1),
            'app_kb_per_h': r(self.sums['net_bytes'], self.hrs['net_bytes'], 1 / 1024.0, 1),
            'app_mobile_kb_per_h': r(self.sums['mobile_bytes'], self.hrs['mobile_bytes'], 1 / 1024.0, 1),
            'app_mah_per_h': app_mah_h,
            'app_share': round(app_mah_h / drain_mah_h, 3) if app_mah_h and drain_mah_h else None,
            'model_mah_per_h': model_mah_h,
            'model_parts_per_h': {p: r(v, model_h, nd=2) for p, v in self.model_parts.items()}
                                 if model_mah_h is not None else {},
            'model_share': round(model_mah_h / drain_mah_h, 3) if model_mah_h is not None and drain_mah_h else None,
            'capture_per_h': {k: r(v, self.capture_hours[k], nd=1) for k, v in sorted(self.capture.items())},
        }


def _rate_or_none(total, hours, nd):
    return round(total / hours, nd) if hours >= TRACKING_COST_MIN_HOURS else None


def tracking_cost(intervals):
    """What tracking costs, measured: screen-off drain with tracking running
    minus screen-off drain while paused. Screen-off only, since the screen and
    whatever else the phone does with it on would swamp the difference. A
    'paused' interval in which Roamly still held the GPS was not really paused
    (the pause came part-way), so it is left out of the baseline."""
    sides = {s: {'hours': 0.0, 'sums': {'drain_mah': 0.0, 'drain_pct': 0.0},
                 'hrs': {'drain_mah': 0.0, 'drain_pct': 0.0}} for s in ('on', 'off')}
    not_paused = 0
    for iv in intervals:
        if iv['running'] is None or iv['screen_off'] is None or iv['screen_off'] < SCREEN_OFF_FRACTION:
            continue
        if iv['running'] is False and iv['gps_ms']:
            not_paused += 1
            continue
        side = sides['on' if iv['running'] else 'off']
        side['hours'] += iv['hours']
        for m in ('drain_mah', 'drain_pct'):
            if iv[m] is not None:
                side['sums'][m] += iv[m]
                side['hrs'][m] += iv['hours']
    on, off = sides['on'], sides['off']
    out = {
        'min_hours': TRACKING_COST_MIN_HOURS,
        'on_hours': round(on['hours'], 2), 'off_hours': round(off['hours'], 2),
        'on_mah_per_h': _rate_or_none(on['sums']['drain_mah'], on['hrs']['drain_mah'], 1),
        'off_mah_per_h': _rate_or_none(off['sums']['drain_mah'], off['hrs']['drain_mah'], 1),
        'on_pct_per_h': _rate_or_none(on['sums']['drain_pct'], on['hrs']['drain_pct'], 2),
        'off_pct_per_h': _rate_or_none(off['sums']['drain_pct'], off['hrs']['drain_pct'], 2),
        'left_out_not_paused': not_paused,
        'per_h': None, 'unit': None, 'raw_per_h': None, 'share': None,
    }
    if out['on_mah_per_h'] is not None and out['off_mah_per_h'] is not None:
        unit, a, b = 'mAh/h', out['on_mah_per_h'], out['off_mah_per_h']
    elif out['on_pct_per_h'] is not None and out['off_pct_per_h'] is not None:
        unit, a, b = '%/h', out['on_pct_per_h'], out['off_pct_per_h']
    else:
        return out
    raw = round(a - b, 2)
    # Below zero is noise (the baseline hours had more going on), not a gain.
    out.update({'unit': unit, 'raw_per_h': raw, 'per_h': max(0.0, raw),
                'share': round(max(0.0, raw) / a, 3) if a > 0 else None})
    return out


def _group_cost(row, cost):
    """One settings combination's screen-off drain over the paused baseline."""
    if not tracking_running(row['settings']) or cost['unit'] is None \
            or row['screen_off_hours'] < GROUP_COST_MIN_HOURS:
        return None
    if cost['unit'] == 'mAh/h':
        mine, base = row['screen_off_mah_per_h'], cost['off_mah_per_h']
    else:
        mine, base = row['screen_off_pct_per_h'], cost['off_pct_per_h']
    if mine is None or base is None:
        return None
    return round(max(0.0, mine - base), 2)


def _settings_diff(before, after):
    keys = sorted(set(before) | set(after))
    return {k: [before.get(k), after.get(k)] for k in keys if before.get(k) != after.get(k)}


def analyse(samples):
    """Everything the Battery tab draws, from one device's (or several devices')
    samples. ``samples`` need not be sorted; each device is paired separately."""
    by_device = {}
    for s in samples:
        by_device.setdefault(s.get('device_id') or '', []).append(s)

    intervals, skipped, changes = [], {}, []
    for dev, rows in by_device.items():
        rows.sort(key=lambda s: s['timestamp'])
        for a, b in zip(rows, rows[1:]):
            iv, why = build_interval(a, b)
            if iv is None:
                skipped[why] = skipped.get(why, 0) + 1
            else:
                iv['device_id'] = dev
                intervals.append(iv)
            sa, sb = a.get('settings') or {}, b.get('settings') or {}
            if signature(sa) != signature(sb):
                changes.append({'t': b['timestamp'], 'device_id': dev, 'changed': _settings_diff(sa, sb)})

    overall, groups = _Acc(), {}
    for iv in intervals:
        overall.add(iv)
        if not iv['same_settings']:
            skipped['settings_changed'] = skipped.get('settings_changed', 0) + 1
            continue
        g = groups.get(iv['signature'])
        if g is None:
            g = groups[iv['signature']] = {'settings': iv['settings'], 'acc': _Acc(),
                                           'first': iv['start'], 'last': iv['end']}
        g['acc'].add(iv)
        g['first'] = min(g['first'], iv['start'])
        g['last'] = max(g['last'], iv['end'])

    cost = tracking_cost(intervals)
    group_list = []
    for g in groups.values():
        row = g['acc'].result()
        row.update({'settings': g['settings'], 'first': g['first'], 'last': g['last']})
        row['tracking_cost_per_h'] = _group_cost(row, cost)
        group_list.append(row)
    group_list.sort(key=lambda r: -r['hours'])

    all_keys = sorted({k for g in group_list for k in g['settings']})
    varying = [k for k in all_keys
               if len({json.dumps(g['settings'].get(k), sort_keys=True) for g in group_list}) > 1]

    series = []
    for s in sorted(samples, key=lambda s: s['timestamp']):
        series.append({
            't': s['timestamp'], 'device_id': s.get('device_id') or '',
            'level': s.get('level'), 'charging': is_charging(s),
            'screen_on': s.get('screen_on'), 'power_save': s.get('power_save'),
            'current_ma': current_ma(s.get('current_avg') if s.get('current_avg') else s.get('current_now')),
            'current_now_ma': current_ma(s.get('current_now')),
            'temperature_c': s.get('temperature_c'),
            'charge_mah': round(s['charge_counter_uah'] / 1000.0, 1) if s.get('charge_counter_uah') else None,
        })

    rate_series = []
    for iv in sorted(intervals, key=lambda i: i['start']):
        h = iv['hours']
        rate_series.append({
            'start': iv['start'], 'end': iv['end'], 'device_id': iv['device_id'],
            'pct_per_h': round(iv['drain_pct'] / h, 2) if iv['drain_pct'] is not None else None,
            'mah_per_h': round(iv['drain_mah'] / h, 1) if iv['drain_mah'] is not None else None,
            'app_mah_per_h': round(iv['app_mah'] / h, 3) if iv['app_mah'] is not None else None,
            'model_mah_per_h': round(iv['model_mah'] / h, 2) if iv['model_mah'] is not None else None,
            'gps_min_per_h': round(iv['gps_ms'] / h / 60000.0, 1) if iv['gps_ms'] is not None else None,
            'cpu_s_per_h': round(iv['cpu_ms'] / h / 1000.0, 1) if iv['cpu_ms'] is not None else None,
            'radio_min_per_h': round(iv['radio_ms'] / h / 60000.0, 2) if iv['radio_ms'] is not None else None,
            'wifi_min_per_h': round(iv['wifi_ms'] / h / 60000.0, 2) if iv['wifi_ms'] is not None else None,
            'screen_off': round(iv['screen_off'], 2) if iv['screen_off'] is not None else None,
        })

    return {
        'samples': len(samples),
        'intervals': len(intervals),
        'skipped': skipped,
        'overall': overall.result(),
        'tracking_cost': cost,
        'model_ma': dict(MODEL_MA),
        'groups': group_list,
        'varying_keys': varying,
        'changes': changes,
        'series': series,
        'rates': rate_series,
    }


# Other apps (BatterySample.apps, its own switch in the app). Each sample carries
# the use since the sample before it, so a window lines up with an interval.
APPS_MATCH_S = 30                 # window and interval ends may differ by this much
APPS_BASELINE_MIN_HOURS = 1.0     # screen-off hours before there is a level to compare with
APPS_MIN_SCREEN_MS = 10 * 60000   # on-screen time on battery before an app's drain means anything


def _window(s):
    apps = s.get('apps') or {}
    since, until = apps.get('since'), apps.get('until')
    return (since, until) if since and until else None


def _matches(iv, window):
    return (abs(window[0] / 1000.0 - iv['start'].timestamp()) <= APPS_MATCH_S
            and abs(window[1] / 1000.0 - iv['end'].timestamp()) <= APPS_MATCH_S)


# Counted with the rest, so its time on screen is not charged to another app,
# but not listed as an "other" app: "What Roamly costs" covers it.
OWN_PACKAGE = 'com.roamly'


def app_usage(samples):
    """What other apps did in these samples: time on screen, time with a running
    foreground service, and data. ``hours`` is how long is covered and
    ``gap_hours`` how long is missing between the first and last window.

    ``drain`` is the PHONE's drain above its screen-off level while the app was
    on screen (screen included), split by on-screen time where several apps
    shared an interval. Android gives apps no per-app battery figure, so this
    must never be called what the app used."""
    by_device = {}
    for s in samples:
        by_device.setdefault(s.get('device_id') or '', []).append(s)

    found, names, matched = {}, {}, []
    covered = gap = net_ms = 0
    off = {'drain_mah': [0.0, 0.0], 'drain_pct': [0.0, 0.0]}      # [drained, hours] with the screen off
    seen = access = False
    newest = None

    def row(pkg):
        return found.setdefault(pkg, {'screen_ms': 0, 'service_ms': 0, 'rx': 0, 'tx': 0,
                                      'drain': 0.0, 'drain_ms': 0})

    for rows in by_device.values():
        rows = sorted(rows, key=lambda s: s['timestamp'])
        last_until = None
        for i, s in enumerate(rows):
            iv = build_interval(rows[i - 1], s)[0] if i else None
            if iv and iv['screen_off'] is not None and iv['screen_off'] >= SCREEN_OFF_FRACTION:
                for m, acc in off.items():
                    if iv[m] is not None:
                        acc[0] += iv[m]
                        acc[1] += iv['hours']
            apps = s.get('apps') or {}
            if not apps:
                continue
            seen = True
            if newest is None or s['timestamp'] >= newest:
                newest, access = s['timestamp'], bool(apps.get('access'))
            names.update(apps.get('names') or {})
            net = apps.get('net') or {}
            if net:
                net_ms += net['until'] - net['since']
                for pkg, (rx, tx) in net['by'].items():
                    r = row(pkg)
                    r['rx'] += rx
                    r['tx'] += tx
            window = _window(s)
            if not window:
                continue
            covered += window[1] - window[0]
            if last_until is not None:
                gap += max(0, window[0] - last_until)
            last_until = window[1]
            use = apps.get('use') or {}
            for pkg, (screen, service) in use.items():
                r = row(pkg)
                r['screen_ms'] += screen
                r['service_ms'] += service
            if iv and _matches(iv, window):
                matched.append((iv, {p: v[0] for p, v in use.items() if v[0] > 0}))

    metric = next((m for m in ('drain_mah', 'drain_pct') if off[m][1] >= APPS_BASELINE_MIN_HOURS), None)
    if metric:
        base = off[metric][0] / off[metric][1]
        for iv, screen in matched:
            total = sum(screen.values())
            if not total or iv[metric] is None:
                continue
            # Not floored at zero here: the charge counter moves in steps, and
            # flooring each interval would count its noise as drain.
            above = iv[metric] - base * iv['hours']
            for pkg, ms in screen.items():
                r = row(pkg)
                r['drain'] += above * ms / total
                r['drain_ms'] += ms

    out = []
    for pkg, r in found.items():
        if pkg == OWN_PACKAGE:
            continue
        enough = metric and r['drain_ms'] >= APPS_MIN_SCREEN_MS
        out.append({
            'package': pkg, 'name': names.get(pkg) or pkg,
            'screen_ms': r['screen_ms'], 'service_ms': r['service_ms'], 'bytes': r['rx'] + r['tx'],
            'drain': round(max(0.0, r['drain']), 1) if enough else None,
            'drain_per_h': round(max(0.0, r['drain']) / (r['drain_ms'] / 3_600_000.0), 1) if enough else None,
        })
    out.sort(key=lambda r: (-r['screen_ms'], -r['service_ms'], -r['bytes'], r['name']))
    return {
        'seen': seen, 'access': access, 'apps': out,
        'hours': round(covered / 3_600_000.0, 1), 'gap_hours': round(gap / 3_600_000.0, 1),
        'net_hours': round(net_ms / 3_600_000.0, 1),
        'unit': {'drain_mah': 'mAh', 'drain_pct': '%'}.get(metric),
    }


# Comparing app versions: only everyday tracking at the same setup counts.
# Settings that change what tracking costs; the rest (and any a version does
# not send) do not split the comparison.
COMPARE_KEYS = ('interval_s', 'priority', 'max_accuracy_m', 'min_distance_m', 'adaptive_interval',
                'slow_when_still', 'suppress_drift', 'cell_logging', 'sync_on_mobile_data',
                'tracker_paired', 'simple_mode')
VERSION_MIN_HOURS = 8.0   # screen-off hours before a version's figures are worth comparing


def everyday_tracking(settings):
    """Tracking is running, with no activity being recorded and no Boost."""
    st = settings or {}
    return tracking_running(st) and not st.get('recording') and not st.get('boost')


def _same_setup(settings, reference):
    st = settings or {}
    return everyday_tracking(st) and all(
        st[k] == reference[k] for k in COMPARE_KEYS if k in st and k in reference)


def _change(before, after):
    return round((after - before) / before, 3) if before and after is not None else None


def compare_versions(samples, reference):
    """Battery use per app version, from ONE device's samples, oldest first (any
    iterable: only the previous sample is kept). ``reference`` is the settings
    to compare at, normally the newest everyday ones; intervals at another setup
    are only counted, as ``other_hours``.

    The figure to judge a version by is the phone's screen-off drain: it is
    measured, and includes what Google Play Services does on Roamly's behalf,
    which Roamly's own counters do not see."""
    reference = {k: v for k, v in (reference or {}).items() if k in COMPARE_KEYS}
    found, prev = {}, None
    for s in samples:
        version = s.get('app_version') or ''
        if version:
            v = found.setdefault(version, {'acc': _Acc(), 'other': 0.0, 'first': s['timestamp']})
            v['last'] = s['timestamp']
            if prev is not None and prev.get('app_version') == version:
                iv, _ = build_interval(prev, s)
                if iv is not None:
                    if _same_setup(prev.get('settings'), reference) and _same_setup(s.get('settings'), reference):
                        v['acc'].add(iv)
                    else:
                        v['other'] += iv['hours']
        prev = s

    rows = []
    for version, v in found.items():
        r = v['acc'].result()
        saved = r['capture_per_h'].get('saved')
        rows.append({
            'version': version, 'first': v['first'], 'last': v['last'],
            'hours': r['hours'], 'other_hours': round(v['other'], 2),
            'screen_off_hours': r['screen_off_hours'],
            'enough': r['screen_off_hours'] >= VERSION_MIN_HOURS,
            'screen_off_pct_per_h': r['screen_off_pct_per_h'],
            'screen_off_mah_per_h': r['screen_off_mah_per_h'],
            'android': (r['app_mah_per_h'], r['app_share']), 'model': (r['model_mah_per_h'], r['model_share']),
            'gps_min_per_h': r['app_gps_min_per_h'], 'cpu_s_per_h': r['app_cpu_s_per_h'],
            'wakelock_min_per_h': r['app_wakelock_min_per_h'],
            'points_per_h': saved,
        })
    rows.sort(key=lambda r: r['last'], reverse=True)
    # Roamly's own use: Android's estimate where the phone gives one for every
    # version, else ours. Compared in mAh an hour, never as a share of the drain:
    # when the whole phone drains less, an unchanged Roamly's share goes up.
    measured = [r for r in rows if r['hours'] > 0]
    kind = 'android' if measured and all(r['android'][0] is not None for r in measured) else 'model'
    for r in rows:
        pair = {'android': r.pop('android'), 'model': r.pop('model')}[kind]
        r['roamly_mah_per_h'], r['roamly_share'] = pair

    out = {'versions': rows, 'settings': reference, 'min_hours': VERSION_MIN_HOURS,
           'estimate': kind, 'baseline': None, 'change': None}
    if rows:
        # A test build is judged against the last finished release, so a second
        # test build does not hide what the first one changed.
        earlier = [r for r in rows[1:] if r['enough']]
        finished = [r for r in earlier if '-' not in r['version']] if '-' in rows[0]['version'] else []
        base = next(iter(finished or earlier), None)
        out['baseline'] = base['version'] if base else None
        if base and rows[0]['enough']:
            now = rows[0]
            drain = 'screen_off_mah_per_h'
            if base[drain] is None or now[drain] is None:
                drain = 'screen_off_pct_per_h'
            out['change'] = {'drain': _change(base[drain], now[drain])}
            out['change'].update({k: _change(base[k], now[k]) for k in (
                'roamly_mah_per_h', 'gps_min_per_h', 'cpu_s_per_h', 'wakelock_min_per_h', 'points_per_h')})
    return out


def flatten(sample):
    """One sample as a flat dict for CSV: columns, then device.*, settings.*,
    app.* and app.health.* keys with dots. Timer pairs become _count / _ms."""
    out = {}
    for k, v in sample.items():
        if k in ('device', 'app', 'settings', 'apps'):
            continue
        out[k] = v.isoformat() if hasattr(v, 'isoformat') else v
    for k, v in (sample.get('device') or {}).items():
        out[f'device.{k}'] = v
    for k, v in (sample.get('settings') or {}).items():
        out[f'settings.{k}'] = v if not isinstance(v, (dict, list)) else json.dumps(v)
    app = sample.get('app') or {}
    for k, v in app.items():
        if k == 'health' and isinstance(v, dict):
            for group, entries in v.items():
                for name, val in (entries or {}).items():
                    if isinstance(val, (list, tuple)):
                        out[f'health.{name}_count'] = val[0] if len(val) > 0 else None
                        out[f'health.{name}_ms'] = val[1] if len(val) > 1 else None
                    else:
                        out[f'health.{name}'] = val
        elif k == 'capture' and isinstance(v, dict):
            for name, val in v.items():
                out[f'capture.{name}'] = val
        else:
            out[f'app.{k}'] = v if not isinstance(v, (dict, list)) else json.dumps(v)
    if sample.get('apps'):    # one column: a column per package would be hundreds
        out['apps'] = json.dumps(sample['apps'], sort_keys=True)
    return out
