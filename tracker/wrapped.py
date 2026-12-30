"""Roamly Wrapped: an animated, story-style recap of one calendar year.

``/wrapped/`` is the shelf of every year the user has points in;
``/wrapped/<year>/`` plays one (``tracker/wrapped.html`` with the scripts in
``static/tracker/wrapped/``). The player fetches ``/api/wrapped/<year>/`` for its
numbers so the cover can animate while the year is counted. A year of points is
a heavy walk (four passes over every fix), so it never runs on the request
thread: a cache miss starts a background thread and answers
``{"pending": true}`` (202), and the page polls until the payload is there.

A counted year is kept for ``_KEEP_S`` and served at once; past ``_fresh_s`` it is
served *and* recounted behind the scenes. In season (December and January) the
nightly snapshot counts it ahead of time (``prewarm``), and every page links to it
(``nav_state`` through the context processor).

The yearly summary email links here (``summary_email_tasks._send_period``).
See docs/claude/stats.md.
"""
import logging
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)

EARTH_KM = 40075.0
MOON_KM = 384400.0
_CACHE_VER = 'v2'
_KEEP_S = 90 * 86400


def default_year(today=None):
    """December shows the year nearly done; otherwise the last full year."""
    today = today or timezone.localdate()
    return today.year if today.month == 12 else today.year - 1


def in_season(today=None):
    """December and January, when the year is on everyone's mind."""
    return (today or timezone.localdate()).month in (12, 1)


def _bounds(year):
    from .tz_utils import aware_local
    return aware_local(datetime(year, 1, 1)), aware_local(datetime(year + 1, 1, 1))


def _mode_label(mode):
    return {
        'walking': 'Walking', 'walk': 'Walking', 'running': 'Running', 'cycling': 'Cycling',
        'bike': 'Cycling', 'cycle': 'Cycling', 'driving': 'Driving', 'car': 'Driving',
        'vehicle': 'On the road', 'bus': 'Bus', 'train': 'Train',
        'rail': 'Train', 'subway': 'Subway', 'tram': 'Tram', 'ferry': 'Ferry', 'boat': 'Boat',
        'plane': 'Flying', 'flight': 'Flying', 'stationary': 'Still', 'still': 'Still',
    }.get((mode or '').lower(), (mode or 'Other').replace('_', ' ').title())


# A playful title from the main way the year was travelled.
_PERSONAS = {
    'Walking': ('The Wanderer', 'Your own two feet did the heavy lifting.'),
    'Running': ('The Pacesetter', 'You covered ground at a run.'),
    'Cycling': ('The Free Wheeler', 'Two wheels, many miles.'),
    'Driving': ('The Road Tripper', 'The open road was your second home.'),
    'On the road': ('The Road Tripper', 'The open road was your second home.'),
    'Bus': ('The Commuter', 'You let someone else do the driving.'),
    'Train': ('The Rail Rider', 'Window seat, rails humming.'),
    'Subway': ('The Underground Explorer', 'You knew the lines by heart.'),
    'Flying': ('The Jet Setter', 'Your year happened at 35,000 feet.'),
    'Ferry': ('The Sailor', 'Out on the water.'),
    'Boat': ('The Sailor', 'Out on the water.'),
}


def _persona(modes, journey, new_countries):
    """The travel type. What the year was *about* wins over how it was travelled."""
    away = (journey or {}).get('nights_away', 0)
    top = modes[0]['mode'] if modes else ''
    if away >= 100:
        title, line = 'The Nomad', f'You slept away from home {away} nights.'
    elif len(new_countries) >= 3:
        title, line = 'The Trailblazer', f'{len(new_countries)} countries you had never set foot in.'
    elif journey and away < 3 and journey['furthest']['km'] < 40:
        title, line = 'The Local Legend', 'Nobody knows your corner of the map better.'
    elif top:
        title, line = _PERSONAS.get(top, ('The Explorer', 'You got around every way there is.'))
    else:
        return None
    return {'title': title, 'line': line, 'mode': top}


