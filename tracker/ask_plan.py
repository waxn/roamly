"""Trip-planning tools for the Ask chat page: weather for the trip's dates,
real places near a point, and road routes between planned stops.

All read-only. The outside calls carry only the coordinates of places being
planned (never the user's history): Open-Meteo for weather, the instance's
Overpass pool for nearby places, and the user's own road provider (local
roads, OSRM or Mapbox) for routes. Each is cached and fails soft: a route that
can't be found falls back to a straight-line estimate the model is told is an
estimate, so a plan still gets drawn.
"""
import datetime
import hashlib
import json
import logging
import math

import requests
from django.core.cache import cache

logger = logging.getLogger(__name__)

TIMEOUT_S = 8
FORECAST_DAYS = 16
WEATHER_TTL = 3 * 3600
NEARBY_TTL = 24 * 3600
ROUTE_TTL = 7 * 86400
NEARBY_MAX = 25
NEARBY_MAX_RADIUS_M = 5000
ROUTE_MAX_POINTS = 1500        # per drawn route, after thinning
_OVERPASS_TRIES = 2            # endpoints, not the downloaders' whole failover walk

# Average door-to-door speeds for a straight-line or local-roads estimate.
_SPEED_KMH = {'drive': 65.0, 'cycle': 15.0, 'walk': 4.8}
_DETOUR = {'drive': 1.3, 'cycle': 1.25, 'walk': 1.2}     # straight line -> road
_MODE_FOR_ROADS = {'drive': '', 'cycle': 'cycle', 'walk': 'walk'}

_WMO = {0: 'Clear', 1: 'Mostly clear', 2: 'Partly cloudy', 3: 'Overcast', 45: 'Fog', 48: 'Fog',
        51: 'Light drizzle', 53: 'Drizzle', 55: 'Heavy drizzle', 56: 'Freezing drizzle',
        57: 'Freezing drizzle', 61: 'Light rain', 63: 'Rain', 65: 'Heavy rain',
        66: 'Freezing rain', 67: 'Freezing rain', 71: 'Light snow', 73: 'Snow', 75: 'Heavy snow',
        77: 'Snow grains', 80: 'Showers', 81: 'Showers', 82: 'Heavy showers',
        85: 'Snow showers', 86: 'Snow showers', 95: 'Thunderstorms', 96: 'Thunderstorms, hail',
        99: 'Thunderstorms, hail'}


def _float(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _latlon(lat, lon):
    lat, lon = _float(lat), _float(lon)
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return round(lat, 4), round(lon, 4)


def _date(v):
    try:
        return datetime.date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def _haversine_km(a_lat, a_lon, b_lat, b_lon):
    r = 6371.0088
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, h)))


# ── Weather ────────────────────────────────────────────────────────────────

FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'
ARCHIVE_URL = 'https://archive-api.open-meteo.com/v1/archive'


def _daily(url, lat, lon, start, end, extra=''):
    params = {'latitude': lat, 'longitude': lon, 'timezone': 'auto',
              'start_date': start.isoformat(), 'end_date': end.isoformat(),
              'daily': 'weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum' + extra}
    r = requests.get(url, params=params, timeout=TIMEOUT_S, allow_redirects=False)
    r.raise_for_status()
    d = r.json().get('daily') or {}
    days = []
    for i, iso in enumerate(d.get('time') or []):
        def at(k):
            v = (d.get(k) or [None] * (i + 1))
            return v[i] if i < len(v) else None
        row = {'date': iso, 'sky': _WMO.get(at('weather_code'), 'Mixed'),
               'high_c': at('temperature_2m_max'), 'low_c': at('temperature_2m_min'),
               'rain_mm': at('precipitation_sum')}
        if at('precipitation_probability_max') is not None:
            row['rain_chance_pct'] = at('precipitation_probability_max')
        days.append(row)
    return days


