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
import heapq
import json
import logging
import math
from urllib.parse import urlencode
from functools import lru_cache
from pathlib import Path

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
DETAIL_CELLS = 300      # grid cells across the viewport when the map asks for detail (`bbox=`)
DETAIL_MIN_STEP = 0.00003  # ~3 m: finer than a fix's own accuracy is pointless
DETAIL_TTL = 600
TOP_TOWNS = 10          # the "most-visited towns" list on the page


def _kinds():
    from .achievement_tasks import POI_KINDS
    return POI_KINDS


# Whole-area maps: the places you have been, outlined and spotlit like the towns map. They ride the
# towns pipeline (`set=<kind>`), so the page and the endpoints are the same ones.
AREA_KINDS = ('counties', 'states', 'countries', 'regions')
_AREA_LABELS = {'counties': 'US counties visited', 'states': 'US states visited',
                'countries': 'Countries visited', 'regions': 'Regions abroad visited'}


def kind_label(kind):
    if kind == 'towns':
        return 'Towns visited'
    if kind in AREA_KINDS:
        return _AREA_LABELS[kind]
    return _kinds()[kind][0]


def valid_kind(kind):
    return kind == 'towns' or kind in AREA_KINDS or kind in _kinds()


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
    ``'boundary:<id>'`` / ``'town:<City>|<State>'`` as ``(name, arg)``; ``('', '')`` (every visited town) for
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
    if name == 'town':
        city, sep, state = arg.partition('|')
        if sep and city.strip() and state.strip():
            return (name, f'{city.strip()}|{state.strip()}')
        return None
    if name in AREA_KINDS and (not arg or (name == 'regions' and len(arg) == 2 and arg.isalpha())):
        return (name, arg.upper())
    if name == 'state' and arg.strip():
        return (name, arg.strip())
    if name == 'country' and len(arg) == 2 and arg.isascii() and arg.isalpha():
        return (name, arg.upper())
    return None


def set_label(name, arg):
    return {'': 'Towns visited', 'once': 'Towns visited once', 'top': 'Most-visited towns',
            'comeback': 'Longest comeback', 'letter': f'Towns starting with {arg}',
            'namesake': f'Towns named {arg}', 'boundary': 'Town', 'town': arg.partition('|')[0],
            'state': arg, 'country': arg}.get(name) or _AREA_LABELS[name]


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


_STATIC_DIR = Path(__file__).resolve().parent / 'static' / 'tracker' / 'data'


@lru_cache(maxsize=2)
def _static_geo(name):
    """``world-countries.json`` / ``us-states.json`` as ``{key: (name, geometry)}``
    (countries by ISO2 code, states by name); the same files the page's maps draw."""
    with open(_STATIC_DIR / name, encoding='utf-8') as f:
        fc = json.load(f)
    out = {}
    for ft in fc.get('features', []):
        p = ft.get('properties') or {}
        out[p.get('cc') or p.get('name')] = (p.get('name') or p.get('cc'), ft['geometry'])
    return out


def _geom_source(ids, gjs):
    """SQL yielding one ``g`` geometry column for the selection: Boundary rows by id
    plus any GeoJSON geometries (the static state/country outlines)."""
    parts, params = [], {}
    if ids:
        parts.append('SELECT geom AS g FROM tracker_boundary WHERE id = ANY(%(ids)s)')
        params['ids'] = list(ids)
    if gjs:
        parts.append("SELECT ST_SetSRID(ST_GeomFromGeoJSON(x), 4326) AS g FROM unnest(%(gjs)s::text[]) AS x")
        params['gjs'] = list(gjs)
    return ' UNION ALL '.join(parts), params


def _spotlight_mask(ids, tol, gjs=()):
    """Everything outside the selected outlines, as one polygon: a world rectangle
    minus their union. Built in PostGIS because touching or overlapping outlines
    and island MultiPolygons make hundreds of client-side holes an invalid shape."""
    src, params = _geom_source(ids, gjs)
    if not src:
        return None
    params['tol'] = tol
    with connection.cursor() as cur:
        cur.execute(
            'SELECT ST_AsGeoJSON(ST_CollectionExtract(ST_MakeValid(ST_Difference('
            'ST_MakeEnvelope(-180, -85.05, 180, 85.05, 4326), '
            'ST_MakeValid(ST_Union(ST_SimplifyPreserveTopology(g, %(tol)s))))), 3), 3) '
            f'FROM ({src}) q', params)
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