# (km, what it is as long as). The one the year covers most neatly is quoted.
_YARDSTICKS = [
    (42.195, 'marathon', 'marathons'),
    (344.0, 'trip from London to Paris', 'trips from London to Paris'),
    (3940.0, 'Route 66', 'Route 66s, end to end'),
    (6650.0, 'length of the Nile', 'lengths of the Nile'),
    (21196.0, 'Great Wall of China', 'Great Walls of China'),
]


def _yardstick(km):
    """``{'times', 'what'}``: a length people can picture, 2 to 60 of them."""
    best = None
    for size, _one, many in _YARDSTICKS:
        n = km / size
        if 2 <= n <= 60:
            best = {'times': round(n, 1) if n < 10 else round(n), 'what': many}
    return best


def _untracked_flights(flights, hourly):
    """Kilometres flown with tracking off, as ``{'YYYY-MM-DD HH': km}``. The logged
    flight knows how far it went; the points around it do not."""
    out = defaultdict(float)
    for f in flights:
        km = f['distance_km'] or 0
        dep = f['actual_dep'] or f['sched_dep']
        if dep:
            arr = f['actual_arr'] or f['sched_arr'] or dep + timedelta(hours=km / 800 + 0.5)
            # A tracker that slept through it can book the whole jump on its first fix after.
            lo, hi = (timezone.localtime(t).strftime('%Y-%m-%d %H')
                      for t in (dep - timedelta(hours=1), arr + timedelta(hours=6)))
            key = timezone.localtime(dep).strftime('%Y-%m-%d %H')
        else:
            lo, hi, key = f"{f['date']} 00", f"{f['date'] + timedelta(days=1)} 23", f"{f['date']} 12"
        if km and sum(v for k, v in hourly.items() if lo <= k <= hi) < km / 2:
            out[key] += km
    return out


def _rhythm(hourly):
    """When the user moved, from ``{'YYYY-MM-DD HH': km}``: share by weekday and
    by hour, the busiest of each, and the longest run of days on the move."""
    week, hours, days = [0.0] * 7, [0.0] * 24, defaultdict(float)
    for key, km in hourly.items():
        d = date.fromisoformat(key[:10])
        week[d.weekday()] += km
        hours[int(key[11:13])] += km
        days[d] += km
    total = sum(week)
    if not total:
        return None
    # The three busiest hours in a row, so one long drive at 04:00 doesn't name the year.
    window = max(range(24), key=lambda h: sum(hours[(h + i) % 24] for i in range(3)))
    streak = best = 0
    end = prev = None
    for d in sorted(d for d, km in days.items() if km > 0.05):
        streak = streak + 1 if prev and d - prev == timedelta(days=1) else 1
        if streak > best:
            best, end = streak, d
        prev = d
    return {
        'week': [round(v / total, 4) for v in week],
        'hours': [round(v / total, 4) for v in hours],
        'top_day': max(range(7), key=lambda i: week[i]),
        'top_hour': (window + 1) % 24,
        'streak': best,
        'streak_end': end.isoformat() if end else None,
    }


def _last_year_km(user, year):
    """The year before's distance or None, from the nightly snapshot's daily
    distances: counting a second year here would double the work."""
    return _snapshot_years(user).get(year - 1, {}).get('km')


def _snapshot_years(user):
    """{year: {'km', 'days'}} from the nightly StatsSnapshot, {} before the first one."""
    from .models import StatsSnapshot
    dist = (StatsSnapshot.objects.filter(user=user)
            .values_list('stats_json__distance', flat=True).first()) or {}
    out = {}
    for day, km in zip(dist.get('days') or [], dist.get('distances') or []):
        y = out.setdefault(int(day[:4]), {'km': 0.0, 'days': 0})
        y['km'] += km
        y['days'] += km > 0.05
    return out


def _new_towns(user, qs, start):
    """(how many towns the user had never been to before, a few of them)."""
    from django.db.models import Count
    from .flight_points import exclude_flight_import
    from .models import Location
    here = {(c, n): k for c, n, k in exclude_flight_import(qs).exclude(city='').order_by()
            .values_list('city', 'country').annotate(k=Count('id')).values_list('city', 'country', 'k')}
    if not here:
        return 0, []
    before = set(exclude_flight_import(Location.objects.filter(device__user=user, timestamp__lt=start))
                 .filter(city__in={c for c, _n in here}).order_by()
                 .values_list('city', 'country').distinct())
    if not before:
        return 0, []   # the first year on Roamly: every town would be "new"
    new = sorted((k for k in here if k not in before), key=lambda k: -here[k])
    return len(new), [c for c, _n in new[:6]]


