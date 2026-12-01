"""Was this journey on a boat? Water lookups and the verdict.

``water_fraction`` asks PostGIS whether a handful of a journey's fixes were on
the water; ``boat_decision`` turns that, the speed profile and the road share into
a yes or no. The decision and the coastline geometry are plain Python, so they are
tested without a database.

How a point is judged (``WaterFeature``, see water_download_tasks.py):

1. within 150 m of a **ferry** line: on the water (the deck of a ferry, whatever
   the terminals look like);
2. inside a **water** area and at least 30 m from its edge: on the water. A walker
   on a shore path or a pier sits inside the polygon's margin, so the margin is
   what keeps the lakeside promenade out;
3. otherwise the nearest **coastline** within 30 km decides, by side: OSM draws the
   coast with land on the left, so a point on the right is at sea. Within 30 m of
   the line is the shore, which is land;
4. otherwise, in a cell that has been downloaded, land; in one that has not,
   **unknown**. Missing data is never "not water" (it would be "boat" only by
   accident) and never "water"; it just does not vote.

What keeps the neighbours out of the boat label:

* **bridges** — a road bridge is a road, so the road share is high and vetoes it;
  a rail or tram bridge does not carry the journey, since a train's journey is
  mostly land and the *share* of its fixes on water is small. Only a journey that
  is mostly water counts;
* **flights** — decided first and separately (flight_evidence), so a plane over
  the sea is never a boat; and nothing above 35 m/s is a boat;
* **a shore walk** — slower than 2.5 m/s, and inside the 30 m margin anyway.
"""
import json
import math

# A boat moves faster than a swimmer or a stroll (2.5 m/s, a rowing eight) and
# slower than a fast ferry (35 m/s, ~68 kn); and goes on for a while.
BOAT_MIN_P85_MPS = 2.5
BOAT_MAX_P85_MPS = 35.0
BOAT_MIN_S = 300.0
BOAT_MIN_KM = 1.0
WATER_SHARE = 0.7          # of the fixes the water data could judge
ROAD_SHARE_MAX = 0.3       # a boat is not on a road; a car on a bridge is
MIN_JUDGED = 4

FERRY_M = 150.0
POLYGON_MARGIN_M = 30.0
SHORE_M = 30.0
COAST_REACH_M = 30000.0
SAMPLE_N = 14

WATER_AVAILABLE_CACHE_KEY = 'water_available'


# A water area smaller than this across (bounding-box diagonal, metres) is a
# pond: a boat journey is never "in" one, and storing every garden pond would
# dwarf everything else in the table.
MIN_WATER_DIAGONAL_M = 200.0

def _diag_m(coords):
    from math import cos, radians, hypot
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    mid = radians((min(lats) + max(lats)) / 2)
    return hypot((max(lons) - min(lons)) * 111320.0 * cos(mid), (max(lats) - min(lats)) * 110570.0)


def _coords(geometry):
    return [(g['lon'], g['lat']) for g in (geometry or [])
            if g and g.get('lon') is not None and g.get('lat') is not None]


def parse_elements(elements):
    """Overpass elements → ``[{'ref', 'kind', 'name', 'lines': [coords...] | 'ring': coords}]``.

    Pure, so it can be tested without Overpass or PostGIS."""
    out = []
    for el in elements:
        etype = el.get('type')
        tags = el.get('tags') or {}
        name = (tags.get('name') or '')[:200]
        if etype == 'way':
            coords = _coords(el.get('geometry'))
            if len(coords) < 2:
                continue
            ref = f"w{el['id']}"
            if tags.get('natural') == 'coastline':
                out.append({'ref': ref, 'kind': 'coast', 'name': name, 'lines': [coords]})
            elif tags.get('route') == 'ferry':
                out.append({'ref': ref, 'kind': 'ferry', 'name': name, 'lines': [coords]})
            elif tags.get('natural') == 'water' or tags.get('waterway') == 'riverbank':
                if len(coords) >= 4 and coords[0] == coords[-1] and _diag_m(coords) >= MIN_WATER_DIAGONAL_M:
                    out.append({'ref': ref, 'kind': 'water', 'name': name, 'ring': coords})
        elif etype == 'relation' and tags.get('route') == 'ferry':
            lines = []
            for m in el.get('members') or []:
                if m.get('type') == 'way':
                    c = _coords(m.get('geometry'))
                    if len(c) >= 2:
                        lines.append(c)
            if lines:
                out.append({'ref': f"r{el['id']}", 'kind': 'ferry', 'name': name, 'lines': lines})
    return out


def boat_decision(p85, duration_s, km, water_share, road_share):
    """Whether a journey of this shape, on this much water, was a boat.

    `water_share` / `road_share` are fractions of the sampled fixes (None when the
    data could not judge: no water downloaded there, or no road data). Unknown
    water is a no; unknown roads do not veto."""
    if water_share is None or p85 is None:
        return False
    if not BOAT_MIN_P85_MPS <= p85 <= BOAT_MAX_P85_MPS:
        return False
    if duration_s < BOAT_MIN_S or km < BOAT_MIN_KM:
        return False
    if water_share < WATER_SHARE:
        return False
    if road_share is not None and road_share > ROAD_SHARE_MAX:
        return False
    return True


