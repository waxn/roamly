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


def _town_payload(user):
    from .models import Boundary
    from .views import _get_snapshot_or_kick

    towns = _labelled_towns(user)
    if towns is None:
        try:
            _get_snapshot_or_kick(user)
        except Exception:
            logger.exception('achievement map: snapshot kick failed')
        return {'kind': 'towns', 'label': kind_label('towns'), 'type': 'towns', 'status': 'pending'}

    names = {c for c, _s in towns}
    found = {}   # (name, state) -> (id, kind); a place outranks a county subdivision
    for bid, name, state, kind in (Boundary.objects
                                   .filter(kind__in=('place', 'cousub'), country_code='US', name__in=names)
                                   .values_list('id', 'name', 'state', 'kind')):
        key = (name, state)
        if key not in towns:
            continue
        if key not in found or (kind == 'place' and found[key][1] != 'place'):
            found[key] = (bid, kind)

    ranked = sorted(found.items(), key=lambda kv: -towns[kv[0]]['points'])
    shown = ranked[:TOWN_CAP]
    geo = {}
    if shown:
        tol = _simplify_tolerance(len(shown))
        with connection.cursor() as cur:
            cur.execute(
                'SELECT id, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, %s), 4) '
                'FROM tracker_boundary WHERE id = ANY(%s)',
                [tol, [bid for _k, (bid, _kind) in shown]])
            geo = {bid: gj for bid, gj in cur.fetchall() if gj}
    feats = []
    for (name, state), (bid, kind) in shown:
        gj = geo.get(bid)
        if not gj:
            continue
        t = towns[(name, state)]
        feats.append({'type': 'Feature', 'geometry': json.loads(gj),
                      'properties': {'id': bid, 'name': name, 'state': state, 'points': t['points'],
                                     'seconds': t['seconds'], 'first': t['first'], 'last': t['last']}})
    return {'kind': 'towns', 'label': kind_label('towns'), 'type': 'towns', 'status': 'ready',
            'count': len(towns), 'outlined': len(found), 'unmatched': len(towns) - len(found),
            'truncated': len(found) > len(shown),
            'towns': {'type': 'FeatureCollection', 'features': feats}}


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
    key = f'ach_hl:{request.user.id}:{_gen(request.user.id)}:{kind}'
    data = cache.get(key)
    if data is None:
        data = _town_payload(request.user) if kind == 'towns' else _poi_payload(request.user, kind)
        if data.get('status') != 'pending':
            cache.set(key, data, CACHE_TTL)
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
    return render(request, 'tracker/achievements_map.html', {
        'kind': kind, 'kind_label': kind_label(kind), 'is_towns': kind == 'towns',
        'basemaps': _user_basemaps(request), 'tile_qs': basemaps.carto_qs(),
    })
