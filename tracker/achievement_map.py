"""The map behind a clickable Achievements count.

Every number on the Achievements page that names places (parks, museums,
beaches, places to eat, the towns you have visited) opens `/achievements/map/<kind>/`,
a full-page map with exactly those places highlighted. Two endpoints feed it:

  GET /api/achievements/highlight/<kind>/                 what to highlight
  GET /api/achievements/highlight/towns/<boundary>/track/ the user's own track inside one town
  GET /api/achievements/longest-activity/                 the record the "longest activity" tile opens

Both are scoped to ``request.user`` (the kinds are an allow-list; the only id a
request carries is a Boundary, which is public reference data, and the points
read through it are always the caller's own). Nothing runs on the Achievements
scan: the numbers are the page's, derived from the same rules, and the answers
are cached on the coarse whole-history generation.

* POI kinds read ``Visit`` rows grouped by POI and classify them with
  ``achievement_tasks.classify_poi`` + ``POI_KINDS``, the definition the tile's
  count comes from, so the map shows exactly the tile's N places.
* ``towns`` takes the towns the Visits snapshot has labelled points in, finds
  their outlines in ``Boundary`` (US places, then county subdivisions, by name and
  state: the label *is* the outline's name, the geocoder puts it there by
  point-in-polygon) and returns simplified polygons. The track inside one town is
  a separate, lazy request: the outline filter is the same polygon match the
  map's place filter uses, the points are thinned by distance, and the result is
  capped. Points of an imported flight track never count (``flight_points``).
"""
import hashlib
import json
import logging
import math
from collections import defaultdict

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import connection
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from .flight_points import exclude_flight_import

logger = logging.getLogger(__name__)

POI_CAP = 3000          # places returned for one kind
TOWN_CAP = 1500         # outlines returned
TRACK_POINT_CAP = 3000  # points returned for one town's track
CACHE_TTL = 600
TOWN_TTL = 3600
GROUP_POINT_CAP = 3000  # inside points returned for a group of towns (the context ring gets the same)
TOP_TOWNS = 10          # the "most-visited towns" list on the page


def _kinds():
    from .achievement_tasks import POI_KINDS
    return POI_KINDS


def kind_label(kind):
    if kind == 'towns':
        return 'Towns visited'
    return _kinds()[kind][0]


def valid_kind(kind):
    return kind == 'towns' or kind in _kinds()


def _gen(user_id):
    from .views import _slow_gen
    return _slow_gen(user_id)


def _hav_m(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742000.0 * math.asin(min(1.0, math.sqrt(a)))


# ── POI kinds ────────────────────────────────────────────────────────────────

def pois_for_kind(user, kind):
    """The user's visited POIs that count toward `kind`, most visited first:
    ``[{id, name, category, visits, hours, first, last, city, lat, lon}]``."""
    from django.db.models import Count, DurationField, ExpressionWrapper, F, Max, Min, Sum
    from .achievement_tasks import classify_poi, poi_in_kind
    from .models import Visit

    dur = ExpressionWrapper(F('end_time') - F('start_time'), output_field=DurationField())
    rows = (Visit.objects.filter(device__user=user, poi__isnull=False).order_by()
            .values('poi_id', 'poi__name', 'poi__category', 'poi__latitude', 'poi__longitude')
            .annotate(n=Count('id'), secs=Sum(dur), first=Min('start_time'), last=Max('end_time'),
                      city=Max('city')))
    out = []
    for r in rows.iterator(chunk_size=5000):
        if not poi_in_kind(classify_poi(r['poi__name'], r['poi__category']), kind):
            continue
        secs = r['secs'].total_seconds() if r['secs'] else 0.0
        out.append({
            'id': r['poi_id'], 'name': r['poi__name'] or '', 'category': r['poi__category'] or '',
            'visits': r['n'], 'hours': round(secs / 3600, 1),
            'first': r['first'].isoformat() if r['first'] else None,
            'last': r['last'].isoformat() if r['last'] else None,
            'city': r['city'] or '', 'lat': r['poi__latitude'], 'lon': r['poi__longitude'],
            '_secs': secs,
        })
    out.sort(key=lambda p: (-p['visits'], -p['_secs'], p['name']))
    for p in out:
        del p['_secs']
    return out


def _poi_payload(user, kind):
    places = pois_for_kind(user, kind)
    total = len(places)
    shown = places[:POI_CAP]
    feats = [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [p['lon'], p['lat']]},
              'properties': {k: p[k] for k in ('id', 'name', 'visits', 'hours', 'city', 'first', 'last')}}
             for p in shown if p['lat'] is not None and p['lon'] is not None]
    return {'kind': kind, 'label': kind_label(kind), 'type': 'poi', 'count': total,
            'truncated': total > len(shown),
            'places': {'type': 'FeatureCollection', 'features': feats}}