def _snap_key(user, *path):
    """One key of the stored Achievements payload (never the whole megabyte document)."""
    from .models import AchievementSnapshot
    return (AchievementSnapshot.objects.filter(user=user)
            .values_list('payload_json__' + '__'.join(path), flat=True).first())


def _area_items(user, name, arg):
    """The areas a whole-area set names, as dicts ``{id, name, state, days, focus, map, bid, static}``
    (``bid`` a Boundary id, ``static`` a ``(file, key)`` into the shipped GeoJSON), or
    None when the Achievements snapshot has nothing for it yet."""
    from .models import Boundary
    items = []

    def unit(f):
        p = f.get('properties') or {}
        return {'id': p['id'], 'name': p.get('name', ''), 'state': p.get('state', ''), 'days': None,
                'focus': f"boundary:{p['id']}", 'bid': p['id'], 'static': None,
                'map': '/map/?' + urlencode({'boundary': p['id'], 'label': p.get('name', '')})}

    if name == 'counties':
        geo = _snap_key(user, 'explorer', 'us', 'county_geo')
        if geo is None:
            return None
        items = [unit(f) for f in geo.get('features', []) if (f.get('properties') or {}).get('v')]
    elif name == 'regions':
        geo = _snap_key(user, 'explorer', 'abroad_geo')
        if geo is None:
            return None
        for cc, fc in geo.items():
            if arg and cc.upper() != arg:
                continue
            items += [unit(f) for f in fc.get('features', []) if (f.get('properties') or {}).get('v')]
    elif name == 'states':
        names = _snap_key(user, 'explorer', 'us', 'states')
        if names is None:
            return None
        known = _static_geo('us-states.json')
        items = [{'id': 1_000_000 + i, 'name': n, 'state': '', 'days': None, 'focus': f'state:{n}', 'bid': None,
                  'static': ('us-states.json', n), 'map': '/map/?' + urlencode({'state': n})}
                 for i, n in enumerate(sorted(names)) if n in known]
    elif name == 'countries':
        rows = _snap_key(user, 'explorer', 'countries')
        if rows is None:
            return None
        known = _static_geo('world-countries.json')
        items = [{'id': 1_000_000 + i, 'name': r.get('name', ''), 'state': '', 'days': r.get('days'),
                  'focus': f"country:{r['cc']}", 'bid': None, 'static': ('world-countries.json', r['cc']),
                  'map': '/map/?' + urlencode({'country': r.get('name', '')})}
                 for i, r in enumerate(sorted(rows, key=lambda r: -(r.get('days') or 0))) if r.get('cc') in known]
    elif name == 'state':
        known = _static_geo('us-states.json')
        if arg in known:
            items = [{'id': 1_000_000, 'name': arg, 'state': '', 'days': None, 'focus': f'state:{arg}', 'bid': None,
                      'static': ('us-states.json', arg), 'map': '/map/?' + urlencode({'state': arg})}]
    elif name == 'country':
        known = _static_geo('world-countries.json')
        if arg in known:
            items = [{'id': 1_000_000, 'name': known[arg][0], 'state': '', 'days': None, 'focus': f'country:{arg}',
                      'bid': None, 'static': ('world-countries.json', arg),
                      'map': '/map/?' + urlencode({'country': known[arg][0]})}]
    elif name == 'boundary':
        b = Boundary.objects.filter(pk=int(arg)).values('id', 'name', 'state').first()
        if b:
            items = [{'id': b['id'], 'name': b['name'], 'state': b['state'], 'days': None,
                      'focus': f"boundary:{b['id']}", 'bid': b['id'], 'static': None,
                      'map': '/map/?' + urlencode({'boundary': b['id'], 'label': b['name']})}]
    return items


