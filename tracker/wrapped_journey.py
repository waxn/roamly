"""The year as a set of trips the Wrapped map can fly along.

``build(user, start, end)`` reads a year of fixes once, thins them, works out
where the user slept (their *bases*), and cuts the year into *trips*: each
stretch between leaving a base and coming back to one that went far enough to
be worth drawing. The best few become chapters of the animated map, each a list
of *legs* (one mode of travel, one line) with the stops between them.

Pure data, no HTTP: ``tracker/wrapped.py`` calls it from its background thread
and caches the result; ``static/tracker/wrapped/map.js`` draws it. Nothing here
is written back to the database. See docs/claude/stats.md.
"""
import json
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import asin, cos, hypot, radians, sin, sqrt
from pathlib import Path

from django.utils import timezone

# A fix is kept when the track has moved this far or this long since the last kept one.
_KEEP_KM = 0.4
_KEEP_S = 1800
_MAX_ACC_M = 2000
_BASE_RADIUS_KM = 5.0          # nights this close together are the same bed
_BASE_MIN_NIGHTS = 45          # a second home, or the new one after a move
_NIGHT_MAX_AGE_S = 18 * 3600   # how old the last fix before 03:00 may be and still place the night
# How far a trip must reach to count, widest first: the first radius that gives
# enough trips wins, so a year spent in one county still gets a map of its own scale.
_REACH_KM = (60, 25, 10, 4)
_WANT_TRIPS = 4
_MAX_TRIPS = 8
_ROUTINE_TIMES = 40            # the same outing this often is a commute, not a trip
_STOP_S = 5 * 3600
_MAX_STOPS = 6
_LEG_POINTS = 160
_FOOTPRINT_CELLS = 4000

# Location.transport_mode -> what the map draws. `vehicle` is road or rail: the
# classifier deliberately does not guess which.
_LEG_MODE = {'walk': 'walk', 'cycle': 'bike', 'vehicle': 'car', 'boat': 'boat', 'plane': 'plane'}


def km_between(lat1, lon1, lat2, lon2):
    la1, lo1, la2, lo2 = map(radians, (lat1, lon1, lat2, lon2))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 6371.0 * 2 * asin(min(1.0, sqrt(h)))


_country_names = None


def _country(code):
    """An ISO code's name, from the bundled country shapes."""
    global _country_names
    if _country_names is None:
        path = Path(__file__).resolve().parent / 'static/tracker/data/world-countries.json'
        with open(path, encoding='utf-8') as fh:
            _country_names = {f['properties']['cc']: f['properties']['name'] for f in json.load(fh)['features']}
        _country_names['US'] = 'United States'   # as the geocoder writes it
    return _country_names.get((code or '').upper(), '')


class P:
    """One kept fix."""
    __slots__ = ('ep', 'lat', 'lon', 'mode', 'city', 'state', 'country')

    def __init__(self, ep, lat, lon, mode='', city='', state='', country=''):
        self.ep, self.lat, self.lon = ep, lat, lon
        self.mode, self.city, self.state, self.country = mode, city, state, country


def _dist(a, b):
    return km_between(a.lat, a.lon, b.lat, b.lon)


def _thin(rows):
    """Kept fixes of one device's time-ordered rows. Uses a flat-earth distance:
    this runs once per fix of the year, and it only decides what to keep."""
    out = []
    last = None
    k = 1.0
    for ts, lat, lon, acc, mode, city, state, country in rows:
        if acc is not None and acc > _MAX_ACC_M:
            continue
        ep = ts.timestamp()
        if last is not None:
            dy = (lat - last.lat) * 111.2
            dx = (lon - last.lon) * k
            if dx * dx + dy * dy < _KEEP_KM * _KEEP_KM and ep - last.ep < _KEEP_S:
                continue
        last = P(ep, lat, lon, mode or '', city or '', state or '', country or '')
        k = 111.2 * cos(radians(lat))
        out.append(last)
    return _drop_spikes(out)


def _drop_spikes(pts):
    """Without single fixes that shoot out and straight back at impossible speed."""
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, b, c = out[-1], pts[i], pts[i + 1]
        ab = _dist(a, b)
        if ab > 5 and _dist(a, c) < ab * 0.2 and ab / max(1.0, b.ep - a.ep) > 0.07:
            continue
        out.append(b)
    out.append(pts[-1])
    return out


