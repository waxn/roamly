"""The map track's anchor/movement thinning filter, shared by ``track_api`` and
the nightly all-time precompute (``map_precompute``).

Movement is measured as displacement from the last KEPT point (the anchor),
not from the immediately previous point. That separates a slow walk (which
keeps drifting away from the anchor) from stationary GPS jitter (which orbits
it), so the threshold can be small enough to preserve a stroll without
re-densifying a place you just sat still in.

``thin_points`` is resumable: it returns the filter's state after the last
point, and given that state back it continues exactly where it stopped, so the
precompute can thin one month at a time (or append a day) and get the same
points a single whole-range pass would have kept.
"""

import math

STATIONARY_MIN_INTERVAL_S = 600
MOVEMENT_DISTANCE_M = 20
MOVEMENT_SPEED_MPS = 1.1
STATIONARY_GAP_FORCE_KEEP_S = 1800


def _haversine_m(lat1, lon1, lat2, lon2):
    """Same formula and radius as ``views._haversine_km``, in metres, so the
    shared filter keeps exactly the points the inline one did."""
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)) * 1000


def _slim(p):
    """The fields the filter's state needs to carry between runs."""
    return {'c': p['c'], 'ts': p['ts'], 'id': p.get('id'), 'speed': p.get('speed')}


def thin_points(pts, state=None):
    """Thin a timestamp-ordered list of points (dicts with ``c`` [lon, lat],
    ``ts`` epoch seconds and optional ``speed``).

    Without ``state`` the first point is always kept (the original behaviour).
    With a ``state`` from an earlier call the filter continues from it.

    Returns ``(kept, state)``. The final point is *not* force-appended here:
    callers that draw a line ending at the latest fix add it themselves, since
    a resumed run has no "last" point yet.
    """
    if not pts:
        return [], state
    kept = []
    if state is None:
        kept.append(pts[0])
        anchor = pts[0]
        last_kept_ts = pts[0]['ts']
        prev = pts[0]
        start = 1
    else:
        anchor = state['anchor']
        last_kept_ts = state['last_kept_ts']
        prev = state['prev']
        start = 0

    for i in range(start, len(pts)):
        cur = pts[i]
        dt = max(0, cur['ts'] - prev['ts'])
        # Net displacement from the anchor decides "did I actually go
        # somewhere"; the step distance from the previous point only feeds
        # the speed fallback.
        dist_anchor_m = _haversine_m(anchor['c'][1], anchor['c'][0], cur['c'][1], cur['c'][0])
        step_m = _haversine_m(prev['c'][1], prev['c'][0], cur['c'][1], cur['c'][0])

        # The phone floors slow-walk speed to 0, so a stored 0 means
        # "unknown", not "stationary" — fall back to the computed speed in
        # that case so a stroll isn't mistaken for sitting still.
        speed_mps = cur.get('speed')
        if (speed_mps is None or speed_mps == 0) and dt > 0:
            speed_mps = step_m / dt

        is_moving = (
            dist_anchor_m >= MOVEMENT_DISTANCE_M
            or (speed_mps is not None and speed_mps >= MOVEMENT_SPEED_MPS)
        )
        if is_moving or (
            cur['ts'] - last_kept_ts >= STATIONARY_MIN_INTERVAL_S
            or dt >= STATIONARY_GAP_FORCE_KEEP_S
        ):
            kept.append(cur)
            anchor = cur
            last_kept_ts = cur['ts']
        prev = cur

    return kept, {'anchor': _slim(anchor), 'last_kept_ts': last_kept_ts, 'prev': _slim(prev)}