def _town(label):
    """'Lisbon, Lisbon' is just Lisbon."""
    city, _, region = label.partition(', ')
    return city if city == region else label


def _movement(user, start, end):
    """Steps and recorded activities, or None when the user has neither."""
    from django.db.models import Sum
    from django.db.models.functions import TruncDate
    from .models import Activity, HealthSample
    # Several apps log the same walk; per day the source with the most steps
    # stands for all of them (the rule of HealthSample's docstring).
    days = {}
    for d, _src, n in (HealthSample.objects.filter(user=user, kind='steps', start_time__gte=start, start_time__lt=end)
                       .annotate(d=TruncDate('start_time')).values_list('d', 'source')
                       .annotate(n=Sum('value')).values_list('d', 'source', 'n')):
        days[d] = max(days.get(d, 0), n or 0)
    acts = list(Activity.objects.filter(user=user, start_time__gte=start, start_time__lt=end)
                .values_list('kind', 'distance_km', 'elevation_gain_m'))
    if not days and not acts:
        return None
    best = max(days, key=days.get) if days else None
    return {
        'steps': round(sum(days.values())),
        'best_steps': {'date': best.isoformat(), 'steps': round(days[best])} if best else None,
        'activities': len(acts),
        'activity_km': round(sum(a[1] or 0 for a in acts), 1),
        'climb_m': round(sum(a[2] or 0 for a in acts)),
        'kinds': [{'kind': k, 'n': n} for k, n in Counter(a[0] for a in acts).most_common(4)],
    }