def _load(user, start, end, day_starts):
    """The user's kept fixes for the year, one device per local day.

    Two devices recording at once would zigzag between them, so each day belongs
    to the device that saw the most of it.
    """
    from .flight_points import FLIGHT_KML_DEVICE
    from .models import Device, Location

    by_day = defaultdict(dict)
    for dev_id in (Device.objects.filter(user=user).exclude(device_id=FLIGHT_KML_DEVICE)
                   .values_list('id', flat=True)):
        rows = (Location.objects.filter(device_id=dev_id, timestamp__gte=start, timestamp__lt=end)
                .exclude(flag__in=('suspect', 'jitter')).order_by('timestamp', 'id')
                .values_list('timestamp', 'latitude', 'longitude', 'accuracy', 'transport_mode',
                             'city', 'state', 'country').iterator(chunk_size=10000))
        for p in _thin(rows):
            by_day[bisect_right(day_starts, p.ep) - 1].setdefault(dev_id, []).append(p)
    pts = []
    for day in sorted(by_day):
        pts.extend(max(by_day[day].values(), key=len))
    return pts


def _flight_time(f):
    """(departure, arrival) epochs of a logged flight; noon for a date-only one."""
    from .tz_utils import aware_local
    dep = f.actual_dep or f.sched_dep
    arr = f.actual_arr or f.sched_arr
    hours = max(0.7, (f.distance_km or 800) / 800.0)
    if not dep:
        dep = (arr - timedelta(hours=hours)) if arr else aware_local(
            datetime(f.date.year, f.date.month, f.date.day, 12))
    if not arr or arr <= dep:
        arr = dep + timedelta(hours=hours)
    return dep.timestamp(), arr.timestamp()


def _near(pts, eps, ep, before, after, lat, lon):
    """Whether a kept fix lies within 150 km of an airport around time ``ep``."""
    return any(km_between(p.lat, p.lon, lat, lon) < 150
               for p in pts[bisect_left(eps, ep - before):bisect_right(eps, ep + after)])


def _add_untracked_flights(pts, flights):
    """Kept fixes plus whichever ends of a logged flight the phone missed, so a
    trip taken with tracking off is still on the map."""
    eps = [p.ep for p in pts]
    extra, aloft = [], []
    for f, dep, arr in flights:
        left = _near(pts, eps, dep, 8 * 3600, 3600, f.dep_lat, f.dep_lon)
        landed = _near(pts, eps, arr, 3600, 8 * 3600, f.arr_lat, f.arr_lon)
        if left and landed:
            continue
        aloft.append((dep, arr))
        if not left:
            extra.append(P(dep, f.dep_lat, f.dep_lon, '', f.dep_city, '', _country(f.dep_country)))
        if not landed:
            extra.append(P(arr, f.arr_lat, f.arr_lon, 'plane', f.arr_city, '', _country(f.arr_country)))
    if not extra:
        return pts
    # A phone left at home says nothing about where its owner was while flying.
    kept = [p for p in pts if not any(a < p.ep < b for a, b in aloft)]
    return sorted(kept + extra, key=lambda p: p.ep)


def _nights(pts, day_starts, start_ep, end_ep):
    """{day index: the fix the user slept at}: the last one before 03:00, or an
    older one when the next fix is still in the same town (tracking was off)."""
    eps = [p.ep for p in pts]
    out = {}
    for i, d in enumerate(day_starts):
        t = d + 3 * 3600
        if t < start_ep or t > min(end_ep, eps[-1] + _NIGHT_MAX_AGE_S):
            continue
        k = bisect_right(eps, t) - 1
        if k < 0:
            continue
        if t - eps[k] <= _NIGHT_MAX_AGE_S or (k + 1 < len(pts) and _dist(pts[k], pts[k + 1]) < 50):
            out[i] = pts[k]
    return out


