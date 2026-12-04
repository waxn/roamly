"""Nightly all-time map precompute: wide-range map views without full-history scans.

Two stored forms of the whole location history, both derived (not backed up):

* ``HeatmapCell`` — per device, the ~110m cells (``_FOG_CELLS_PER_DEG``) with a
  point count: the stored form of ``views._visited_cells``, which the All-time
  overview and the fog of war read.
* ``TrackChunk`` — per device per UTC month, the points ``track_api``'s thinning
  filter keeps, so a year or all-time track is a handful of row reads.

Both cover every Location with ``id <= MapPrecomputeState.watermark_id``; the
read paths merge anything newer from a small live query ("the live tail"), so a
view is current without waiting for the night.

**The watermark is a Location id, not a timestamp.** A phone that was offline
uploads hours of queued points with old timestamps, so "since the last run" has
to mean "received since", and ids are the cheap, indexed way to say that. The
cutoff for a run is the highest id among rows received more than
``COMMIT_SAFETY`` ago, so an upload still in flight (gunicorn's timeout is 120 s)
can't commit *below* the cutoff after this run has passed it.

**Late commits are re-checked.** A long transaction (a restore runs in one) can
still commit rows below the watermark after a run. Each run therefore re-checks
what was already aggregated: the heatmap's total count against the source, and
each track month's raw count against the source. A mismatch rebuilds exactly
what is off (the heatmap, or the months whose counts differ).

**Edits and deletes** of already-aggregated rows are recorded by a PostgreSQL
trigger into ``MapDirtyPoint`` (migration 0124), with -1 for the old row and +1
for the new one. The run applies those to the cell counts and re-thins the
months they fall in. A full rebuild every ``FULL_REBUILD_DAYS`` bounds any drift.

**The track is appended, not rebuilt.** New points after a device's last chunk
are thinned from the stored filter state and appended; only months that gained
points *before* that (a backfill), or were edited, are re-thinned from source.

PostgreSQL only: on SQLite every function here is a no-op and the map keeps its
live path.
"""

import gzip
import json
import logging
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.db import connection
from django.db.models import Count, F, IntegerField, Max, Sum
from django.db.models.functions import Cast, Round
from django.utils import timezone

from .track_thin import thin_points

logger = logging.getLogger(__name__)

VERSION = 1
CELLS_PER_DEG = 1000            # must match views._FOG_CELLS_PER_DEG
COMMIT_SAFETY = timedelta(minutes=5)
FULL_REBUILD_DAYS = 7
WIDE_RANGE_DAYS = 31            # track_api uses the chunks for ranges longer than this


def enabled():
    return connection.vendor == 'postgresql'


# ── helpers ───────────────────────────────────────────────────────────────────

def _month_of(dt):
    dt = dt.astimezone(dt_timezone.utc)
    return date(dt.year, dt.month, 1)


def _month_bounds(month):
    start = datetime(month.year, month.month, 1, tzinfo=dt_timezone.utc)
    nxt = datetime(month.year + (month.month == 12), month.month % 12 + 1, 1, tzinfo=dt_timezone.utc)
    return start, nxt


def _encode(points):
    rows = [[p['id'], p['c'][0], p['c'][1], p['ts'], p.get('speed')] for p in points]
    return gzip.compress(json.dumps(rows, separators=(',', ':')).encode(), compresslevel=6)


def _decode(payload):
    if not payload:
        return []
    rows = json.loads(gzip.decompress(bytes(payload)))
    return [{'id': r[0], 'c': [r[1], r[2]], 'ts': r[3], 'speed': r[4]} for r in rows]


def _jf(value):
    if isinstance(value, float) and (value != value or value in (float('inf'), float('-inf'))):
        return None
    return value


