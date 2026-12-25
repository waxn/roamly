"""Auto-fill missed fixes along the road, with a speed ramp.

A phone sometimes misses a fix or a few, leaving a hole in a dense drive. This
puts back one point for every fix the phone should have recorded in the gap,
**following the road** between the real fixes either side, and does nothing at
all unless both of those are on a snapped road.

**How many, where, how fast.** The phone's cadence is the median interval of
the fixes around the gap (the gap itself left out), and a gap of ``T`` seconds
gets ``round(T / cadence) - 1`` points at even times. Their speeds ramp in a
straight line from the fix before to the fix after: a 30 s gap at a 10 s
cadence going from 40 to 10 mph gets two points, at 30 and 20 mph. Their
positions follow the same ramp along the routed road, so a slowing car's points
bunch up towards the end. A fix with no speed, or 0 while the track shows the
car moving (a degraded or stale fix), ramps from the speed the track itself
implies (``anchor_speed``). When either fix still has no believable speed, the
points are spaced evenly at the route's average speed instead.

**Inferred only.** The points go to ``InferredLocation`` (an ``EditBatch`` of
kind ``auto``), with their speed. The track on every map draws them in line
with the recorded points (``gapfill_tasks.filled_rows``), but distance, visits,
stats and fog never read them, and the editor can undo them.

**The road gate is the whole safety story.** Both neighbours must come back from
``roads.snap_points`` (which already refuses walks, stills, planes, trains and
anything with no road inside its tight tolerance), a road route must exist
between the snapped positions, and that route must not be a detour. Anything
else is left exactly as recorded.

**Opt-in** (``UserProfile.fill_missed_fixes``, Settings → Road snapping), and
it also needs road snapping on with a usable provider. Turning it on resets the
cursor so the last ``FIRST_SCAN_DAYS`` fill on the next pass.

**Incremental, by Location id** (``UserProfile.gapfill_scan_last_id``), like
``overlap_tasks``. A first scan starts ``FIRST_SCAN_DAYS`` back rather than
rewriting a whole history. A gap that already has an inferred point strictly
inside it is skipped, so re-scanning a chunk is harmless.

Daemon thread from ``apps.ready()``, hourly, per-user advisory lock (namespace
'RAMI').
"""

import logging
import math
import threading
from bisect import bisect_right
from contextlib import contextmanager
from datetime import timedelta

from django.db import close_old_connections, connection
from django.utils import timezone

logger = logging.getLogger(__name__)

SCHEDULER_CHECK_INTERVAL = 3600
_LOCK_NAMESPACE = 0x52414d49       # 'RAMI'

GAP_MIN_S = 15
GAP_MAX_S = 90
MIN_HOP_M = 25              # closer than this and there is nothing to fill
MAX_PLAUSIBLE_MPS = 45      # above any road speed (matches roads._SNAP_MAX_PLAUSIBLE_ROAD_MPS)
MAX_ACCURACY_M = 100
STILL_MPS = 0.5             # a Doppler speed below this beside a gap is read as "none"...
MOVING_MPS = 2.0            # ...when the track itself moved at least this fast
MAX_DETOUR = 1.5            # route length vs the straight line between the anchors
CONTEXT_ROWS = 3            # neighbours snappable() needs on each side
CADENCE_ROWS = 6            # intervals each side the cadence is read from
MIN_CADENCE_GAPS = 1.75     # a gap shorter than this many intervals missed nothing
MAX_FILL = 8                # points in one gap, at most
FIRST_SCAN_DAYS = 30
CHUNK = 5000
MAX_CHUNKS_PER_SWEEP = 20

_scheduler_thread = None


@contextmanager
def _user_lock(user_id):
    if connection.vendor != 'postgresql':
        yield True
        return
    got = False
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [_LOCK_NAMESPACE, user_id])
            got = bool(cur.fetchone()[0])
        yield got
    finally:
        if got:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, %s)", [_LOCK_NAMESPACE, user_id])