# ── Towns ────────────────────────────────────────────────────────────────────

def _labelled_towns(user):
    """``{(city, state): {'points', 'first', 'last', 'seconds'}}`` for US places the
    Visits snapshot has points in, or None while that snapshot is not ready."""
    from .models import StatsSnapshot
    snap = (StatsSnapshot.objects.filter(user=user, status='done').only('visits_json').first())
    if snap is None:
        return None
    out = {}
    for c in (snap.visits_json or {}).get('cities', []):
        if (c.get('country_code') or '').upper() != 'US' or not c.get('city') or not c.get('state'):
            continue
        k = (c['city'], c['state'])
        row = out.setdefault(k, {'points': 0, 'first': None, 'last': None, 'seconds': 0})
        row['points'] += c.get('visit_count') or 0
        row['seconds'] += c.get('time_spent') or 0
        for f, pick in (('first', min), ('last', max)):
            v = c.get(f'{f}_seen')
            if v:
                row[f] = v if row[f] is None else pick(row[f], v)
    return out


def _simplify_tolerance(n):
    return 0.0004 if n <= 300 else 0.001 if n <= 800 else 0.002


def _collector(user):
    """The Achievements scan's Town Collector block (``town_days`` rides in it), or
    {} before the first scan / on a snapshot older than the schema that added it.
    Only that one JSON key is read, never the megabytes of county polygons."""
    from .models import AchievementSnapshot
    c = (AchievementSnapshot.objects.filter(user=user)
         .values_list('payload_json__collector', flat=True).first())
    return c if isinstance(c, dict) else {}


def parse_set(raw):
    """``'once'`` / ``'top'`` / ``'comeback'`` / ``'letter:A'`` / ``'namesake:Name'`` /
    ``'boundary:<id>'`` as ``(name, arg)``; ``('', '')`` (every visited town) for
    nothing, and None for anything unrecognised."""
    raw = (raw or '').strip()[:80]
    if not raw:
        return ('', '')
    name, _, arg = raw.partition(':')
    if name in ('once', 'top', 'comeback') and not arg:
        return (name, '')
    if name == 'letter' and len(arg) == 1 and arg.isascii() and arg.isalpha():
        return (name, arg.upper())
    if name == 'namesake' and arg.strip():
        return (name, arg.strip())
    if name == 'boundary' and arg.isascii() and arg.isdigit() and len(arg) <= 18:
        return (name, arg)
    return None


def set_label(name, arg):
    return {'': 'Towns visited', 'once': 'Towns visited once', 'top': 'Most-visited towns',
            'comeback': 'Longest comeback', 'letter': f'Towns starting with {arg}',
            'namesake': f'Towns named {arg}', 'boundary': 'Town'}[name]