def static_geojson(refs):
    """GeoJSON strings for ``(file, key)`` references into the shipped outlines."""
    return [json.dumps(_static_geo(f)[k][1]) for f, k in refs]


def _area_payload(user, name, arg, sel):
    label = set_label(name, arg)
    if name == 'country':
        label = _static_geo('world-countries.json').get(arg, (arg,))[0]
    items = _area_items(user, name, arg)
    if items is None:
        _kick_scan(user)
        return {'kind': 'towns', 'label': label, 'type': 'towns', 'status': 'stale'}
    total = len(items)
    shown = items[:TOWN_CAP]
    bids = [i['bid'] for i in shown if i['bid']]
    tol = _simplify_tolerance(len(shown))
    geo = {}
    if bids:
        with connection.cursor() as cur:
            cur.execute('SELECT id, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, %s), 4) '
                        'FROM tracker_boundary WHERE id = ANY(%s)', [tol, bids])
            geo = {bid: json.loads(gj) for bid, gj in cur.fetchall() if gj}
    feats, ok_bids, ok_refs = [], [], []
    for i in shown:
        g = geo.get(i['bid']) if i['bid'] else _static_geo(i['static'][0]).get(i['static'][1], (None, None))[1]
        if not g:
            continue
        (ok_bids if i['bid'] else ok_refs).append(i['bid'] or i['static'])
        props = {'id': i['id'], 'name': i['name'], 'state': i['state'], 'points': 0, 'seconds': 0,
                 'first': None, 'last': None, 'focus': i['focus'], 'map': i['map']}
        if i['days'] is not None:
            props['days'] = i['days']
        feats.append({'type': 'Feature', 'geometry': g, 'properties': props})
    mask = _spotlight_mask(ok_bids, tol, static_geojson(ok_refs)) if feats else None
    return {'kind': 'towns', 'label': label, 'type': 'towns', 'status': 'ready', 'set': sel,
            'count': total, 'outlined': len(feats), 'unmatched': total - len(feats), 'abroad': 0,
            'truncated': total > len(shown), 'towns': {'type': 'FeatureCollection', 'features': feats},
            'mask': mask, '_geo': {'ids': ok_bids, 'static': ok_refs}}


def _town_payload(user, sel=''):
    from .models import Boundary
    from .views import _get_snapshot_or_kick

    parsed = parse_set(sel)
    name, arg = parsed if parsed else ('', '')
    label = set_label(name, arg)
    if name in AREA_KINDS or name in ('state', 'country'):
        return _area_payload(user, name, arg, sel)
    if name == 'boundary' and not Boundary.objects.filter(pk=int(arg), kind__in=('place', 'cousub')).exists():
        return _area_payload(user, name, arg, sel)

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
    elif name == 'town':
        # One town by its geocoded name and state (Visits' Cities rows link here).
        city, _sep, state = arg.partition('|')
        key = (city, state)
        towns = {key: labelled.get(key, blank)}
        total = 1
        label = city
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
            'towns': {'type': 'FeatureCollection', 'features': feats}, 'mask': mask,
            '_geo': {'ids': [f['properties']['id'] for f in feats], 'static': []}}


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


def parse_bbox(raw):
    """``"x0,y0,x1,y1"`` -> a tuple clamped to the world, ``None`` when absent,
    ``False`` when it can't be read or is empty. Rounded to 4 decimals (~10 m) so
    tiny pans share a cache entry."""
    if not raw:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw.split(','))
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return False
    x0, x1 = max(x0, -180.0), min(x1, 180.0)
    y0, y1 = max(y0, -90.0), min(y1, 90.0)
    if x0 >= x1 or y0 >= y1:
        return False
    return tuple(round(v, 4) for v in (x0, y0, x1, y1))