def _bases(pts, nights):
    """[(lat, lon, city, nights)]: where the user lived, most-slept-at first.

    Always at least one, and any other place slept at for ``_BASE_MIN_NIGHTS``,
    so moving house does not turn the rest of the year into one long trip.
    """
    clusters = []
    for p in (nights.values() if nights else pts):
        for c in clusters:
            if km_between(c['lat'], c['lon'], p.lat, p.lon) <= _BASE_RADIUS_KM:
                n = c['n']
                c['lat'] += (p.lat - c['lat']) / (n + 1)
                c['lon'] += (p.lon - c['lon']) / (n + 1)
                c['n'] = n + 1
                c['city'][p.city] += 1
                break
        else:
            clusters.append({'lat': p.lat, 'lon': p.lon, 'n': 1, 'city': Counter([p.city])})
    clusters.sort(key=lambda c: -c['n'])
    keep = clusters[:1] + [c for c in clusters[1:] if nights and c['n'] >= _BASE_MIN_NIGHTS]
    return [(c['lat'], c['lon'], c['city'].most_common(1)[0][0], c['n']) for c in keep]


def _cut_trips(pts, away, reach):
    """Index ranges of ``pts`` between two visits to a base that got past ``reach`` km."""
    at_base = max(1.0, min(_BASE_RADIUS_KM, reach / 5.0))
    trips = []
    i, n = 0, len(pts)
    while i < n:
        if away[i] <= at_base:
            i += 1
            continue
        j = i
        top = 0.0
        while j < n and away[j] > at_base:
            top = max(top, away[j])
            j += 1
        if top >= reach:
            # The fix at home on either side, so the line leaves from and returns to it.
            trips.append((max(0, i - 1), min(n - 1, j), top))
        i = j
    return trips


def _seg_mode(a, b, flights):
    """How the user got from kept fix ``a`` to ``b``."""
    d = _dist(a, b)
    v = d / max(1 / 60.0, (b.ep - a.ep) / 3600.0)
    # Into a fix aloft (or the arrival of a logged flight) is flown; out of one is
    # flown only at speed, or the drive home from the airport would be too.
    if d > 5 and (b.mode == 'plane' or (a.mode == 'plane' and v > 200)):
        return 'plane'
    if d > 120:
        if v > 280:
            return 'plane'
        for f, dep, arr in flights:
            if (dep < b.ep and arr > a.ep and km_between(a.lat, a.lon, f.dep_lat, f.dep_lon) < 120
                    and km_between(b.lat, b.lon, f.arr_lat, f.arr_lon) < 120):
                return 'plane'
    mode = _LEG_MODE.get(b.mode) or _LEG_MODE.get(a.mode)
    if mode and mode != 'plane':
        return mode
    return 'car' if v > 12 or d > 5 else 'walk'