def select_towns(user, name, arg):
    """The towns a set names, as ``[(city, state, country_code, days), ...]`` most
    days first, or None when the stored Achievements snapshot predates `town_days`
    (a rescan is already on its way: see ``achievements_api``)."""
    c = _collector(user)
    rows = c.get('town_days')
    if rows is None:
        return None
    rows = [tuple(r) for r in rows]
    if name == 'once':
        return [r for r in rows if r[3] == 1]
    if name == 'top':
        return rows[:TOP_TOWNS]
    if name == 'letter':
        return [r for r in rows if r[0].strip()[:1].upper() == arg]
    if name == 'namesake':
        return [r for r in rows if r[0].strip().lower() == arg.lower()]
    if name == 'comeback':
        cb = c.get('comeback') or {}
        return [r for r in rows if (r[0], r[1]) == (cb.get('city'), cb.get('state'))]
    return rows


def _spotlight_mask(ids, tol):
    """Everything outside the selected outlines, as one polygon: a world rectangle
    minus their union. Built in PostGIS because touching or overlapping outlines
    and island MultiPolygons make hundreds of client-side holes an invalid shape."""
    if not ids:
        return None
    with connection.cursor() as cur:
        cur.execute(
            'SELECT ST_AsGeoJSON(ST_CollectionExtract(ST_MakeValid(ST_Difference('
            'ST_MakeEnvelope(-180, -85.05, 180, 85.05, 4326), '
            'ST_MakeValid(ST_Union(ST_SimplifyPreserveTopology(geom, %s))))), 3), 3) '
            'FROM tracker_boundary WHERE id = ANY(%s)', [tol, ids])
        row = cur.fetchone()
    return json.loads(row[0]) if row and row[0] else None


def _kick_scan(user):
    """One Achievements scan for an account whose snapshot predates `town_days`
    (the page's own API normally starts it; this covers a direct link to the map).
    Guarded like ``achievements_api``'s schema kick, so a failing scan can't loop."""
    from . import achievement_defs
    from .achievement_tasks import get_status, start_achievement_scan
    try:
        if (get_status(user.id)['status'] != 'running'
                and cache.add(f'ach_schema_kick:{user.id}:{achievement_defs.SCHEMA}', 1, 86400)):
            start_achievement_scan(user.id)
    except Exception:
        logger.exception('achievement map: scan kick failed')