def _point(row):
    """A Location ``values()`` row in the thinning filter's shape."""
    return {
        'c': [_jf(row['longitude']), _jf(row['latitude'])],
        'ts': int(row['timestamp'].timestamp()),
        'id': row['id'],
        'speed': _jf(row['speed']),
        '_us': int(row['timestamp'].timestamp() * 1_000_000),
    }


_POINT_FIELDS = ('id', 'latitude', 'longitude', 'timestamp', 'speed')


def _cell_exprs():
    return dict(
        gy=Cast(Round(F('latitude') * CELLS_PER_DEG), IntegerField()),
        gx=Cast(Round(F('longitude') * CELLS_PER_DEG), IntegerField()),
    )


def _heatmap_source(user_id):
    """Location rows that count toward the heatmap — the same exclusions as the
    unfiltered ``views._visited_cells`` (no flight import, no `plane` label)."""
    from .models import Location
    from .flight_points import exclude_flight_import
    return exclude_flight_import(Location.objects.filter(device__user_id=user_id), flown=True)


def _cutoff_id():
    """Highest Location id received more than COMMIT_SAFETY ago (0 if none).
    Walks the primary key backwards past the last few minutes' rows only."""
    from .models import Location
    t = timezone.now() - COMMIT_SAFETY
    return (Location.objects.filter(created_at__lt=t).order_by('-id')
            .values_list('id', flat=True).first()) or 0


# ── heatmap ───────────────────────────────────────────────────────────────────

_UPSERT_CELLS = """
INSERT INTO tracker_heatmapcell (user_id, device_id, gy, gx, n)
SELECT %s, device_id, gy, gx, n FROM unnest(%s::bigint[], %s::int[], %s::int[], %s::int[])
    AS t(device_id, gy, gx, n)
ON CONFLICT (user_id, device_id, gy, gx) DO UPDATE SET n = tracker_heatmapcell.n + EXCLUDED.n
"""


def _apply_cell_deltas(user_id, deltas):
    """Add ``{(device_id, gy, gx): delta}`` to the stored counts, dropping cells
    that reach zero."""
    deltas = {k: v for k, v in deltas.items() if v}
    if not deltas:
        return
    from .models import HeatmapCell
    keys = list(deltas)
    with connection.cursor() as cur:
        for i in range(0, len(keys), 5000):
            part = keys[i:i + 5000]
            cur.execute(_UPSERT_CELLS, [
                user_id,
                [k[0] for k in part], [k[1] for k in part], [k[2] for k in part],
                [deltas[k] for k in part],
            ])
    HeatmapCell.objects.filter(user_id=user_id, n__lte=0).delete()


def _rebuild_heatmap(user_id, cutoff):
    from .models import HeatmapCell
    HeatmapCell.objects.filter(user_id=user_id).delete()
    rows = (_heatmap_source(user_id).filter(id__lte=cutoff).annotate(**_cell_exprs())
            .order_by().values_list('device_id', 'gy', 'gx').annotate(n=Count('id')))
    batch = []
    for device_id, gy, gx, n in rows.iterator(chunk_size=10000):
        if gy is None or gx is None:
            continue
        batch.append(HeatmapCell(user_id=user_id, device_id=device_id, gy=gy, gx=gx, n=n))
        if len(batch) >= 5000:
            HeatmapCell.objects.bulk_create(batch)
            batch = []
    if batch:
        HeatmapCell.objects.bulk_create(batch)