def _simplify(pts, limit=_LEG_POINTS):
    """Douglas-Peucker, loosened until at most ``limit`` points are left."""
    if len(pts) <= 2:
        return pts
    k = cos(radians(pts[len(pts) // 2].lat))
    xy = [(p.lon * k, p.lat) for p in pts]
    span = max(max(x for x, _ in xy) - min(x for x, _ in xy),
               max(y for _, y in xy) - min(y for _, y in xy)) or 1e-6
    tol = span / 600.0
    while True:
        keep = [False] * len(xy)
        keep[0] = keep[-1] = True
        stack = [(0, len(xy) - 1)]
        while stack:
            a, b = stack.pop()
            ax, ay = xy[a]
            dx, dy = xy[b][0] - ax, xy[b][1] - ay
            ln = hypot(dx, dy)
            far, at = 0.0, 0
            for i in range(a + 1, b):
                px, py = xy[i][0] - ax, xy[i][1] - ay
                d = abs(px * dy - py * dx) / ln if ln else hypot(px, py)
                if d > far:
                    far, at = d, i
            if far > tol:
                keep[at] = True
                stack += [(a, at), (at, b)]
        out = [p for p, on in zip(pts, keep) if on]
        if len(out) <= limit:
            return out
        tol *= 1.6


def _legs(path, flights, step):
    """The trip's path as ``[{m, pts}]``, split where the mode changes or the user stopped."""
    # Fixes `step` km apart: errands around a town are noise at the trip's scale.
    # The wait before the next kept fix is then the time spent near this one.
    kept = [path[0]]
    for p in path[1:-1]:
        # The first and last fix aloft are where the plane line starts and ends.
        if _dist(kept[-1], p) >= step or (p.mode == 'plane') != (kept[-1].mode == 'plane'):
            kept.append(p)
    kept.append(path[-1])
    if len(kept) < 2:
        return [], []

    modes = [_seg_mode(a, b, flights) for a, b in zip(kept, kept[1:])]
    lens = [_dist(a, b) for a, b in zip(kept, kept[1:])]
    ground = sum(d for d, m in zip(lens, modes) if m != 'plane') or 1.0

    # Runs of one mode; a short run of something else joins what came before it.
    runs = []
    for i, m in enumerate(modes):
        if runs and runs[-1][0] == m:
            runs[-1][2] = i + 1
        else:
            runs.append([m, i, i + 1])
    merged = []
    for m, a, b in runs:
        small = m != 'plane' and sum(lens[a:b]) < ground * 0.06
        if merged and merged[-1][0] != 'plane' and (small or merged[-1][0] == m):
            merged[-1][2] = b
        else:
            merged.append([m, a, b])

    stops = {}   # kept index -> seconds
    for i in range(1, len(kept) - 1):
        wait = kept[i + 1].ep - kept[i].ep
        travel = lens[i] / (700.0 if modes[i] == 'plane' else 60.0) * 3600
        if wait - travel >= _STOP_S:
            stops[i] = wait - travel
    # The longest stays only, one per run of the same town.
    order = sorted(stops)
    for a, b in zip(order, order[1:]):
        if kept[a].city and kept[a].city == kept[b].city:
            stops[b] += stops.pop(a)
    for i in sorted(stops, key=stops.get)[:max(0, len(stops) - _MAX_STOPS)]:
        del stops[i]

    legs = []
    for m, a, b in merged:
        cuts = [a] + [i for i in sorted(stops) if a < i < b] + [b]
        for x, y in zip(cuts, cuts[1:]):
            legs.append((m, x, y))
    out = []
    for m, a, b in legs:
        if sum(lens[a:b]) < 0.1:
            continue   # waiting, not travelling
        pts = kept[a:b + 1]
        if m == 'plane':
            direct = _dist(pts[0], pts[-1])
            if direct > 0.4 * sum(lens[a:b]):
                pts = [pts[0], pts[-1]]   # the page draws the great circle
        pts = _simplify(pts)
        leg = {
            'm': m,
            'c': [[round(p.lon, 4), round(p.lat, 4)] for p in pts],
            't': [int(kept[a].ep), int(kept[b].ep)],
            'km': round(sum(lens[a:b]), 1),
        }
        if b in stops:
            p = kept[b]
            leg['stop'] = {'name': p.city or p.state or p.country, 'country': p.country,
                           'hours': round(stops[b] / 3600)}
        out.append(leg)
    return out, kept


def _describe(pts, away, reach):
    """(title, region, countries, dwell by town) for one trip's fixes."""
    town = Counter()
    country = Counter()
    for (p, d), nxt in zip(zip(pts, away), pts[1:]):
        if d < reach * 0.4:
            continue
        # A long silence counts in full only when the user was still there after it.
        s = nxt.ep - p.ep
        if s > 12 * 3600 and _dist(p, nxt) > 50:
            s = 12 * 3600
        if p.mode == 'plane' and nxt.mode == 'plane':
            continue
        if p.city:
            town[(p.city, p.state, p.country)] += s
        if p.country:
            country[p.country] += s
    # A flight logged with tracking off has a town but no dwell behind it.
    if not town:
        far = max(zip(away, pts), key=lambda x: x[0])[1]
        if far.city or far.state or far.country:
            town[(far.city or far.state or far.country, far.state, far.country)] = 1
    top = town.most_common(1)[0][0] if town else ('', '', '')
    return top[0], top[1] or top[2], [c for c, s in country.most_common() if s >= 1800][:6]


def _select(trips):
    """The chapters: the farthest and longest, each destination once, in order."""
    groups = {}
    for t in trips:
        key = t['title'] or f"{t['far_km']}:{t['start']}"
        g = groups.setdefault(key, dict(t, times=0))
        times = g['times'] + 1
        if t['score'] > g['score']:
            g = groups[key] = dict(t)
        g['times'] = times
    picked = sorted(groups.values(), key=lambda t: -t['score'])
    rare = [t for t in picked if t['times'] < _ROUTINE_TIMES]
    return sorted((rare or picked)[:_MAX_TRIPS], key=lambda t: t['start'])


def build(user, start, end):
    """The year's journey, or None without fixes or flights to draw.

    Returns ``(journey, where)``: ``journey`` is JSON-ready (see the keys below),
    and ``where(epoch)`` gives ``(lat, lon, town)`` at a moment, which Wrapped
    uses to place photos that carry no position of their own.
    """
    from .models import Flight
    from .tz_utils import aware_local

    start_ep, end_ep = start.timestamp(), end.timestamp()
    first = start.replace(tzinfo=None)
    n_days = (end - start).days + 1
    day_starts = [d for d in (aware_local(datetime(first.year, first.month, first.day) + timedelta(days=i)).timestamp()
                              for i in range(n_days)) if d < end_ep]

    flights = []
    for f in Flight.objects.filter(user=user, date__gte=start.date(), date__lt=end.date()):
        if None not in (f.dep_lat, f.dep_lon, f.arr_lat, f.arr_lon):
            dep, arr = _flight_time(f)
            if arr <= min(end_ep, timezone.now().timestamp()):   # booked is not flown
                flights.append((f, dep, arr))

    pts = _add_untracked_flights(_load(user, start, end, day_starts), flights)
    if len(pts) < 2:
        return None, lambda ep: None

    nights = _nights(pts, day_starts, start_ep, end_ep)
    bases = _bases(pts, nights)
    away = [min(km_between(p.lat, p.lon, b[0], b[1]) for b in bases) for p in pts]

    best = None
    for reach in _REACH_KM:
        cut = _cut_trips(pts, away, reach)
        if best is None or len(cut) > len(best[1]):
            best = (reach, cut)
        if len(cut) >= _WANT_TRIPS:
            break
    reach, cut = best

    # Nights slept somewhere else, by day index.
    out = [i for i, p in nights.items()
           if min(km_between(p.lat, p.lon, b[0], b[1]) for b in bases) > _BASE_RADIUS_KM]
    trips = []
    for a, b, far in cut:
        part, dist = pts[a:b + 1], away[a:b + 1]
        title, region, countries = _describe(part, dist, reach)
        slept = sum(1 for i in out if part[0].ep < day_starts[i] + 3 * 3600 < part[-1].ep)
        trips.append({
            'title': title, 'region': region, 'countries': countries,
            'start': int(part[0].ep), 'end': int(part[-1].ep),
            'nights': slept, 'far_km': round(far, 1),
            'km': round(sum(_dist(x, y) for x, y in zip(part, part[1:])), 1),
            'score': far * sqrt(slept + 0.5), '_r': (a, b, far),
        })
    chosen = _select(trips)
    for t in chosen:
        a, b, far = t.pop('_r')
        # At most 6 km, so the drives of a trip that began with a flight keep their shape.
        t['legs'], _kept = _legs(pts[a:b + 1], flights, max(_KEEP_KM, min(6.0, far / 80.0)))
        t.pop('score')
    chosen = [t for t in chosen if t['legs']]

    cells = Counter((round(p.lon * 50), round(p.lat * 50)) for p in pts if p.mode != 'plane')
    ground = [(d, p) for d, p in zip(away, pts) if p.mode != 'plane'] or list(zip(away, pts))
    far_d, far_p = max(ground, key=lambda x: x[0])
    north = max((p for _d, p in ground), key=lambda p: p.lat)
    south = min((p for _d, p in ground), key=lambda p: p.lat)

    def label(p):
        return {'name': p.city or p.state or p.country, 'country': p.country,
                'lat': round(p.lat, 3), 'lon': round(p.lon, 3)}

    journey = {
        'home': {'lat': round(bases[0][0], 3), 'lon': round(bases[0][1], 3), 'name': bases[0][2]},
        'trips': chosen,
        'trip_count': len(trips),
        'nights_away': len(out),
        'furthest': dict(label(far_p), km=round(far_d, 1), date=int(far_p.ep)),
        'north': label(north), 'south': label(south),
        'footprint': [[x / 50.0, y / 50.0] for (x, y), _n in cells.most_common(_FOOTPRINT_CELLS)],
    }

    eps = [p.ep for p in pts]

    def where(ep):
        i = bisect_right(eps, ep) - 1
        near = [p for p in pts[max(0, i):i + 2] if abs(p.ep - ep) < 86400]
        if not near:
            return None
        p = min(near, key=lambda p: abs(p.ep - ep))
        return p.lat, p.lon, p.city

    return journey, where