def _town_payload(user, sel=''):
    from .models import Boundary
    from .views import _get_snapshot_or_kick

    parsed = parse_set(sel)
    name, arg = parsed if parsed else ('', '')
    label = set_label(name, arg)

    labelled = _labelled_towns(user)
    if labelled is None:
        try:
            _get_snapshot_or_kick(user)
        except Exception:
            logger.exception('achievement map: snapshot kick failed')
        return {'kind': 'towns', 'label': label, 'type': 'towns', 'status': 'pending'}

    days = {}
    for city, state, _cc, d in _collector(user).get('town_days') or []:
        days.setdefault((city, state), d)
    blank = {'points': 0, 'first': None, 'last': None, 'seconds': 0}

    abroad = 0
    if name == 'boundary':
        b = Boundary.objects.filter(pk=int(arg), kind__in=('place', 'cousub')).values('name', 'state').first()
        if b is None:
            return {'kind': 'towns', 'label': label, 'type': 'towns', 'status': 'ready', 'set': sel,
                    'count': 0, 'outlined': 0, 'unmatched': 0, 'abroad': 0, 'truncated': False,
                    'towns': {'type': 'FeatureCollection', 'features': []}, 'mask': None}
        key = (b['name'], b['state'])
        towns = {key: labelled.get(key, blank)}
        total = 1
        label = b['name']
    elif name:
        picked = select_towns(user, name, arg)
        if picked is None:
            _kick_scan(user)
            return {'kind': 'towns', 'label': label, 'type': 'towns', 'status': 'stale'}
        towns = {}
        for city, state, cc, _d in picked:
            if (cc or '').upper() != 'US' or not state:
                abroad += 1
                continue
            towns[(city, state)] = labelled.get((city, state), blank)
        total = len(picked)
    else:
        towns = labelled
        total = len(towns)

    names = {c for c, _s in towns}
    found = {}   # (name, state) -> (id, kind); a place outranks a county subdivision
    for bid, bname, state, kind in (Boundary.objects
                                    .filter(kind__in=('place', 'cousub'), country_code='US', name__in=names)
                                    .values_list('id', 'name', 'state', 'kind')):
        key = (bname, state)
        if key not in towns:
            continue
        if key not in found or (kind == 'place' and found[key][1] != 'place'):
            found[key] = (bid, kind)

    ranked = sorted(found.items(), key=lambda kv: -towns[kv[0]]['points'])
    shown = ranked[:TOWN_CAP]
    geo = {}
    mask = None
    if shown:
        tol = _simplify_tolerance(len(shown))
        ids = [bid for _k, (bid, _kind) in shown]
        with connection.cursor() as cur:
            cur.execute(
                'SELECT id, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, %s), 4) '
                'FROM tracker_boundary WHERE id = ANY(%s)', [tol, ids])
            geo = {bid: gj for bid, gj in cur.fetchall() if gj}
        mask = _spotlight_mask(list(geo), tol)
    feats = []
    for (tname, state), (bid, kind) in shown:
        gj = geo.get(bid)
        if not gj:
            continue
        t = towns[(tname, state)]
        props = {'id': bid, 'name': tname, 'state': state, 'points': t['points'],
                 'seconds': t['seconds'], 'first': t['first'], 'last': t['last']}
        if (tname, state) in days:
            props['days'] = days[(tname, state)]
        feats.append({'type': 'Feature', 'geometry': json.loads(gj), 'properties': props})
    return {'kind': 'towns', 'label': label, 'type': 'towns', 'status': 'ready', 'set': sel,
            'count': total, 'outlined': len(found), 'unmatched': total - len(found), 'abroad': abroad,
            'truncated': len(found) > len(shown),
            'towns': {'type': 'FeatureCollection', 'features': feats}, 'mask': mask}


def _cached_towns(user, sel):
    """`_town_payload` through the same cache the highlight endpoint uses."""
    tag = hashlib.sha1((sel or '').encode()).hexdigest()[:12]
    key = f'ach_hl:{user.id}:{_gen(user.id)}:towns:{tag}'
    data = cache.get(key)
    if data is None:
        data = _town_payload(user, sel)
        if data.get('status') not in ('pending', 'stale'):
            cache.set(key, data, CACHE_TTL)
    return data