def _heatmap_incremental(user_id, prev_wm, cutoff, dirty_qs):
    from .models import HeatmapCell
    from .flight_points import FLIGHT_KML_DEVICE
    deltas = {}
    # New rows since the last run, counted exactly once (the range moves on).
    new = (_heatmap_source(user_id).filter(id__gt=prev_wm, id__lte=cutoff).annotate(**_cell_exprs())
           .order_by().values_list('device_id', 'gy', 'gx').annotate(n=Count('id')))
    for device_id, gy, gx, n in new.iterator(chunk_size=10000):
        if gy is not None and gx is not None:
            deltas[(device_id, gy, gx)] = deltas.get((device_id, gy, gx), 0) + n
    # Edits/deletes/old-id inserts of rows already counted: -1 old, +1 new.
    from .models import Device
    flight_ids = set(Device.objects.filter(user_id=user_id, device_id=FLIGHT_KML_DEVICE)
                     .values_list('id', flat=True))
    d_rows = (dirty_qs.filter(plane=False).exclude(device_id__in=flight_ids)
              .annotate(**_cell_exprs()).order_by()
              .values_list('device_id', 'gy', 'gx').annotate(s=Sum('sign')))
    for device_id, gy, gx, s in d_rows:
        if gy is not None and gx is not None and s:
            deltas[(device_id, gy, gx)] = deltas.get((device_id, gy, gx), 0) + s
    # A dirty row may name a device deleted since: its cells went with it.
    live_devices = set(Device.objects.filter(user_id=user_id).values_list('id', flat=True))
    deltas = {k: v for k, v in deltas.items() if k[0] in live_devices}
    _apply_cell_deltas(user_id, deltas)

    # Re-check what is already aggregated: a commit that landed below the
    # watermark after an earlier run passed it shows up as a count mismatch.
    stored = HeatmapCell.objects.filter(user_id=user_id).aggregate(t=Sum('n'))['t'] or 0
    actual = (_heatmap_source(user_id).filter(id__lte=cutoff)
              .exclude(latitude__isnull=True).exclude(longitude__isnull=True).count())
    if stored != actual:
        logger.info("map precompute: heatmap for user %s off by %s, rebuilding", user_id, actual - stored)
        _rebuild_heatmap(user_id, cutoff)


# ── track chunks ──────────────────────────────────────────────────────────────

def _device_rows(device_id, cutoff, start=None, end=None, after_us=None):
    from .models import Location
    qs = Location.objects.filter(device_id=device_id, id__lte=cutoff,
                                 latitude__isnull=False, longitude__isnull=False)
    if start is not None:
        qs = qs.filter(timestamp__gte=start)
    if end is not None:
        qs = qs.filter(timestamp__lt=end)
    if after_us is not None:
        qs = qs.filter(timestamp__gt=datetime.fromtimestamp(after_us / 1_000_000, tz=dt_timezone.utc))
    return qs.order_by('timestamp').values(*_POINT_FIELDS)


def _state_with_us(state, last):
    if state is not None and last is not None:
        state = dict(state)
        state['prev_us'] = last['_us']
    return state


def _write_chunk(user_id, device_id, month, kept, raw_count, state, last):
    from .models import TrackChunk
    TrackChunk.objects.update_or_create(
        device_id=device_id, month=month,
        defaults=dict(
            user_id=user_id, payload=_encode(kept), point_count=raw_count,
            kept_count=len(kept), tail_state=_state_with_us(state, last) or {},
            last_point=[last['id'], last['c'][0], last['c'][1], last['ts'], last.get('speed')] if last else [],
        ))


def _thin_month(user_id, device_id, month, cutoff, state_in):
    """Re-thin one month from source, starting from ``state_in`` (the previous
    month's tail state, or None for the device's first month)."""
    from .models import TrackChunk
    start, end = _month_bounds(month)
    pts = [_point(r) for r in _device_rows(device_id, cutoff, start, end).iterator(chunk_size=5000)]
    if not pts:
        TrackChunk.objects.filter(device_id=device_id, month=month).delete()
        return state_in
    kept, state = thin_points(pts, _strip(state_in))
    _write_chunk(user_id, device_id, month, kept, len(pts), state, pts[-1])
    return _state_with_us(state, pts[-1])