def get_weather_forecast(user, latitude=None, longitude=None, start_date=None, end_date=None,
                         tz_offset=0, **_):
    """Daily weather for a place over the trip's dates. The forecast covers the
    next 16 days; further out, the same dates last year stand in as a guide."""
    from .ai_tasks import _local_today
    pt = _latlon(latitude, longitude)
    if not pt:
        return {'error': 'latitude and longitude must be real coordinates.'}
    today = _local_today(tz_offset)
    start = _date(start_date) or today
    end = _date(end_date) or start
    if end < start:
        start, end = end, start
    end = min(end, start + datetime.timedelta(days=13))
    if end < today:
        return {'error': 'Those dates are in the past; this tool is for planning ahead.'}
    start = max(start, today)
    forecast = (end - today).days < FORECAST_DAYS
    key = f'ask:wx:{pt[0]}:{pt[1]}:{start}:{end}:{int(forecast)}'
    hit = cache.get(key)
    if hit is not None:
        return hit
    try:
        if forecast:
            days = _daily(FORECAST_URL, pt[0], pt[1], start, end, ',precipitation_probability_max')
            out = {'kind': 'forecast', 'days': days}
        else:
            ly = lambda d: d.replace(year=d.year - 1) if not (d.month == 2 and d.day == 29) else d.replace(year=d.year - 1, day=28)  # noqa: E731
            days = _daily(ARCHIVE_URL, pt[0], pt[1], ly(start), ly(end))
            out = {'kind': 'last_year', 'days': days,
                   'note': 'Beyond the 16-day forecast. These are the same dates last year, '
                           'a guide to what is typical, not a forecast. Say so.'}
    except (requests.RequestException, ValueError) as e:
        logger.info('Ask weather lookup failed: %s', e)
        return {'error': 'The weather service did not answer. Try again later.'}
    out['units'] = 'temperatures in °C, rain in mm'
    cache.set(key, out, WEATHER_TTL)
    return out


# ── Nearby places (OpenStreetMap via Overpass) ─────────────────────────────

_CATEGORIES = {
    'food': ['nwr["amenity"~"^(restaurant|cafe|fast_food|bar|pub|ice_cream|food_court|biergarten)$"]'],
    'sight': ['nwr["tourism"~"^(attraction|museum|viewpoint|gallery|zoo|theme_park|aquarium)$"]',
              'nwr["historic"~"^(castle|monument|memorial|ruins|archaeological_site|fort)$"]'],
    'stay': ['nwr["tourism"~"^(hotel|hostel|guest_house|motel|apartment|chalet|camp_site|alpine_hut)$"]'],
    'nature': ['nwr["leisure"~"^(park|nature_reserve|garden)$"]',
               'nwr["natural"~"^(beach|peak|waterfall|cave_entrance|spring)$"]'],
    'fuel': ['nwr["amenity"~"^(fuel|charging_station)$"]'],
    'shop': ['nwr["shop"~"^(supermarket|convenience|bakery|deli|greengrocer|outdoor|mall)$"]'],
    'transport': ['nwr["railway"="station"]', 'nwr["amenity"~"^(bus_station|ferry_terminal|car_rental)$"]'],
    'activity': ['nwr["leisure"~"^(water_park|sports_centre|swimming_pool|marina|golf_course|ice_rink)$"]',
                 'nwr["tourism"="picnic_site"]', 'nwr["amenity"~"^(cinema|theatre|arts_centre)$"]'],
}
CATEGORIES = tuple(_CATEGORIES)


def _overpass(query):
    from . import overpass
    for url in overpass._ordered_endpoints()[:_OVERPASS_TRIES]:
        try:
            return overpass._post(url, query, TIMEOUT_S + 4)
        except Exception as e:      # down, slow, refused: the next one may answer
            logger.info('Ask nearby via %s failed: %s', url, e)
    return None


def _kind(tags):
    for k in ('amenity', 'tourism', 'historic', 'leisure', 'natural', 'shop', 'railway'):
        if tags.get(k):
            return tags[k].replace('_', ' ')
    return ''