def build_payload(user, year):
    """Every number the Wrapped page shows for ``user`` in ``year``."""
    from .flight_points import exclude_flight_import
    from .models import Flight, JournalEntry, Location
    from . import wrapped_journey, wrapped_photos
    from .summary_email_tasks import (_format_distance, _named_places, _period_visits, _top_cities,
                                      _top_places)
    from .views import (_compute_distance_from_qs, _compute_overview_from_qs,
                        _compute_transport_breakdown_from_qs)

    start, end = _bounds(year)
    qs = Location.objects.filter(device__user=user, timestamp__gte=start, timestamp__lt=end)
    overview = _compute_overview_from_qs(qs, user)
    profile = getattr(user, 'profile', None)
    unit_pref = getattr(profile, 'distance_unit', '') if profile else ''
    name = (user.first_name or user.username or '').strip()
    if not overview['total_points']:
        return {'year': year, 'empty': True, 'name': name}

    # Hourly, so one pass gives the days, the weekday and the hour of day.
    dist = _compute_distance_from_qs(qs, 'hourly')
    hourly = dict(zip(dist['days'], dist['distances']))
    flights = list(Flight.objects.filter(user=user, date__gte=date(year, 1, 1),
                                         date__lte=min(date(year, 12, 31), timezone.localdate()))
                   .values('date', 'sched_dep', 'sched_arr', 'actual_dep', 'actual_arr',
                           'dep_iata', 'arr_iata', 'dep_city', 'arr_city', 'distance_km', 'airline_name'))
    unseen = _untracked_flights(flights, hourly)
    unseen_km = sum(unseen.values())
    total_km = dist['total_km'] + unseen_km
    daily = defaultdict(float)
    for part in (hourly, unseen):
        for key, km in part.items():
            daily[key[:10]] += km
    dist_value, dist_unit = _format_distance(total_km, unit_pref)
    to_unit = (dist_value / total_km) if total_km else 1.0

    months = [0.0] * 12
    biggest = None
    day_marks = []   # day-of-year (0-based) of every day with real movement
    jan1 = date(year, 1, 1)
    for day, km in sorted(daily.items()):
        months[int(day[5:7]) - 1] += km
        if km > 0.05:
            try:
                day_marks.append((date.fromisoformat(day) - jan1).days)
            except ValueError:
                pass
        if biggest is None or km > biggest[1]:
            biggest = (day, km)
    active_days = sum(1 for km in daily.values() if km > 0.05)
    days_in_year = (date(year + 1, 1, 1) - date(year, 1, 1)).days

    ground = exclude_flight_import(qs).exclude(country='')
    country_points = Counter(dict(
        (c, n) for c, n in _count_by(ground, 'country')
    ))
    countries = [c for c, _n in country_points.most_common()]
    earlier = set(
        exclude_flight_import(Location.objects.filter(device__user=user, timestamp__lt=start))
        .filter(country__in=countries).values_list('country', flat=True).distinct()
    ) if countries else set()
    new_countries = [c for c in countries if c not in earlier]

    transport = _compute_transport_breakdown_from_qs(qs)
    modes = []
    rows = list(transport.get('modes', []))
    if unseen_km:
        plane = next((m for m in rows if _mode_label(m['mode']) == 'Flying'), {'mode': 'plane', 'km': 0, 'hours': 0})
        rows = [m for m in rows if m is not plane] + [dict(plane, km=plane['km'] + unseen_km)]
    for m in sorted(rows, key=lambda m: -m['km']):
        label = _mode_label(m['mode'])
        if label == 'Still' or m['km'] < 0.5:
            continue
        modes.append({'mode': label, 'distance': round(m['km'] * to_unit, 1), 'hours': m['hours']})
    visits = _period_visits(user, start, end)
    # Everyone's most-visited place is their bed, so Home is named and then left out.
    top_places = [p for p in _top_places(visits, limit=6, places=_named_places(user)) if p[0] != 'Home'][:5]
    airports = {f['dep_iata'] for f in flights if f['dep_iata']} | {f['arr_iata'] for f in flights if f['arr_iata']}
    flown_km = sum(f['distance_km'] or 0 for f in flights)
    longest = max(flights, key=lambda f: f['distance_km'] or 0) if flights else None

    entries = JournalEntry.objects.filter(user=user, date__year=year).values_list('body', 'quick_note', 'mood', 'is_favorite')
    words = 0
    moods = Counter()
    n_entries = 0
    favs = 0
    for body, quick, mood, fav in entries.iterator():
        n_entries += 1
        words += len((body or '').split()) + len((quick or '').split())
        if mood:
            moods[mood] += 1
        if fav:
            favs += 1

    journey, where = None, lambda ep: None
    photos = {'total': 0, 'items': []}
    try:
        journey, where = wrapped_journey.build(user, start, end)
    except Exception:
        # The map is the garnish: the numbers still make a story without it.
        logger.exception('Wrapped journey for %s, user %s failed', year, user.id)
    try:
        photos = wrapped_photos.collect(user, start, end, where, (journey or {}).get('trips') or [])
    except Exception:
        logger.exception('Wrapped photos for %s, user %s failed', year, user.id)
    if journey:
        for t in journey['trips']:
            t['distance'] = round(t['km'] * to_unit)
            t['far'] = round(t['far_km'] * to_unit)
        journey['furthest']['distance'] = round(journey['furthest']['km'] * to_unit)

    new_towns, new_town_names = _new_towns(user, qs, start)
    moved = _movement(user, start, end)
    if moved:
        moved['activity_distance'] = round(moved.pop('activity_km') * to_unit)
    last_km = _last_year_km(user, year)

    best_month = max(range(12), key=lambda i: months[i]) if any(months) else None
    return {
        'year': year,
        'empty': False,
        'name': name,
        'unit': dist_unit,
        'distance': round(dist_value, 1),
        # Part of `distance`: flights known only from the flight log.
        'untracked_flown': round(unseen_km * to_unit),
        'earth_laps': round(total_km / EARTH_KM, 2),
        'moon_share': round(total_km / MOON_KM, 3),
        'points': overview['total_points'],
        'active_days': active_days,
        'day_marks': day_marks,
        'days_in_year': days_in_year,
        'months': [round(m * to_unit, 1) for m in months],
        'best_month': best_month,
        'biggest_day': {'date': biggest[0], 'distance': round(biggest[1] * to_unit, 1)} if biggest else None,
        'countries': countries[:24],
        'country_count': len(countries),
        'new_countries': new_countries[:12],
        'cities': overview['cities'],
        'states': overview['states'],
        'top_cities': [{'name': _town(n), 'time': t} for n, t in _top_cities(user, start, end, limit=5)],
        'top_places': [{'name': n, 'time': t} for n, t in top_places],
        'modes': modes[:5],
        'persona': _persona(modes, journey, new_countries),
        'yardstick': _yardstick(total_km),
        # Against last year, when last year was tracked enough to compare with. The
        # snapshot leaves untracked flights out, so a year with some has no fair match.
        'last_year': (round((total_km / last_km - 1) * 100) if last_km and last_km > 50 and not unseen_km else None),
        'rhythm': _rhythm(hourly),
        'new_towns': new_towns,
        'new_town_names': new_town_names,
        'moved': moved,
        'journey': journey,
        'photos': photos['items'],
        'photo_count': photos['total'],
        'flights': {
            'count': len(flights),
            'distance': round(flown_km * to_unit),
            'airports': len(airports),
            'longest': ({'from': longest['dep_city'] or longest['dep_iata'], 'to': longest['arr_city'] or longest['arr_iata'],
                         'distance': round((longest['distance_km'] or 0) * to_unit)} if longest and longest['distance_km'] else None),
        },
        'journal': {
            'entries': n_entries,
            'words': words,
            'favorites': favs,
            'mood': moods.most_common(1)[0][0] if moods else '',
        },
    }