def _rebuild_device(user_id, device_id, cutoff):
    from .models import TrackChunk
    TrackChunk.objects.filter(device_id=device_id).delete()
    state = None
    month = None
    pts = []
    for r in _device_rows(device_id, cutoff).iterator(chunk_size=5000):
        p = _point(r)
        m = _month_of(r['timestamp'])
        if month is not None and m != month:
            kept, state = thin_points(pts, state)
            _write_chunk(user_id, device_id, month, kept, len(pts), state, pts[-1])
            pts = []
        month = m
        pts.append(p)
    if pts:
        kept, state = thin_points(pts, state)
        _write_chunk(user_id, device_id, month, kept, len(pts), state, pts[-1])


def _previous_state(device_id, month):
    from .models import TrackChunk
    prev = (TrackChunk.objects.filter(device_id=device_id, month__lt=month)
            .order_by('-month').values_list('tail_state', flat=True).first())
    return prev or None


def _strip(state):
    return {k: v for k, v in state.items() if k != 'prev_us'} if state else None


def _append_device(user_id, device_id, cutoff):
    """Append the points after the device's last chunk, thinned from its stored
    filter state; a new month opens a new chunk. Returns False if there is no
    chunk to append to (the caller then builds the device from scratch)."""
    from .models import TrackChunk
    last = TrackChunk.objects.filter(device_id=device_id).order_by('-month').first()
    if last is None or not last.tail_state.get('prev_us'):
        return False
    cur = {'month': last.month, 'kept': None, 'raw': last.point_count,
           'state': last.tail_state, 'pending': [], 'last_pt': None}

    def flush():
        if not cur['pending']:
            return
        if cur['kept'] is None:
            cur['kept'] = _decode(last.payload) if cur['month'] == last.month else []
        k, st = thin_points(cur['pending'], _strip(cur['state']))
        cur['kept'] += k
        cur['raw'] += len(cur['pending'])
        cur['last_pt'] = cur['pending'][-1]
        cur['state'] = _state_with_us(st, cur['last_pt'])
        _write_chunk(user_id, device_id, cur['month'], cur['kept'], cur['raw'],
                     cur['state'], cur['last_pt'])
        cur['pending'] = []

    for r in _device_rows(device_id, cutoff, after_us=last.tail_state['prev_us']).iterator(chunk_size=5000):
        m = _month_of(r['timestamp'])
        if m != cur['month']:
            flush()
            cur.update(month=m, kept=[], raw=0, last_pt=None)
        cur['pending'].append(_point(r))
    flush()
    return True


def _recount_months(device_id, cutoff):
    """{month: raw count} from source, for the self-heal check."""
    from .models import Location
    from django.db.models.functions import TruncMonth
    rows = (Location.objects.filter(device_id=device_id, id__lte=cutoff,
                                    latitude__isnull=False, longitude__isnull=False)
            .annotate(m=TruncMonth('timestamp', tzinfo=dt_timezone.utc))
            .order_by().values_list('m').annotate(n=Count('id')))
    return {(m.date() if isinstance(m, datetime) else m).replace(day=1): n for m, n in rows}