def group_points(user, ids, gjs=(), bbox=None):
    """The caller's fixes for a group of town outlines, thinned onto a grid:
    ``{'inside': [[lon, lat], ...], 'context': [...], 'step': degrees}``.

    `inside` intersects the union of the outlines, `context` is a ring of the
    caller's other fixes around them so the map can show them dimmed. Grid cells
    keep one fix each, and the cell is doubled until the answer fits
    ``GROUP_POINT_CAP`` per side. Suspect and inaccurate fixes and the imported
    flight tracks never appear, and only the caller's own device rows are read.

    ``bbox`` (``(x0, y0, x1, y1)``, the map's viewport) asks for detail: the same
    answer clipped to that box (and never past the context ring), on a grid sized
    to the box instead of the whole selection, so zooming in gets finer points.
    ``bbox`` is echoed back as the box actually read."""
    from .flight_points import FLIGHT_KML_DEVICE
    ids = sorted({int(i) for i in ids})[:TOWN_CAP]
    empty = {'inside': [], 'context': [], 'step': 0}
    src, src_params = _geom_source(ids, gjs)
    if not src:
        return empty
    with connection.cursor() as cur:
        cur.execute("SELECT ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) FROM "
                    f"(SELECT ST_Extent(g) AS e FROM ({src}) q) x", src_params)
        ext = cur.fetchone()
    if not ext or ext[0] is None:
        return empty
    x0, y0, x1, y1 = ext
    span = max(x1 - x0, y1 - y0, 0.01)
    pad = max(span * 0.25, 0.02)
    box = (max(x0 - pad, -180), max(y0 - pad, -90), min(x1 + pad, 180), min(y1 + pad, 90))
    step = span / 150
    detail = bbox is not None
    if detail:
        box = (max(box[0], bbox[0]), max(box[1], bbox[1]), min(box[2], bbox[2]), min(box[3], bbox[3]))
        if box[0] >= box[2] or box[1] >= box[3]:
            return dict(empty, bbox=list(bbox))
        step = max(max(box[2] - box[0], box[3] - box[1]) / DETAIL_CELLS, DETAIL_MIN_STEP)
        # Only the outlines that reach into the box take part in the inside test.
        src = f'SELECT g FROM ({src}) q0 WHERE g && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)'
    bbox = box

    sql = (
        f'WITH sel AS (SELECT ST_Union(g) AS g FROM ({src}) q), '
        'cells AS (SELECT DISTINCT ON (ST_SnapToGrid(l.location::geometry, %(step)s)) '
        '  l.longitude AS lon, l.latitude AS lat '
        '  FROM tracker_location l JOIN tracker_device d ON d.id = l.device_id '
        '  WHERE d.user_id = %(uid)s AND d.device_id <> %(flight)s AND l.transport_mode <> \'plane\' '
        '    AND l.location IS NOT NULL '
        "    AND COALESCE(l.flag, '') <> 'suspect' AND (l.accuracy IS NULL OR l.accuracy <= 100) "
        '    AND l.location && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)::geography) '
        'SELECT c.lon, c.lat, ST_Intersects(ST_SetSRID(ST_MakePoint(c.lon, c.lat), 4326), s.g) '
        'FROM cells c CROSS JOIN sel s')
    for _attempt in range(7):
        with connection.cursor() as cur:
            cur.execute(sql, {**src_params, 'step': step, 'uid': user.id, 'flight': FLIGHT_KML_DEVICE,
                              'x0': bbox[0], 'y0': bbox[1], 'x1': bbox[2], 'y1': bbox[3]})
            rows = cur.fetchall()
        inside = [[round(lon, 5), round(lat, 5)] for lon, lat, hit in rows if hit is True]
        context = [[round(lon, 5), round(lat, 5)] for lon, lat, hit in rows if hit is not True]
        if max(len(inside), len(context)) <= GROUP_POINT_CAP:
            break
        step *= 2
    out = {'inside': inside[:GROUP_POINT_CAP], 'context': context[:GROUP_POINT_CAP], 'step': step}
    if detail:
        out['bbox'] = [round(v, 6) for v in box]
    return out


