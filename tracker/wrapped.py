"""Roamly Wrapped: an animated, story-style recap of one calendar year.

``/wrapped/`` (last year, or this year in December) and ``/wrapped/<year>/``
render ``tracker/wrapped.html``, a full-screen slide show; the page fetches
``/api/wrapped/<year>/`` for its numbers so the intro can animate while the
year is counted. A year of points is a heavy walk (three passes over every
fix), so it never runs on the request thread: a cache miss starts a background
thread and answers ``{"pending": true}`` (202), and the page polls until the
payload is cached (a past year for a day, the current year for an hour).

The yearly summary email links here (``summary_email_tasks._send_period``).
See docs/claude/stats.md.
"""
import logging
from collections import Counter
from datetime import date, datetime

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)

EARTH_KM = 40075.0
MOON_KM = 384400.0
_CACHE_VER = 'v1'


def default_year(today=None):
    """December shows the year nearly done; otherwise the last full year."""
    today = today or timezone.localdate()
    return today.year if today.month == 12 else today.year - 1


def _bounds(year):
    from .tz_utils import aware_local
    return aware_local(datetime(year, 1, 1)), aware_local(datetime(year + 1, 1, 1))


def _mode_label(mode):
    return {
        'walking': 'Walking', 'walk': 'Walking', 'running': 'Running', 'cycling': 'Cycling',
        'bike': 'Cycling', 'driving': 'Driving', 'car': 'Driving', 'bus': 'Bus', 'train': 'Train',
        'rail': 'Train', 'subway': 'Subway', 'tram': 'Tram', 'ferry': 'Ferry', 'boat': 'Boat',
        'plane': 'Flying', 'flight': 'Flying', 'stationary': 'Still',
    }.get((mode or '').lower(), (mode or 'Other').replace('_', ' ').title())


# A playful title from the main way the year was travelled.
_PERSONAS = {
    'Walking': ('The Wanderer', 'Your own two feet did the heavy lifting.'),
    'Running': ('The Pacesetter', 'You covered ground at a run.'),
    'Cycling': ('The Free Wheeler', 'Two wheels, many miles.'),
    'Driving': ('The Road Tripper', 'The open road was your second home.'),
    'Bus': ('The Commuter', 'You let someone else do the driving.'),
    'Train': ('The Rail Rider', 'Window seat, rails humming.'),
    'Subway': ('The Underground Explorer', 'You knew the lines by heart.'),
    'Flying': ('The Jet Setter', 'Your year happened at 35,000 feet.'),
    'Ferry': ('The Sailor', 'Out on the water.'),
}


def build_payload(user, year):
    """Every number the Wrapped page shows for ``user`` in ``year``."""
    from .flight_points import exclude_flight_import
    from .models import Flight, JournalEntry, Location
    from .summary_email_tasks import _format_distance, _period_visits, _top_cities, _top_places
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

    dist = _compute_distance_from_qs(qs, 'daily')
    total_km = dist['total_km']
    dist_value, dist_unit = _format_distance(total_km, unit_pref)
    to_unit = (dist_value / total_km) if total_km else 1.0

    months = [0.0] * 12
    biggest = None
    day_marks = []   # day-of-year (0-based) of every day with real movement
    jan1 = date(year, 1, 1)
    for day, km in zip(dist['days'], dist['distances']):
        months[int(day[5:7]) - 1] += km
        if km > 0.05:
            try:
                day_marks.append((date.fromisoformat(day) - jan1).days)
            except ValueError:
                pass
        if biggest is None or km > biggest[1]:
            biggest = (day, km)
    active_days = sum(1 for km in dist['distances'] if km > 0.05)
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
    for m in transport.get('modes', []):
        label = _mode_label(m['mode'])
        if label == 'Still' or m['km'] < 0.5:
            continue
        modes.append({'mode': label, 'distance': round(m['km'] * to_unit, 1), 'hours': m['hours']})
    persona = None
    if modes:
        top = modes[0]['mode']
        title, line = _PERSONAS.get(top, ('The Explorer', 'You got around every way there is.'))
        persona = {'title': title, 'line': line, 'mode': top}

    visits = _period_visits(user, start, end)
    flights = list(Flight.objects.filter(user=user, date__gte=date(year, 1, 1), date__lt=date(year + 1, 1, 1))
                   .values('dep_iata', 'arr_iata', 'dep_city', 'arr_city', 'distance_km', 'airline_name'))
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

    best_month = max(range(12), key=lambda i: months[i]) if any(months) else None
    return {
        'year': year,
        'empty': False,
        'name': name,
        'unit': dist_unit,
        'distance': round(dist_value, 1),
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
        'top_cities': [{'name': n, 'time': t} for n, t in _top_cities(user, start, end, limit=5)],
        'top_places': [{'name': n, 'time': t} for n, t in _top_places(visits, limit=5)],
        'modes': modes[:5],
        'persona': persona,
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


def _cache_key(user, year):
    return f'wrapped:{_CACHE_VER}:{user.id}:{year}'


def _check_year(year):
    this = timezone.localdate().year
    if year < 1990 or year > this:
        raise Http404('No such year')


@login_required
def wrapped_view(request, year=None):
    if year is None:
        return redirect('tracker:wrapped_year', year=default_year())
    _check_year(year)
    return render(request, 'tracker/wrapped.html', {'year': year, 'standalone': True})


def _compute(user_id, year):
    """Fill the cache for one user's year (runs on a background thread)."""
    from django.contrib.auth import get_user_model
    from .tz_utils import user_timezone

    key = f'wrapped:{_CACHE_VER}:{user_id}:{year}'
    try:
        user = get_user_model().objects.select_related('profile').get(pk=user_id)
        with user_timezone(user):
            data = build_payload(user, year)
            current = year >= timezone.localdate().year
        cache.set(key, data, 3600 if current else 86400)
    except Exception:
        logger.exception('Wrapped %s for user %s failed', year, user_id)
        cache.set(key + ':err', True, 60)
    finally:
        cache.delete(key + ':busy')


def _spawn(user_id, year):
    from .scheduler_utils import db_thread
    db_thread(_compute, args=(user_id, year), name=f'wrapped-{user_id}-{year}').start()


@login_required
@require_GET
def wrapped_api(request, year):
    _check_year(year)
    key = _cache_key(request.user, year)
    data = cache.get(key)
    if data is None:
        if cache.get(key + ':err'):
            return JsonResponse({'error': 'Your year could not be counted just now.'}, status=500)
        # One worker per user and year; the lock outlives a stuck thread by at most 10 minutes.
        if cache.add(key + ':busy', True, 600):
            _spawn(request.user.id, year)
            data = cache.get(key)   # set already when the work ran inline (tests)
        if data is None:
            return JsonResponse({'pending': True}, status=202)
    return JsonResponse(data)