def find_places_nearby(user, latitude=None, longitude=None, category=None, radius_m=None,
                       name_contains=None, **_):
    """Real places of one kind near a point, from OpenStreetMap, nearest first."""
    pt = _latlon(latitude, longitude)
    if not pt:
        return {'error': 'latitude and longitude must be real coordinates.'}
    cat = str(category or '').strip().lower()
    if cat not in _CATEGORIES:
        return {'error': f'category must be one of: {", ".join(CATEGORIES)}.'}
    radius = int(max(100, min(_float(radius_m) or 1500, NEARBY_MAX_RADIUS_M)))
    name = ''.join(c for c in str(name_contains or '') if c.isalnum() or c in ' -\'&')[:60].strip()
    key = f'ask:near:{pt[0]}:{pt[1]}:{cat}:{radius}:{name.lower()}'
    hit = cache.get(key)
    if hit is not None:
        return hit
    name_f = f'["name"~"{name}",i]' if name else '["name"]'
    parts = ''.join(f'{sel}{name_f}(around:{radius},{pt[0]},{pt[1]});' for sel in _CATEGORIES[cat])
    data = _overpass(f'[out:json][timeout:{TIMEOUT_S}];({parts});out center tags 80;')
    if data is None:
        return {'error': 'OpenStreetMap did not answer in time. Suggest places from what you know '
                         'and say they are unverified.'}
    rows = []
    for el in data.get('elements') or []:
        tags = el.get('tags') or {}
        lat = el.get('lat', (el.get('center') or {}).get('lat'))
        lon = el.get('lon', (el.get('center') or {}).get('lon'))
        if lat is None or lon is None or not tags.get('name'):
            continue
        row = {'name': tags['name'][:100], 'kind': _kind(tags), 'lat': round(lat, 6), 'lon': round(lon, 6),
               'distance_m': round(_haversine_km(pt[0], pt[1], lat, lon) * 1000)}
        for k, out in (('cuisine', 'cuisine'), ('opening_hours', 'hours'), ('website', 'website'),
                       ('stars', 'stars'), ('addr:street', 'street')):
            if tags.get(k):
                row[out] = str(tags[k])[:120]
        rows.append(row)
    seen, uniq = set(), []
    for r in sorted(rows, key=lambda r: r['distance_m']):
        k = (r['name'].lower(), round(r['lat'], 3), round(r['lon'], 3))
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    out = {'category': cat, 'radius_m': radius, 'places': uniq[:NEARBY_MAX],
           'source': 'OpenStreetMap; hours may be out of date'}
    if not uniq:
        out['note'] = 'Nothing mapped here; try a bigger radius or another category.'
    cache.set(key, out, NEARBY_TTL)
    return out


# ── Routes between planned stops ───────────────────────────────────────────

def _thin(coords, limit=ROUTE_MAX_POINTS):
    if len(coords) <= limit:
        return coords
    step = math.ceil(len(coords) / limit)
    return coords[::step] + ([coords[-1]] if (len(coords) - 1) % step else [])


def _multi_stop(profile, provider, pts, travel):
    """One provider call through every stop: (legs, coords) or None.
    legs = [(distance_m, duration_s)]."""
    from . import roads
    lonlat = ';'.join(f'{p[1]},{p[0]}' for p in pts)
    if provider == 'mapbox':
        prof = roads._profile_for('mapbox', _MODE_FOR_ROADS[travel])
        data = roads._get_json(f'https://api.mapbox.com/directions/v5/mapbox/{prof}/{lonlat}',
                               {'access_token': profile.mapbox_token, 'geometries': 'geojson',
                                'overview': 'full'})
    else:
        base = roads._osrm_base(profile)
        prof = roads._profile_for('osrm', _MODE_FOR_ROADS[travel])
        try:
            data = roads._get_json(f'{base}/route/v1/{prof}/{lonlat}',
                                   {'geometries': 'geojson', 'overview': 'full'})
        except roads.RoadProviderError:
            if prof == 'driving':
                raise
            return None     # the public demo serves driving only; estimate instead
    if data.get('code') not in (None, 'Ok') or not data.get('routes'):
        return None
    r = data['routes'][0]
    legs = [(float(lg.get('distance') or 0), float(lg.get('duration') or 0)) for lg in r.get('legs') or []]
    coords = [[round(c[0], 5), round(c[1], 5)] for c in (r.get('geometry') or {}).get('coordinates') or []]
    if len(legs) != len(pts) - 1 or len(coords) < 2:
        return None
    return legs, coords