def _tracks_incremental(user_id, prev_wm, cutoff, dirty_qs):
    from .models import Device, Location, TrackChunk
    devices = set(Device.objects.filter(user_id=user_id).values_list('id', flat=True))

    # Months a dirty row (edit/delete/old-id insert) falls in: re-thin from source.
    rethink = {}
    for device_id, ts in dirty_qs.values_list('device_id', 'timestamp'):
        if device_id in devices:
            rethink.setdefault(device_id, set()).add(_month_of(ts))

    # New rows: append after each device's last chunk; any dated before its
    # end is a backfill, whose month is re-thinned instead.
    new = (Location.objects.filter(device__user_id=user_id, id__gt=prev_wm, id__lte=cutoff)
           .order_by().values_list('device_id', flat=True).distinct())
    touched = set(new) | set(rethink)
    tails = {d: s for d, s in TrackChunk.objects.filter(device_id__in=touched)
             .order_by('device_id', 'month').values_list('device_id', 'tail_state')}
    for device_id in touched:
        if device_id not in devices:
            continue
        tail = tails.get(device_id)
        if not tail or not tail.get('prev_us'):
            _rebuild_device(user_id, device_id, cutoff)
            continue
        prev_dt = datetime.fromtimestamp(tail['prev_us'] / 1_000_000, tz=dt_timezone.utc)
        for ts in (Location.objects.filter(device_id=device_id, id__gt=prev_wm, id__lte=cutoff,
                                           timestamp__lte=prev_dt)
                   .values_list('timestamp', flat=True)):
            rethink.setdefault(device_id, set()).add(_month_of(ts))

    # Re-check counts of everything already aggregated, per device: a late
    # commit below the watermark makes a month's raw count disagree.
    for device_id in devices:
        stored = dict(TrackChunk.objects.filter(device_id=device_id).values_list('month', 'point_count'))
        if not stored:
            continue
        total = sum(stored.values())
        actual = Location.objects.filter(device_id=device_id, id__lte=cutoff,
                                         latitude__isnull=False, longitude__isnull=False).count()
        new_count = Location.objects.filter(device_id=device_id, id__gt=prev_wm, id__lte=cutoff,
                                            latitude__isnull=False, longitude__isnull=False).count()
        if actual != total + new_count:
            for m, n in _recount_months(device_id, cutoff).items():
                if stored.get(m) != n and m in stored:
                    rethink.setdefault(device_id, set()).add(m)

    for device_id, months in rethink.items():
        last_month = (TrackChunk.objects.filter(device_id=device_id)
                      .order_by('-month').values_list('month', flat=True).first())
        for m in sorted(months):
            if last_month is not None and m > last_month:
                continue   # after the last chunk: the append below covers it
            _thin_month(user_id, device_id, m, cutoff, _previous_state(device_id, m))

    for device_id in touched:
        if device_id in devices:
            if not _append_device(user_id, device_id, cutoff):
                _rebuild_device(user_id, device_id, cutoff)


# ── entry point ───────────────────────────────────────────────────────────────

def run(user_id, full=False):
    """Bring one user's heatmap cells and track chunks up to date. Called at the
    end of the nightly ``compute_snapshot`` (already per-user single-flighted)
    and by the ``precompute_map`` command."""
    if not enabled():
        return
    from .models import Device, MapDirtyPoint, MapPrecomputeState
    state, _ = MapPrecomputeState.objects.get_or_create(user_id=user_id)
    now = timezone.now()
    cutoff = max(_cutoff_id(), state.watermark_id)
    prev_wm = state.watermark_id
    full = (full or state.version != VERSION or prev_wm == 0 or state.last_full_at is None
            or state.last_full_at < now - timedelta(days=FULL_REBUILD_DAYS))

    # Raise the watermark first, so the dirty trigger starts covering the rows
    # this run is about to aggregate; dirty rows written from here on are left
    # for the next run.
    MapPrecomputeState.objects.filter(pk=state.pk).update(
        watermark_id=cutoff, status='running', error='')
    max_dirty = (MapDirtyPoint.objects.filter(user_id=user_id)
                 .aggregate(m=Max('id'))['m']) or 0
    dirty_qs = MapDirtyPoint.objects.filter(user_id=user_id, id__lte=max_dirty)
    try:
        if full:
            _rebuild_heatmap(user_id, cutoff)
            for device_id in Device.objects.filter(user_id=user_id).values_list('id', flat=True):
                _rebuild_device(user_id, device_id, cutoff)
        else:
            _heatmap_incremental(user_id, prev_wm, cutoff, dirty_qs)
            _tracks_incremental(user_id, prev_wm, cutoff, dirty_qs)
        dirty_qs.delete()
        update = dict(status='done', version=VERSION, computed_at=timezone.now(),
                      last_mode='full' if full else 'incremental')
        if full:
            update['last_full_at'] = now
        MapPrecomputeState.objects.filter(pk=state.pk).update(**update)
    except Exception as e:
        logger.exception("map precompute failed for user %s", user_id)
        # Next run starts over from scratch rather than trusting a half-applied delta.
        MapPrecomputeState.objects.filter(pk=state.pk).update(
            status='error', error=str(e)[:500], last_full_at=None)
        return

    _after_run(user_id)