def _count_by(qs, field):
    from django.db.models import Count
    return qs.values_list(field).annotate(n=Count('id')).order_by('-n').values_list(field, 'n')


def _key(user_id, year):
    return f'wrapped:{_CACHE_VER}:{user_id}:{year}'


def _fresh_s(year):
    """How long a counted year is served without being counted again."""
    return 3600 if year >= timezone.localdate().year else 86400


def _check_year(year):
    this = timezone.localdate().year
    if year < 1990 or year > this:
        raise Http404('No such year')


def _compute(user_id, year):
    """Fill the cache for one user's year (runs on a background thread)."""
    from django.contrib.auth import get_user_model
    from .tz_utils import user_timezone

    key = _key(user_id, year)
    try:
        user = get_user_model().objects.select_related('profile').get(pk=user_id)
        with user_timezone(user):
            data = build_payload(user, year)
        cache.set(key, {'at': time.time(), 'data': data}, _KEEP_S)
    except Exception:
        logger.exception('Wrapped %s for user %s failed', year, user_id)
        cache.set(key + ':err', True, 60)
    finally:
        cache.delete(key + ':busy')


def _spawn(user_id, year):
    from .scheduler_utils import db_thread
    db_thread(_compute, args=(user_id, year), name=f'wrapped-{user_id}-{year}').start()


def _kick(user_id, year):
    """Count a year in the background unless that is already happening. One worker
    per user and year; the lock outlives a stuck thread by at most 10 minutes."""
    if cache.add(_key(user_id, year) + ':busy', True, 600):
        _spawn(user_id, year)


def prewarm(user_id):
    """In season, count the year being wrapped so it opens at once. Called at the
    end of the nightly snapshot, on its thread and under its per-user lock."""
    if not in_season():
        return
    year = default_year()
    if has_points(user_id, year) and cache.add(_key(user_id, year) + ':busy', True, 600):
        _compute(user_id, year)


def has_points(user_id, year):
    """Whether the user recorded anything that year. An index seek, kept a few
    hours; asked on every page in season."""
    key = f'wrapped:has:{user_id}:{year}'
    found = cache.get(key)
    if found is None:
        from .models import Device, Location
        start, end = _bounds(year)
        found = any(Location.objects.filter(device_id=d, timestamp__gte=start, timestamp__lt=end).exists()
                    for d in Device.objects.filter(user_id=user_id).values_list('id', flat=True))
        cache.set(key, found, 6 * 3600 if found else 900)
    return found