def sample_fixes(rows, n=SAMPLE_N):
    """Up to `n` ``(lat, lon, accuracy)`` fixes spread over the middle of a
    journey (the ends are the dock and the car park), skipping vague ones."""
    good = [r for r in rows if r.get('accuracy') is None or r['accuracy'] <= 100]
    if len(good) > 10:
        cut = len(good) // 10
        good = good[cut:len(good) - cut]
    step = max(1, len(good) // n)
    return [(r['latitude'], r['longitude'], r.get('accuracy')) for r in good[::step][:n]]


def seaward(coords, lat, lon):
    """Is ``(lat, lon)`` on the right of the coastline `coords` (``[(lon, lat)]``,
    in OSM node order), i.e. at sea? Judged at the nearest point of the line;
    at a vertex the two neighbouring segments' normals are averaged, so a point
    off a headland's tip is not decided by whichever segment it happened to
    project onto."""
    if len(coords) < 2:
        return False
    k = math.cos(math.radians(lat))
    pts = [((x - lon) * k, y - lat) for x, y in coords]     # the point is the origin
    best = None
    for i in range(len(pts) - 1):
        (ax, ay), (bx, by) = pts[i], pts[i + 1]
        dx, dy = bx - ax, by - ay
        ln2 = dx * dx + dy * dy
        if ln2 == 0:
            continue
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / ln2))
        cx, cy = ax + t * dx, ay + t * dy
        d2 = cx * cx + cy * cy
        if best is None or d2 < best[0] - 1e-18:
            best = (d2, i, t, cx, cy)
    if best is None:
        return False
    _, i, t, cx, cy = best

    def right_normal(j):
        (ax, ay), (bx, by) = pts[j], pts[j + 1]
        dx, dy = bx - ax, by - ay
        ln = math.hypot(dx, dy) or 1.0
        return dy / ln, -dx / ln

    nx, ny = right_normal(i)
    if t <= 1e-9 and i > 0:
        px, py = right_normal(i - 1)
        nx, ny = nx + px, ny + py
    elif t >= 1 - 1e-9 and i + 2 < len(pts):
        px, py = right_normal(i + 1)
        nx, ny = nx + px, ny + py
    # The point is the origin, so its offset from the nearest line point is (-cx, -cy).
    return (-cx) * nx + (-cy) * ny > 0


def water_available():
    """Whether any water has been downloaded (PostGIS, at least one row), cached."""
    from django.core.cache import cache
    from .models import HAS_POSTGIS
    if not HAS_POSTGIS:
        return False
    v = cache.get(WATER_AVAILABLE_CACHE_KEY)
    if v is None:
        try:
            from .models import WaterFeature
            v = WaterFeature.objects.exists()
        except Exception:
            v = False
        cache.set(WATER_AVAILABLE_CACHE_KEY, v, 300)
    return bool(v)


def _cell_keys(sample):
    from .road_download_tasks import CELL_DEG, _cell_key
    return [_cell_key(int(lat // CELL_DEG), int(lon // CELL_DEG)) for lat, lon, _ in sample]


def water_states(sample):
    """For each ``(lat, lon, acc)``: True (on the water), False (on land) or None
    (the data cannot say)."""
    from django.db import connection
    from .models import DownloadedRegion
    if not sample:
        return []
    # An explicit index and ORDER BY: rows are zipped back onto `sample` below, and
    # a plan that returned them in another order would pair a coast with the
    # wrong point.
    values = ','.join(['(%s::int, %s::double precision, %s::double precision)'] * len(sample))
    params = []
    for i, (lat, lon, _acc) in enumerate(sample):
        params.extend([i, lon, lat])
    pt = 'ST_SetSRID(ST_MakePoint(p.lng, p.lat), 4326)'
    with connection.cursor() as cur:
        cur.execute(f"""
            SELECT
              (SELECT ST_Distance(f.geom::geography, {pt}::geography)
                 FROM tracker_waterfeature f WHERE f.kind = 'ferry'
                 ORDER BY f.geom <-> {pt} LIMIT 1),
              (SELECT ST_Distance(ST_Boundary(f.geom)::geography, {pt}::geography)
                 FROM tracker_waterfeature f
                 WHERE f.kind = 'water' AND f.geom && {pt} AND ST_Covers(f.geom, {pt})
                 ORDER BY ST_Area(f.geom) DESC LIMIT 1),
              c.d, c.gj
            FROM (VALUES {values}) AS p(idx, lng, lat)
            LEFT JOIN LATERAL (
                SELECT ST_Distance(f.geom::geography, {pt}::geography) AS d,
                       ST_AsGeoJSON(f.geom, 6) AS gj
                  FROM tracker_waterfeature f WHERE f.kind = 'coast'
                  ORDER BY f.geom <-> {pt} LIMIT 1
            ) c ON TRUE
            ORDER BY p.idx
        """, params)
        rows = cur.fetchall()
    covered = set(DownloadedRegion.objects.filter(kind='water', key__in=_cell_keys(sample))
                  .values_list('key', flat=True))
    keys = _cell_keys(sample)
    out = []
    for (lat, lon, _acc), key, (ferry_d, edge_d, coast_d, gj) in zip(sample, keys, rows):
        if ferry_d is not None and ferry_d <= FERRY_M:
            out.append(True)
        elif edge_d is not None and edge_d >= POLYGON_MARGIN_M:
            out.append(True)
        elif coast_d is not None and coast_d <= COAST_REACH_M:
            if coast_d < SHORE_M:
                out.append(False)
            else:
                try:
                    g = json.loads(gj)
                    line = g['coordinates'][0] if g['type'] == 'MultiLineString' else g['coordinates']
                    out.append(seaward(line, lat, lon))
                except Exception:
                    out.append(None)
        elif key in covered:
            out.append(False)
        else:
            out.append(None)
    return out


def water_fraction(sample):
    """Share of the judgeable `sample` fixes on the water, or None if fewer than
    `MIN_JUDGED` could be judged."""
    try:
        states = [s for s in water_states(sample) if s is not None]
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Water lookup for boat detection failed')
        return None
    if len(states) < MIN_JUDGED:
        return None
    return sum(1 for s in states if s) / len(states)