def _after_run(user_id):
    """Drop the cached unfiltered cell list and pre-render the All-time tiles
    around the busiest cells, so the first map view after the night is a hit."""
    from django.core.cache import cache
    try:
        from .views import _visited_cells, _kick_tile_warmup, _slow_gen
        from django.contrib.auth.models import User
        cache.delete(f"visited_cells:{user_id}:all:")
        user = User.objects.get(id=user_id)
        data = _visited_cells(user)
        if data['cells']:
            _kick_tile_warmup(user_id, data['cells'], None, _slow_gen(user_id))
    except Exception:
        logger.exception("map precompute: tile warm-up failed for user %s", user_id)


# ── read paths ────────────────────────────────────────────────────────────────

def _ready_state(user_id):
    if not enabled():
        return None
    from .models import MapPrecomputeState
    st = (MapPrecomputeState.objects.filter(user_id=user_id, version=VERSION, watermark_id__gt=0)
          .exclude(last_full_at__isnull=True).values('watermark_id').first())
    return st


def read_cells(user, device_id=None):
    """The unfiltered ``_visited_cells`` from the stored cells plus the live
    tail, or None when the precompute hasn't run for this user yet."""
    st = _ready_state(user.id)
    if st is None:
        return None
    from .models import HeatmapCell
    wm = st['watermark_id']
    qs = HeatmapCell.objects.filter(user=user)
    tail = _heatmap_source(user.id).filter(id__gt=wm)
    if device_id:
        qs = qs.filter(device__device_id=device_id)
        tail = tail.filter(device__device_id=device_id)
    counts = {}
    for gy, gx, n in qs.order_by().values_list('gy', 'gx').annotate(t=Sum('n')).iterator(chunk_size=10000):
        counts[(gy, gx)] = n
    for gy, gx, n in (tail.annotate(**_cell_exprs()).order_by()
                      .values_list('gy', 'gx').annotate(n=Count('id'))):
        if gy is not None and gx is not None:
            counts[(gy, gx)] = counts.get((gy, gx), 0) + n
    cells = []
    min_y = min_x = max_y = max_x = None
    for (gy, gx), n in counts.items():
        cells.extend((gy, gx, n))
        if min_y is None:
            min_y = max_y = gy
            min_x = max_x = gx
        else:
            min_y = min(min_y, gy); max_y = max(max_y, gy)
            min_x = min(min_x, gx); max_x = max(max_x, gx)
    bounds = None
    if min_y is not None:
        d = CELLS_PER_DEG
        bounds = [[min_x / d, min_y / d], [max_x / d, max_y / d]]
    return {'cells': cells, 'bounds': bounds}