def group_points(user, ids):
    """The caller's fixes for a group of town outlines, thinned onto a grid:
    ``{'inside': [[lon, lat], ...], 'context': [...], 'step': degrees}``.

    `inside` intersects the union of the outlines, `context` is a ring of the
    caller's other fixes around them so the map can show them dimmed. Grid cells
    keep one fix each, and the cell is doubled until the answer fits
    ``GROUP_POINT_CAP`` per side. Suspect and inaccurate fixes and the imported
    flight tracks never appear, and only the caller's own device rows are read."""
    from .flight_points import FLIGHT_KML_DEVICE
    ids = sorted({int(i) for i in ids})[:TOWN_CAP]
    empty = {'inside': [], 'context': [], 'step': 0}
    if not ids:
        return empty
    with connection.cursor() as cur:
        cur.execute("SELECT ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) FROM "
                    "(SELECT ST_Extent(geom) AS e FROM tracker_boundary WHERE id = ANY(%s)) x", [ids])
        ext = cur.fetchone()
    if not ext or ext[0] is None:
        return empty
    x0, y0, x1, y1 = ext
    span = max(x1 - x0, y1 - y0, 0.01)
    pad = max(span * 0.25, 0.02)
    bbox = (max(x0 - pad, -180), max(y0 - pad, -90), min(x1 + pad, 180), min(y1 + pad, 90))

    sql = (
        'WITH sel AS (SELECT ST_Union(geom) AS g FROM tracker_boundary WHERE id = ANY(%(ids)s)), '
        'cells AS (SELECT DISTINCT ON (ST_SnapToGrid(l.location::geometry, %(step)s)) '
        '  l.longitude AS lon, l.latitude AS lat '
        '  FROM tracker_location l JOIN tracker_device d ON d.id = l.device_id '
        '  WHERE d.user_id = %(uid)s AND d.device_id <> %(flight)s AND l.location IS NOT NULL '
        "    AND COALESCE(l.flag, '') <> 'suspect' AND (l.accuracy IS NULL OR l.accuracy <= 100) "
        '    AND l.location && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)::geography) '
        'SELECT c.lon, c.lat, ST_Intersects(ST_SetSRID(ST_MakePoint(c.lon, c.lat), 4326), s.g) '
        'FROM cells c CROSS JOIN sel s')
    step = span / 150
    for _attempt in range(7):
        with connection.cursor() as cur:
            cur.execute(sql, {'ids': ids, 'step': step, 'uid': user.id, 'flight': FLIGHT_KML_DEVICE,
                              'x0': bbox[0], 'y0': bbox[1], 'x1': bbox[2], 'y1': bbox[3]})
            rows = cur.fetchall()
        inside = [[round(lon, 5), round(lat, 5)] for lon, lat, hit in rows if hit]
        context = [[round(lon, 5), round(lat, 5)] for lon, lat, hit in rows if not hit]
        if max(len(inside), len(context)) <= GROUP_POINT_CAP:
            break
        step *= 2
    return {'inside': inside[:GROUP_POINT_CAP], 'context': context[:GROUP_POINT_CAP], 'step': step}


def town_track(user, boundary_id):
    """The user's own track inside one town outline, as thinned line segments:
    ``{'lines': [[[lon, lat], ...], ...], 'points': <raw count>, 'kept': n}``.

    Points are read through the map's polygon place filter (bbox, then
    ``ST_Intersects`` against the outline), so a point is in the list because it is
    geometrically inside, whatever its stored label. Suspect and inaccurate fixes
    and imported flight tracks are left out. A hop over 15 minutes breaks a line,
    and a fix is kept only when it is at least `step` metres from the last one
    kept, with `step` doubled until the result fits `TRACK_POINT_CAP`."""
    from django.db.models import Q
    from .models import Boundary, Location
    from .views import _filter_by_place

    if not Boundary.objects.filter(pk=boundary_id, kind__in=('place', 'cousub')).exists():
        return None
    qs = exclude_flight_import(Location.objects.filter(device__user=user))
    qs = (qs.exclude(flag='suspect').filter(Q(accuracy__isnull=True) | Q(accuracy__lte=100)))
    qs = _filter_by_place(qs, {'boundary': str(int(boundary_id))})
    rows = qs.order_by('device_id', 'timestamp').values_list('device_id', 'timestamp', 'latitude', 'longitude')

    raw = 0
    segs = []                 # [[(lat, lon), ...], ...] kept at the finest step
    cur = None
    last_dev = last_ts = last_kept = None
    for dev, ts, lat, lon in rows.iterator(chunk_size=5000):
        raw += 1
        new = cur is None or dev != last_dev or (ts - last_ts).total_seconds() > 900
        last_dev, last_ts = dev, ts
        if new:
            cur = [(lat, lon)]
            segs.append(cur)
            last_kept = (lat, lon)
            continue
        if _hav_m(last_kept[0], last_kept[1], lat, lon) >= 25:
            cur.append((lat, lon))
            last_kept = (lat, lon)

    step = 25
    while sum(len(s) for s in segs) > TRACK_POINT_CAP and step < 6400:
        step *= 2
        thinned = []
        for s in segs:
            kept = [s[0]]
            for p in s[1:]:
                if _hav_m(kept[-1][0], kept[-1][1], p[0], p[1]) >= step:
                    kept.append(p)
            thinned.append(kept)
        segs = thinned
    lines = []
    for s in segs:
        if len(s) == 1:        # a single fix: a hair-length line so it still draws
            s = [s[0], (s[0][0], s[0][1] + 0.00002)]
        lines.append([[round(lon, 5), round(lat, 5)] for lat, lon in s])
    return {'lines': lines, 'points': raw, 'kept': sum(len(l) for l in lines)}