def nav_state(user):
    """``{'year': y}`` while there is a Wrapped to announce to this user, else None.
    Drives the banner and the "New" mark in the navigation."""
    if not in_season():
        return None
    year = default_year()
    return {'year': year} if has_points(user.id, year) else None


def _shelf(user):
    """Every year with points, newest first, with what is known without counting it:
    the distance and days out from the nightly snapshot, and the rest once that
    year's Wrapped has been counted."""
    from .models import Device, Location
    from .summary_email_tasks import _format_distance

    first = None
    for dev in Device.objects.filter(user=user).values_list('id', flat=True):
        ts = (Location.objects.filter(device_id=dev).order_by('timestamp')
              .values_list('timestamp', flat=True).first())
        if ts and (first is None or ts < first):
            first = ts
    if first is None:
        return []
    this = timezone.localdate().year
    # A year in progress joins the shelf in December, when its Wrapped comes out.
    newest = default_year()
    snap = _snapshot_years(user)
    unit = getattr(getattr(user, 'profile', None), 'distance_unit', '') or ''
    years = range(newest, max(1990, timezone.localtime(first).year) - 1, -1)
    cached = cache.get_many([_key(user.id, y) for y in years])
    out = []
    for y in years:
        if not has_points(user.id, y):
            continue
        data = (cached.get(_key(user.id, y)) or {}).get('data') or {}
        row = {'year': y, 'now': y == this}
        if y in snap:
            value, label = _format_distance(snap[y]['km'], unit)
            row.update(distance=f'{round(value):,}', unit=label, days=snap[y]['days'])
        if data and not data.get('empty'):
            trips = (data.get('journey') or {}).get('trips') or []
            row.update(
                distance=f"{round(data['distance']):,}", unit=data['unit'], days=data['active_days'],
                countries=data['country_count'], persona=(data.get('persona') or {}).get('title', ''),
                trips=[t['title'] for t in sorted(trips, key=lambda t: -t['far_km']) if t['title']][:3],
                lines=[leg['c'] for t in trips for leg in t['legs']])
        out.append(row)
    return out


@login_required
def wrapped_shelf_view(request):
    shelf = _shelf(request.user)
    # One uncounted year a visit: its poster has its own routes the next time.
    missing = next((r['year'] for r in shelf if 'countries' not in r), None)
    if missing:
        _kick(request.user.id, missing)
    return render(request, 'tracker/wrapped_shelf.html', {
        'latest': shelf[0] if shelf else None,
        'earlier': shelf[1:],
        'lines': {str(r['year']): r['lines'] for r in shelf if r.get('lines')},
        'next_year': default_year() + 1,
        'in_season': in_season(),
    })


@login_required
def wrapped_view(request, year):
    from .views import _user_basemaps
    _check_year(year)
    # Satellite for the flight, or whatever this instance offers instead.
    maps = _user_basemaps(request)
    pick = next((b for b in maps if b['id'] == 'Satellite'), maps[0] if maps else None)
    return render(request, 'tracker/wrapped.html', {
        'year': year, 'standalone': True,
        'basemap': {'id': pick['id'], 'style': pick['style']} if pick else None,
    })


def _for_request(request, data):
    """The cached payload as this browser may see it: journal photos (and the
    titles they carry) stay behind the journal lock."""
    from . import journal_lock
    photos = data.get('photos') or []
    if any(p['src'] == 'journal' for p in photos) and not journal_lock.is_unlocked(request, touch=False):
        return dict(data, photos=[p for p in photos if p['src'] != 'journal'], photos_locked=True)
    return data


@login_required
@require_GET
def wrapped_api(request, year):
    _check_year(year)
    key = _key(request.user.id, year)
    hit = cache.get(key)
    if hit is None:
        if cache.get(key + ':err'):
            return JsonResponse({'error': 'Your year could not be counted just now.'}, status=500)
        _kick(request.user.id, year)
        hit = cache.get(key)   # there already when the work ran inline (tests)
        if hit is None:
            return JsonResponse({'pending': True}, status=202)
    elif time.time() - hit['at'] > _fresh_s(year):
        _kick(request.user.id, year)
    return JsonResponse(_for_request(request, hit['data']))