def read_track(user, start, end, device_id, max_points, stable_thin):
    """``track_api``'s device list for a wide range from the stored month
    chunks plus the live tail, or None when the precompute isn't ready.

    ``start``/``end`` are aware datetimes or None (open). Response shape is the
    same as the live path's."""
    st = _ready_state(user.id)
    if st is None:
        return None
    from .models import Device, Location, TrackChunk
    wm = st['watermark_id']
    devices = Device.objects.filter(user=user)
    if device_id:
        devices = devices.filter(device_id=device_id)
    s_ts = int(start.timestamp()) if start else None
    e_ts = int(end.timestamp()) if end else None

    def in_range(p):
        return (s_ts is None or p['ts'] >= s_ts) and (e_ts is None or p['ts'] <= e_ts)

    result = []
    for dev in devices.order_by('id'):
        chunks = TrackChunk.objects.filter(device=dev)
        if start:
            chunks = chunks.filter(month__gte=_month_of(start))
        if end:
            chunks = chunks.filter(month__lte=_month_of(end))
        kept = []
        total = 0
        last_state = None
        for ch in chunks.order_by('month'):
            m_start, m_end = _month_bounds(ch.month)
            whole = (start is None or start <= m_start) and (end is None or end >= m_end)
            pts = _decode(ch.payload)
            if whole:
                kept += pts
                total += ch.point_count
            else:
                kept += [p for p in pts if in_range(p)]
                qs = Location.objects.filter(device=dev, id__lte=wm, latitude__isnull=False,
                                             longitude__isnull=False,
                                             timestamp__gte=max(m_start, start) if start else m_start,
                                             timestamp__lt=m_end)
                if end:
                    qs = qs.filter(timestamp__lte=end)
                total += qs.count()
            last_state = ch.tail_state

        # Live tail: everything received since the last run.
        tail_qs = Location.objects.filter(device=dev, id__gt=wm, latitude__isnull=False,
                                          longitude__isnull=False)
        if start:
            tail_qs = tail_qs.filter(timestamp__gte=start)
        if end:
            tail_qs = tail_qs.filter(timestamp__lte=end)
        tail = [_point(r) for r in tail_qs.order_by('timestamp').values(*_POINT_FIELDS)]
        if tail:
            total += len(tail)
            if last_state and last_state.get('prev_us') and tail[0]['_us'] > last_state['prev_us']:
                k, _ = thin_points(tail, _strip(last_state))
                kept += k
            else:
                k, _ = thin_points(tail)
                kept = sorted(kept + k, key=lambda p: p['ts'])
        if total == 0:
            continue

        # The line ends at the latest fix in range, as on the live path.
        last_qs = Location.objects.filter(device=dev, latitude__isnull=False, longitude__isnull=False)
        if start:
            last_qs = last_qs.filter(timestamp__gte=start)
        if end:
            last_qs = last_qs.filter(timestamp__lte=end)
        last_row = last_qs.order_by('-timestamp').values(*_POINT_FIELDS).first()
        last_pt = _point(last_row) if last_row else None
        if last_pt and (not kept or kept[-1]['id'] != last_pt['id']):
            kept.append(last_pt)

        if len(kept) > max_points:
            final = kept[-1]
            kept = stable_thin(kept, max_points)
            if kept[-1] is not final:
                kept.append(final)

        # Labels come fresh from the rows: geocoding and the quality scan
        # update them after the chunk was written.
        meta = {r['id']: r for r in Location.objects.filter(id__in=[p['id'] for p in kept])
                .values('id', 'city', 'state', 'country', 'flag')}
        points = []
        for p in kept:
            m = meta.get(p['id'])
            if m is None:
                continue   # deleted since the chunk was written
            points.append({'c': p['c'], 'ts': p['ts'], 'id': p['id'], 'speed': p['speed'],
                           'city': m['city'], 'state': m['state'], 'country': m['country'],
                           'flag': m['flag']})
        result.append({
            'id': dev.device_id,
            'name': dev.name or dev.device_id,
            'total': total,
            'hidden': max(0, total - len(points)),
            'points': points,
        })
    return result


def is_wide_range(start, end, all_time, hours):
    if all_time:
        return True
    if hours is not None:
        return hours > WIDE_RANGE_DAYS * 24
    if start and end:
        return (end - start) > timedelta(days=WIDE_RANGE_DAYS)
    return False


def precompute_all(full=False, stdout=None):
    from django.contrib.auth.models import User
    from .models import Location
    ids = (Location.objects.order_by().values_list('device__user_id', flat=True).distinct())
    for uid in User.objects.filter(id__in=ids).values_list('id', flat=True):
        run(uid, full=full)
        if stdout:
            stdout.write(f"user {uid}: done")
