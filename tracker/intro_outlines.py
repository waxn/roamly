"""Outlines of the places a user has been, for the Android app's opening animation.

``GET /api/achievements/intro/`` returns the visited countries, US states and
regions abroad as one small, simplified outer ring each, so the app can fly
through them on launch. The app fetches this in the background and keeps it,
so its launch never waits on the network.

Which places count comes from the Achievements snapshot (the same lists the
Explorer section shows). Countries and US states are cut from the static
outline files the web page already draws (``static/tracker/data``); regions
abroad come from ``Boundary`` ``adm1`` rows when PostGIS has them. Each ring is
the largest polygon's exterior, thinned to at most ``RING_POINTS`` points and
rounded to 2 decimals (~1 km), which is far finer than a 1–2 s animation shows.
"""
import json
import os
from functools import lru_cache

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .models import HAS_POSTGIS, AchievementSnapshot

_DATA = os.path.join(os.path.dirname(__file__), 'static', 'tracker', 'data')
RING_POINTS = 120
MAX_COUNTRIES = 12
MAX_STATES = 20
MAX_REGIONS = 20


@lru_cache(maxsize=2)
def _static(name, key):
    """``{key value: geometry}`` from one of the static outline files."""
    with open(os.path.join(_DATA, name), encoding='utf-8') as f:
        data = json.load(f)
    return {(ft.get('properties') or {}).get(key): ft.get('geometry') for ft in data.get('features', [])}


def _area(ring):
    a = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        a += x0 * y1 - x1 * y0
    return abs(a) / 2


def outer_ring(geometry):
    """The exterior ring of a (Multi)Polygon's largest part, thinned and rounded."""
    if not geometry:
        return None
    t, coords = geometry.get('type'), geometry.get('coordinates') or []
    polys = [coords] if t == 'Polygon' else coords if t == 'MultiPolygon' else []
    rings = [p[0] for p in polys if p and len(p[0]) >= 4]
    if not rings:
        return None
    ring = max(rings, key=_area)
    step = max(1, -(-len(ring) // RING_POINTS))
    out = [[round(x, 2), round(y, 2)] for x, y in ring[::step]]
    return out if len(out) >= 3 else None


def _regions(abroad):
    """Visited ``adm1`` regions abroad, ``[(name, cc, geometry)]``."""
    wanted = [(a['cc'], n) for a in abroad if a.get('cc') for n in a.get('visited_regions') or []]
    if not wanted or not HAS_POSTGIS:
        return []
    wanted = wanted[:MAX_REGIONS * 2]
    out = []
    with connection.cursor() as cur:
        for cc in sorted({cc for cc, _ in wanted}):
            names = [n for c, n in wanted if c == cc]
            cur.execute(
                """SELECT name, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.02), 2)
                     FROM tracker_boundary
                    WHERE kind = 'adm1' AND country_code = %s AND name = ANY(%s)""",
                [cc, names])
            for name, gj in cur.fetchall():
                if gj:
                    out.append((name, cc, json.loads(gj)))
    return out


def intro_places(payload):
    """``[{name, kind, ring}]``: countries (most days first), US states, then regions abroad."""
    ex = payload.get('explorer') or {}
    places = []
    world = _static('world-countries.json', 'cc')
    for c in sorted(ex.get('countries') or [], key=lambda c: -(c.get('days') or 0))[:MAX_COUNTRIES]:
        ring = outer_ring(world.get(c.get('cc')))
        if ring:
            places.append({'name': c.get('name') or c.get('cc'), 'kind': 'country', 'ring': ring})
    states = _static('us-states.json', 'name')
    for name in ((ex.get('us') or {}).get('states') or payload.get('us_states_visited') or [])[:MAX_STATES]:
        ring = outer_ring(states.get(name))
        if ring:
            places.append({'name': name, 'kind': 'state', 'ring': ring})
    try:
        regions = _regions(ex.get('abroad') or [])
    except Exception:
        regions = []
    for name, _cc, geom in regions[:MAX_REGIONS]:
        ring = outer_ring(geom)
        if ring:
            places.append({'name': name, 'kind': 'region', 'ring': ring})
    return places


@login_required
@require_GET
def intro_outlines_api(request):
    snap = (AchievementSnapshot.objects.filter(user=request.user)
            .only('id', 'computed_at').first())
    if not snap or not snap.computed_at:
        # Nothing scanned yet: the app keeps its plain opening and asks again later.
        return JsonResponse({'status': 'pending', 'places': []})
    key = f'ach_intro:{request.user.id}:{snap.computed_at.timestamp():.0f}'
    places = cache.get(key)
    if places is None:
        payload = (AchievementSnapshot.objects.filter(pk=snap.pk)
                   .values_list('payload_json', flat=True).first() or {})
        places = intro_places(payload)
        cache.set(key, places, 86400)
    resp = JsonResponse({'status': 'ready', 'computed_at': snap.computed_at.isoformat(), 'places': places})
    resp['Cache-Control'] = 'private, no-cache'
    return resp