def _filled_in_town(user, boundary_id):
    """The gap filler's points inside one town outline, as
    ``(device_id, timestamp, lat, lon, True)`` in device and time order."""
    from django.contrib.gis.geos import Point
    from . import gapfill_tasks
    from .models import Boundary, Device

    try:
        geom = Boundary.objects.only('geom').get(pk=boundary_id).geom
        prepared = geom.prepared
    except Exception:          # no PostGIS geometry on this install
        return []
    x0, y0, x1, y1 = geom.extent
    dev_ids = Device.objects.filter(user=user).values_list('id', flat=True)
    out = [(r['device_id'], r['timestamp'], r['latitude'], r['longitude'], True)
           for r in gapfill_tasks.filled_rows(dev_ids, bbox=(x0, y0, x1, y1))
           if prepared.contains(Point(r['longitude'], r['latitude'], srid=4326))]
    out.sort(key=lambda r: (r[0], r[1]))
    return out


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
    # Missed fixes the gap filler put back on the road, so a drive through town
    # follows the street rather than cutting a corner. Merged into the same
    # per-device time order; `raw` still counts recorded points only.
    recorded = ((dev, ts, lat, lon, False) for dev, ts, lat, lon in rows.iterator(chunk_size=5000))
    stream = heapq.merge(recorded, _filled_in_town(user, boundary_id), key=lambda r: (r[0], r[1]))

    raw = 0
    segs = []                 # [[(lat, lon), ...], ...] kept at the finest step
    cur = None
    last_dev = last_ts = last_kept = None
    for dev, ts, lat, lon, filled in stream:
        if not filled:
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
    if kind == 'towns' or kind in AREA_KINDS:
        sel = kind if kind in AREA_KINDS else (request.GET.get('set') or '').strip()
        if kind == 'regions' and request.GET.get('set'):
            sel = request.GET['set'].strip()
        if parse_set(sel) is None:
            raise Http404
        data = _cached_towns(request.user, sel)
        data = {k: v for k, v in data.items() if not k.startswith('_')}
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
    ``context`` ring around them (the spotlight map draws the second one dimmed).

    ``bbox=x0,y0,x1,y1`` (the viewport, degrees) asks for the finer grid of that
    box only; the page sends it as you zoom in past what the whole-set answer
    can show. A malformed box is a 400."""
    sel = (request.GET.get('set') or '').strip()
    if parse_set(sel) is None:
        raise Http404
    bbox = parse_bbox(request.GET.get('bbox'))
    if bbox is False:
        return JsonResponse({'error': 'bad bbox'}, status=400)
    tag = hashlib.sha1(sel.encode()).hexdigest()[:12]
    key = f"ach_town_pts:{request.user.id}:{_gen(request.user.id)}:{tag}"
    if bbox:
        key += ':' + ','.join(f'{v:.4f}' for v in bbox)
    data = cache.get(key)
    if data is None:
        towns = _cached_towns(request.user, sel)
        if towns.get('status') != 'ready':
            return JsonResponse({'status': towns.get('status', 'pending')})
        geo = towns.get('_geo') or {'ids': [], 'static': []}
        data = dict(group_points(request.user, geo['ids'], static_geojson(geo['static']), bbox=bbox), status='ready')
        cache.set(key, data, DETAIL_TTL if bbox else TOWN_TTL)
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
    if kind == 'towns' or kind in AREA_KINDS:
        sel = kind if kind in AREA_KINDS else (request.GET.get('set') or '').strip()
        if kind == 'regions' and request.GET.get('set'):
            sel = request.GET['set'].strip()
        parsed = parse_set(sel)
        if parsed is None:
            raise Http404
        label = set_label(*parsed)
    from .achievement_stats import slug_for_map
    return render(request, 'tracker/achievements_map.html', {
        'kind': 'towns' if kind in AREA_KINDS else kind, 'kind_label': label,
        'is_towns': kind == 'towns' or kind in AREA_KINDS, 'town_set': sel,
        'stat_slug': '' if sel.startswith('town:') else slug_for_map(kind, sel),
        'from_visits': sel.startswith('town:'),
        'basemaps': _user_basemaps(request), 'tile_qs': basemaps.carto_qs(),
    })