def cadence_at(rows, i):
    """The recording interval around the gap ``rows[i]``→``rows[i+1]``, in seconds.

    The median of up to ``CADENCE_ROWS`` intervals each side, the gap left out,
    or ``None`` with nothing around it to read one from: a guessed cadence would
    invent points on a drive that was simply recorded slowly.
    """
    dts = []
    for j in range(max(0, i - CADENCE_ROWS), min(len(rows) - 1, i + 1 + CADENCE_ROWS)):
        if j == i:
            continue
        dt = (rows[j + 1]['timestamp'] - rows[j]['timestamp']).total_seconds()
        if 0 < dt <= GAP_MAX_S:
            dts.append(dt)
    if not dts:
        return None
    dts.sort()
    return max(1.0, dts[len(dts) // 2])


def missed_count(gap_s, cadence_s):
    """How many fixes the phone should have recorded inside a gap (0: none).

    A gap under ``MIN_CADENCE_GAPS`` intervals is the phone's own rhythm, not a
    miss; past that, the nearest whole number of intervals, rounded half down.
    """
    if not cadence_s or gap_s < MIN_CADENCE_GAPS * cadence_s:
        return 0
    return max(1, min(MAX_FILL, math.ceil(gap_s / cadence_s - 0.5) - 1))


class Reasons:
    """What became of each gap, for ``gapfill_diagnose``: a count per outcome
    and the first few gaps of each, as ``(start, end)`` timestamps."""

    SAMPLES = 3

    def __init__(self):
        self.counts = {}
        self.samples = {}

    def note(self, key, a, b):
        self.counts[key] = self.counts.get(key, 0) + 1
        s = self.samples.setdefault(key, [])
        if len(s) < self.SAMPLES:
            s.append((a['timestamp'], b['timestamp']))


def _note(reasons, key, a, b):
    if reasons is not None:
        reasons.note(key, a, b)


def find_candidates(rows, reasons=None):
    """``[(i, n)]``: ``rows[i]``→``rows[i+1]`` looks like ``n`` missed fixes.

    ``rows`` are dicts (``lat``, ``lng``, ``timestamp``) in timestamp order.
    ``reasons`` (a ``Reasons``) records why each gap in range was turned down.
    """
    from . import roads

    out = []
    for i in range(len(rows) - 1):
        a, b = rows[i], rows[i + 1]
        dt = (b['timestamp'] - a['timestamp']).total_seconds()
        if not GAP_MIN_S <= dt <= GAP_MAX_S:
            continue
        cadence = cadence_at(rows, i)
        n = missed_count(dt, cadence)
        if n < 1:
            _note(reasons, 'no cadence around it' if cadence is None
                  else 'not a miss at this cadence', a, b)
            continue
        d = roads._haversine_m(a['lng'], a['lat'], b['lng'], b['lat'])
        if d < MIN_HOP_M:
            _note(reasons, 'hop under 25 m', a, b)
            continue
        if d > MAX_PLAUSIBLE_MPS * dt:
            _note(reasons, 'hop faster than 45 m/s', a, b)
            continue
        out.append((i, n))
    return out


def _good_speed(v):
    return v is not None and 0 <= v <= MAX_PLAUSIBLE_MPS


def anchor_speed(rows, i, j):
    """The speed to ramp from at ``rows[i]``, a fix beside a gap; ``rows[j]`` is
    its neighbour on the side away from the gap (or out of range).

    Its Doppler speed, unless that is missing, or zero while the fix and its
    neighbour show the car moving: a phone that degrades to a network fix reports
    no speed, and a stale fix reports 0 at 40 mph. Then distance over time to the
    neighbour, if that is believable, else the Doppler value as it was.
    """
    a = rows[i]
    v = a.get('speed')
    if v is not None and v >= STILL_MPS:
        return v
    if not 0 <= j < len(rows):
        return v
    from . import roads
    q = rows[j]
    dt = abs((a['timestamp'] - q['timestamp']).total_seconds())
    if not 0 < dt <= GAP_MAX_S:
        return v
    derived = roads._haversine_m(a['lng'], a['lat'], q['lng'], q['lat']) / dt
    if not _good_speed(derived) or (v is not None and derived < MOVING_MPS):
        return v
    return derived


def ramp(va, vb, n, gap_s, length_m):
    """``[(fraction along the route, speed)]`` for ``n`` points at even times.

    Speeds go in a straight line from ``va`` to ``vb``, and each point sits
    where that speed profile would have carried the car, scaled to the route.
    Without two believable speeds, or when the ramp could not have covered the
    route in the time (half or double the distance), the points are spread
    evenly at the route's average speed.
    """
    avg = length_m / gap_s
    if not (_good_speed(va) and _good_speed(vb)) or va + vb <= 0:
        va = vb = avg
    else:
        covered = (va + vb) / 2 * gap_s
        if not 0.5 <= covered / length_m <= 2:
            va = vb = avg
    out = []
    total = va * gap_s + (vb - va) * gap_s / 2
    for k in range(1, n + 1):
        t = gap_s * k / (n + 1)
        s = va * t + (vb - va) * t * t / (2 * gap_s)
        out.append((s / total if total > 0 else k / (n + 1), va + (vb - va) * k / (n + 1)))
    return out


def point_along(route, cum, frac):
    """The point ``frac`` of the way along a polyline, as ``(lng, lat)``.

    ``cum`` is the cumulative length at each vertex.
    """
    total = cum[-1]
    want = total * min(1.0, max(0.0, frac))
    seg = 0
    while seg < len(cum) - 2 and cum[seg + 1] < want:
        seg += 1
    span = cum[seg + 1] - cum[seg]
    f = 0.0 if span <= 0 else (want - cum[seg]) / span
    return (route[seg][0] + (route[seg + 1][0] - route[seg][0]) * f,
            route[seg][1] + (route[seg + 1][1] - route[seg][1]) * f)


def _cumulative(route):
    from . import roads

    cum = [0.0]
    for i in range(len(route) - 1):
        cum.append(cum[-1] + roads._haversine_m(
            route[i][0], route[i][1], route[i + 1][0], route[i + 1][1]))
    return cum


def fill_window(profile, rows, existing_ts, reasons=None):
    """Points ``[(lng, lat, when, speed)]`` for the fillable gaps in ``rows``.

    ``existing_ts`` is a sorted list of timestamps of inferred points already on
    this device; a gap with one strictly inside is skipped. ``reasons`` (a
    ``Reasons``) records what became of every gap; nothing else changes.
    """
    from . import roads

    cands = find_candidates(rows, reasons)
    if not cands:
        return []

    # Snap only the stretch around each candidate, not the whole window: the
    # smoother needs neighbours, but most of a history has no gap to fill.
    snapped = {}
    covered = set()
    for i, _n in cands:
        lo, hi = max(0, i - CONTEXT_ROWS), min(len(rows), i + 2 + CONTEXT_ROWS)
        covered.update(range(lo, hi))
    idxs = sorted(covered)
    # Break into contiguous slices so the Viterbi pass never bridges a skipped hole.
    slices, cur = [], []
    for j in idxs:
        if cur and j != cur[-1] + 1:
            slices.append(cur)
            cur = []
        cur.append(j)
    if cur:
        slices.append(cur)
    journey = {}
    for sl in slices:
        part = [rows[j] for j in sl]
        snapped.update(roads.snap_points(profile, part) or {})
        if reasons is not None:
            journey.update((p['id'], ok) for p, ok in zip(part, roads.snappable(part)))

    out = []
    for i, n in cands:
        a, b = rows[i], rows[i + 1]
        sa, sb = snapped.get(a['id']), snapped.get(b['id'])
        if not sa or not sb:
            # Not on a snapped road: do nothing.
            if reasons is not None:
                _note(reasons, 'not read as a drive' if not (journey.get(a['id'])
                                                            and journey.get(b['id']))
                      else 'no road near a neighbour', a, b)
            continue
        k = bisect_right(existing_ts, a['timestamp'])
        if k < len(existing_ts) and existing_ts[k] < b['timestamp']:
            _note(reasons, 'already filled', a, b)
            continue
        try:
            route = roads.route_between(profile, sa, sb, a.get('transport_mode') or '')
        except roads.RoadProviderError:
            _note(reasons, 'road provider error', a, b)
            return out
        if not route or len(route) < 2:
            _note(reasons, 'no route', a, b)
            continue
        straight = roads._haversine_m(sa[0], sa[1], sb[0], sb[1])
        cum = _cumulative(route)
        length = cum[-1]
        if straight <= 0 or length <= 0 or length > straight * MAX_DETOUR:
            _note(reasons, 'route is a detour', a, b)
            continue
        gap = b['timestamp'] - a['timestamp']
        gap_s = gap.total_seconds()
        if length > MAX_PLAUSIBLE_MPS * gap_s:
            _note(reasons, 'route too long for the time', a, b)
            continue
        _note(reasons, 'filled', a, b)
        va, vb = anchor_speed(rows, i, i - 1), anchor_speed(rows, i + 1, i + 2)
        for k, (frac, speed) in enumerate(ramp(va, vb, n, gap_s, length), 1):
            lng, lat = point_along(route, cum, frac)
            out.append((lng, lat, a['timestamp'] + gap * k / (n + 1), round(speed, 2)))
    return out


def filled_rows(device_ids, start=None, end=None, bbox=None):
    """Auto-filled points to draw in line with the recorded track.

    Dicts with ``id`` (negative, so it can never collide with a Location id),
    ``device_id``, ``latitude``, ``longitude``, ``timestamp``, ``speed`` and
    ``filled: True``, in timestamp order. Only ``auto`` batches still in
    effect, and only for owners with ``fill_missed_fixes`` on: an editor-made
    point stays on the map's own generated-points layer.
    ``bbox`` is ``(min_lng, min_lat, max_lng, max_lat)``.
    """
    from .models import InferredLocation

    qs = InferredLocation.objects.filter(device_id__in=list(device_ids), batch__kind='auto',
                                         batch__undone=False,
                                         device__user__profile__fill_missed_fixes=True)
    if start is not None:
        qs = qs.filter(timestamp__gte=start)
    if end is not None:
        qs = qs.filter(timestamp__lte=end)
    if bbox:
        qs = qs.filter(longitude__gte=bbox[0], latitude__gte=bbox[1],
                       longitude__lte=bbox[2], latitude__lte=bbox[3])
    return [{**r, 'id': -r['id'], 'filled': True}
            for r in qs.order_by('timestamp', 'id').values(
                'id', 'device_id', 'latitude', 'longitude', 'timestamp', 'speed')]


def _initial_cursor():
    from .models import Location
    cutoff = timezone.now() - timedelta(days=FIRST_SCAN_DAYS)
    last = (Location.objects.filter(timestamp__lt=cutoff).order_by('-id')
            .values_list('id', flat=True).first())
    return last or 0


def device_rows(device_id, start, end):
    """``(rows, dropped)``: one device's fixes in ``[start, end]`` as ``fill_window``
    reads them, and how many were left out as suspect or too inaccurate."""
    from .models import Location

    qs = (Location.objects.filter(device_id=device_id, timestamp__gte=start, timestamp__lte=end)
          .order_by('timestamp', 'id')
          .values('id', 'latitude', 'longitude', 'accuracy', 'speed', 'flag',
                  'transport_mode', 'timestamp'))
    rows, dropped = [], 0
    for r in qs:
        if r['flag'] == 'suspect' or (r['accuracy'] is not None
                                      and r['accuracy'] > MAX_ACCURACY_M):
            dropped += 1
            continue
        rows.append({'id': r['id'], 'lat': r['latitude'], 'lng': r['longitude'],
                     'accuracy': r['accuracy'], 'speed': r['speed'],
                     'transport_mode': r['transport_mode'], 'timestamp': r['timestamp']})
    return rows, dropped


def existing_fill_times(device_id, start, end):
    """Sorted timestamps of inferred points in effect on a device in ``[start, end]``."""
    from .models import InferredLocation

    return sorted(InferredLocation.objects
                  .filter(device_id=device_id, batch__undone=False,
                          timestamp__gte=start, timestamp__lte=end)
                  .values_list('timestamp', flat=True))


def scan_user(user_id):
    """Fill missed single fixes among a user's new points. Returns points added."""
    from django.db.models import Max
    from . import editor_tasks
    from .models import Device, Location, UserProfile

    profile = UserProfile.objects.filter(user_id=user_id).select_related('user').first()
    if profile is None:
        return 0
    devices = {d.id: d for d in Device.objects.filter(user_id=user_id)}
    if not devices:
        return 0
    hi = Location.objects.filter(device_id__in=devices).aggregate(m=Max('id'))['m']
    cursor = profile.gapfill_scan_last_id
    if cursor is None:
        cursor = _initial_cursor()
    if hi is None or hi <= cursor:
        return 0
    if (not profile.fill_missed_fixes or not profile.snap_to_roads
            or not profile.road_provider_resolved):
        # Off, or nothing to snap with. Leave the cursor so enabling it later
        # fills recent gaps rather than skipping everything seen meanwhile.
        return 0

    total = 0
    chunks = 0
    while cursor < hi and chunks < MAX_CHUNKS_PER_SWEEP:
        chunks += 1
        ids = list(Location.objects.filter(device_id__in=devices, id__gt=cursor, id__lte=hi)
                   .order_by('id').values_list('id', 'device_id', 'timestamp')[:CHUNK])
        if not ids:
            break
        span = {}
        for _id, dev, ts in ids:
            s = span.setdefault(dev, [ts, ts])
            s[0] = min(s[0], ts)
            s[1] = max(s[1], ts)
        win = timedelta(seconds=GAP_MAX_S + 60)
        for dev, (t0, t1) in span.items():
            rows, _dropped = device_rows(dev, t0 - win, t1 + win)
            if len(rows) < 2:
                continue
            existing = existing_fill_times(dev, t0 - win, t1 + win)
            pts = fill_window(profile, rows, existing)
            if pts:
                editor_tasks.create_batch(profile.user, devices[dev], 'auto', pts,
                                          target='inferred', note='Auto-filled missed fixes')
                total += len(pts)
        cursor = ids[-1][0]
        UserProfile.objects.filter(pk=profile.pk).update(gapfill_scan_last_id=cursor)
    if total:
        from .views import _bust_user_cache
        _bust_user_cache(user_id)
        logger.info("Auto-filled %d missed fix(es) for user %s", total, user_id)
    return total


def _scheduler_loop():
    from .models import Device
    from .scheduler_utils import wait_for_app_registry, idle_sleep
    wait_for_app_registry()
    idle_sleep(150)
    while True:
        try:
            close_old_connections()
            user_ids = list(Device.objects.order_by().values_list('user_id', flat=True)
                            .distinct())
            for uid in user_ids:
                try:
                    with _user_lock(uid) as got:
                        if got:
                            scan_user(uid)
                except Exception:
                    logger.exception("Gap fill failed for user %s", uid)
        except Exception:
            logger.exception("Gap fill scheduler error")
        finally:
            close_old_connections()
        idle_sleep(SCHEDULER_CHECK_INTERVAL)


def start_gapfill_scheduler():
    global _scheduler_thread
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return
    _scheduler_thread = threading.Thread(target=_scheduler_loop, daemon=True)
    _scheduler_thread.start()
    logger.info("Gap fill scheduler started")