# ── Views ────────────────────────────────────────────────────────────────────

@login_required
@require_GET
def highlight_api(request, kind):
    if not valid_kind(kind):
        raise Http404
    if kind == 'towns':
        sel = (request.GET.get('set') or '').strip()
        if parse_set(sel) is None:
            raise Http404
        data = _cached_towns(request.user, sel)
    else:
        key = f'ach_hl:{request.user.id}:{_gen(request.user.id)}:{kind}'
        data = cache.get(key)
        if data is None:
            data = _poi_payload(request.user, kind)
            cache.set(key, data, CACHE_TTL)
    resp = JsonResponse(data)
    resp['Cache-Control'] = 'private, no-cache'
    return resp


@login_required
@require_GET
def town_points_api(request):
    """The caller's fixes for a set of towns: ``inside`` the outlines plus a
    ``context`` ring around them (the spotlight map draws the second one dimmed)."""
    sel = (request.GET.get('set') or '').strip()
    if parse_set(sel) is None:
        raise Http404
    key = f"ach_town_pts:{request.user.id}:{_gen(request.user.id)}:{hashlib.sha1(sel.encode()).hexdigest()[:12]}"
    data = cache.get(key)
    if data is None:
        towns = _cached_towns(request.user, sel)
        if towns.get('status') != 'ready':
            return JsonResponse({'status': towns.get('status', 'pending')})
        ids = [f['properties']['id'] for f in towns['towns']['features']]
        data = dict(group_points(request.user, ids), status='ready')
        cache.set(key, data, TOWN_TTL)
    resp = JsonResponse(data)
    resp['Cache-Control'] = 'private, no-cache'
    return resp


@login_required
@require_GET
def town_track_api(request, boundary_id):
    key = f'ach_town_track:{request.user.id}:{_gen(request.user.id)}:{boundary_id}'
    data = cache.get(key)
    if data is None:
        data = town_track(request.user, boundary_id)
        if data is None:
            raise Http404
        cache.set(key, data, TOWN_TTL)
    resp = JsonResponse(data)
    resp['Cache-Control'] = 'private, no-cache'
    return resp


@login_required
@require_GET
def longest_activity_api(request):
    """The user's longest recorded activity, so its Achievements tile can open it.
    Read live (one indexed row) rather than from the scan payload, which only
    carries the id after its next run."""
    from .models import Activity
    a = (Activity.objects.filter(user=request.user).exclude(distance_km__isnull=True)
         .order_by('-distance_km').values('id', 'kind', 'title', 'distance_km').first())
    if not a:
        return JsonResponse({'found': False})
    return JsonResponse({'found': True, 'id': a['id'], 'kind': a['kind'], 'title': a['title'],
                         'km': round(a['distance_km'], 1), 'url': f"/activities/{a['id']}/"})


@login_required
@require_GET
def achievements_map_view(request, kind):
    """The page. All the data comes from the two endpoints above."""
    from . import basemaps
    from .views import _user_basemaps
    if not valid_kind(kind):
        raise Http404
    sel, label = '', kind_label(kind)
    if kind == 'towns':
        sel = (request.GET.get('set') or '').strip()
        parsed = parse_set(sel)
        if parsed is None:
            raise Http404
        label = set_label(*parsed)
    return render(request, 'tracker/achievements_map.html', {
        'kind': kind, 'kind_label': label, 'is_towns': kind == 'towns', 'town_set': sel,
        'basemaps': _user_basemaps(request), 'tile_qs': basemaps.carto_qs(),
    })