def _local_legs(pts, travel):
    from . import roads
    # Local A* over downloaded roads is for short hops (the gap filler's
    # 150 km cap); a longer leg would search a huge graph inside the chat
    # request, so the whole trip falls back to an estimate instead.
    if any(_haversine_km(a[0], a[1], b[0], b[1]) > roads._ROUTE_MAX_KM for a, b in zip(pts, pts[1:])):
        return None
    legs, coords = [], []
    for a, b in zip(pts, pts[1:]):
        path = roads._local_route((a[1], a[0]), (b[1], b[0]), _MODE_FOR_ROADS[travel])
        if not path or len(path) < 2:
            return None
        m = roads._polyline_length_m(path)
        legs.append((m, m / 1000.0 / _SPEED_KMH[travel] * 3600))
        coords += [[round(x, 5), round(y, 5)] for x, y in (path[1:] if coords else path)]
    return legs, coords


def _estimate(pts, travel):
    legs = []
    for a, b in zip(pts, pts[1:]):
        m = _haversine_km(a[0], a[1], b[0], b[1]) * 1000 * _DETOUR[travel]
        legs.append((m, m / 1000.0 / _SPEED_KMH[travel] * 3600))
    return legs


def _route_key(pts, travel):
    raw = json.dumps([travel, [[round(p[0], 4), round(p[1], 4)] for p in pts]])
    return 'ask:route:' + hashlib.sha1(raw.encode()).hexdigest()


def route(profile, pts, travel='drive'):
    """Route through `pts` [(lat, lon), …] in order.

    Returns {'legs': [{'km', 'minutes'}], 'coords': [[lon, lat], …] or None,
    'estimated': bool, 'provider': str}. Cached, so drawing the card again
    (every time the chat is opened) costs nothing."""
    travel = travel if travel in _SPEED_KMH else 'drive'
    key = _route_key(pts, travel)
    hit = cache.get(key)
    if hit is not None:
        return hit
    provider = getattr(profile, 'road_provider_resolved', '') or ''
    got = None
    try:
        if provider in ('mapbox', 'osrm'):
            got = _multi_stop(profile, provider, pts, travel)
        elif provider == 'local':
            got = _local_legs(pts, travel)
    except Exception as e:      # provider down or misconfigured: estimate instead
        logger.info('Ask route via %s failed: %s', provider, e)
    if got:
        legs, coords = got
        out = {'coords': _thin(coords), 'estimated': False, 'provider': provider}
    else:
        legs, out = _estimate(pts, travel), {'coords': None, 'estimated': True, 'provider': ''}
    out['legs'] = [{'km': round(m / 1000.0, 1), 'minutes': round(s / 60.0)} for m, s in legs]
    cache.set(key, out, ROUTE_TTL if got else 3600)
    return out


TOOL_STATUS = {
    'get_weather_forecast': 'Checking the weather…',
    'find_places_nearby': 'Finding places nearby…',
}


def _schemas():
    from .ask_tools import _fn
    return [
        _fn("get_weather_forecast",
            "Daily weather (sky, high/low °C, rain) for a place over trip dates. Within 16 "
            "days it is a forecast; further out you get the same dates last year as a guide.",
            {"latitude": {"type": "number"}, "longitude": {"type": "number"},
             "start_date": {"type": "string", "description": "YYYY-MM-DD"},
             "end_date": {"type": "string", "description": "YYYY-MM-DD, at most 14 days after start."}},
            ["latitude", "longitude", "start_date"]),
        _fn("find_places_nearby",
            "Real places of one kind near a point, from OpenStreetMap, nearest first, with "
            "coordinates (and cuisine, hours, website when mapped). Use it to recommend "
            "actual restaurants, sights, hotels, fuel and so on, then pin them with show_places.",
            {"latitude": {"type": "number"}, "longitude": {"type": "number"},
             "category": {"type": "string", "enum": list(CATEGORIES)},
             "radius_m": {"type": "number", "description": "Default 1500, max 5000."},
             "name_contains": {"type": "string", "description": "Optional, e.g. 'pizza' or a chain name."}},
            ["latitude", "longitude", "category"]),
    ]


DISPATCH = {'get_weather_forecast': get_weather_forecast, 'find_places_nearby': find_places_nearby}
