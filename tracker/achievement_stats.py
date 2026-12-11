"""What each Achievements stat means (``/achievements/stat/<slug>/``).

Every tile, record and card on the Achievements page, and every badge, opens a
detail page: the spotlight map first when the stat is geographic, then what the
number means, how it is computed and what it leaves out. This module is the one
place that text lives; the page matches a tile to an entry by its on-screen title
(``labels``, lower case), and a badge by ``badge-<id>``.

An entry:

  title    heading of the detail page
  group    badge group id (achievement_defs.GROUPS) for the back-link
  labels   lower-case on-screen titles that open this entry
  meaning  plain-language definition
  how      how the scan computes it
  caveats  what it does not count (optional)
  value    ``(payload.path, kind, unit)``: a headline number read from the stored
           snapshot; kind is count | km | kmh | m | text
  map      ``(kind, set)`` for the spotlight map (``towns`` with ``?set=…``, or a
           Nature/POI kind), or None
  link     ``(url, text)`` to the page that holds the raw data, or None
  badges   badge ids this stat feeds
"""
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.http import require_GET

from . import achievement_defs as defs


def S(slug, title, group, labels, meaning, how, caveats='', value=None, map=None, link=None, badges=()):
    return slug, {
        'slug': slug, 'title': title, 'group': group, 'labels': tuple(labels), 'meaning': meaning,
        'how': how, 'caveats': caveats, 'value': value, 'map': map, 'link': link, 'badges': tuple(badges),
    }


_FLIGHT_NOTE = ('Flying over a place is not visiting it: fixes recorded at flight speed are held back until '
                'the run ends and then dropped, unless it was a train. Imported flight tracks never count.')

STATS = dict([
    # ── Explorer ────────────────────────────────────────────────────────────
    S('countries', 'Countries', 'explorer', ['countries', 'countries visited'],
      'The countries you have set foot in.',
      'Each recorded point is matched to a country outline (the point-in-polygon label stored when it was '
      'geocoded). A country counts once it has a point that was not flown over.',
      _FLIGHT_NOTE, value=('explorer.countries_v', 'count', 'countries'),
      map=('countries', ''), link=('/stats/', 'Open Stats'), badges=('countries',)),
    S('us-states', 'US states', 'explorer', ['us states', 'by state'],
      'The US states (and DC) you have been in, with how many of each state\'s towns, townships and counties '
      'you have collected.',
      'Same point-in-polygon matching as countries, against US state outlines. The per-state table counts '
      'towns, county subdivisions and counties whose outline contains at least one of your points.',
      _FLIGHT_NOTE, value=('explorer.us.states_v', 'count', 'states'),
      map=('states', ''), badges=('us_states', 'home_state_pct')),
    S('us-counties', 'US counties', 'explorer', ['us counties'],
      'US counties you have been inside.',
      'About 220 m grid cells of your history are intersected with county outlines. The percentage is of all '
      'counties loaded in Roamly (an admin loads them under Admin panel, Downloads, Region Boundaries).',
      _FLIGHT_NOTE, value=('explorer.us.counties_v', 'count', 'counties'),
      map=('counties', ''), badges=('us_counties',)),
    S('us-towns', 'US towns', 'explorer', ['us towns'],
      'Incorporated places and county subdivisions (townships, towns) in the US that you have been inside.',
      'Same grid-cell matching as counties, against town outlines. Towns with no outline loaded cannot be '
      'drawn on the map or counted in the percentage.',
      _FLIGHT_NOTE, value=('collector.total', 'count', 'towns'),
      map=('towns', ''), badges=('towns',)),
    S('regions-abroad', 'Regions abroad', 'explorer', ['regions', 'districts', 'municipalities', 'unlock regions abroad'],
      'Provinces, districts and municipalities in countries outside the US.',
      'Once you spend more than 7 days in a country, Roamly downloads its regions (geoBoundaries ADM1-ADM3) and '
      'matches your points to them the same way as US counties.',
      '', map=('regions', ''), badges=('regions_abroad',)),
    S('cells', 'Distinct squares', 'explorer', ['distinct squares', 'cartographer'],
      'Different ~110 m squares of the world you have stood in.',
      'Each point is snapped to a grid; each distinct grid square counts once, however often you return.',
      '', value=('metrics.cells', 'count', 'squares'), badges=('cells',)),
    # ── Roads ───────────────────────────────────────────────────────────────
    S('road-coverage', 'Road coverage', 'roads',
      ['distinct road travelled', 'by road type', 'most complete towns', 'most complete counties',
       'big towns you have barely explored', 'completionist'],
      'How much of the mapped road network inside the towns and counties you have visited you have driven, '
      'walked or ridden.',
      'Roads in visited towns/counties are sampled every 25 m, each sample weighted by its share of the road\'s '
      'length so totals are true kilometres. A sample counts as travelled when one of your short, plausible hops '
      '(at most 120 s apart, 5 m to 2 km, no flights) passes within about 25 m.',
      'The percentages are of the roads Roamly has mapped. Road data is only downloaded around places you have '
      'travelled, so a town you only passed through has few roads loaded.',
      badges=('road_km', 'completionist', 'motorway', 'backroads')),
    # ── Speed & distance ────────────────────────────────────────────────────
    S('top-speed', 'Top ground speed', 'distance', ['top ground speed', 'fastest by way of travel'],
      'The fastest you have moved on the ground.',
      'The median of a 5-fix window, every fix within 30 m accuracy, and the window\'s own displacement must cover '
      'at least half the claimed speed. The record is picked after the whole pass, outside every airborne window '
      'and logged flight, and capped at 100 m/s.',
      'A parked phone\'s Doppler glitches and takeoff or landing rolls are deliberately ignored, so this is lower '
      'than a raw maximum.', badges=('max_speed',)),
    S('odometer', 'Distance travelled', 'distance',
      ['odometer', 'distance by travel type', 'time by travel type', 'travel types', 'longest time on the move'],
      'Everything you have travelled, and how it splits between walking, cycling, driving and other modes.',
      'Summed from consecutive recorded points with the same gating Stats uses, so the two pages agree. Travel '
      'types reuse the transport detection already stored on your points.',
      'Gaps in tracking are not bridged, so a day the phone was off adds nothing.',
      value=('metrics.total_km', 'km', ''), badges=('total_km', 'walk_km', 'cycle_km', 'best_day', 'move_streak')),
    # ── Extremes ────────────────────────────────────────────────────────────
    S('compass', 'Compass extremes', 'distance', ['compass', 'hemispheres & lines', 'home radius'],
      'The northernmost, southernmost, easternmost and westernmost points you have recorded, how far from home '
      'you have been, and which hemispheres and lines you have crossed.',
      'The extremes are taken from your recorded points; "home" is the ~220 m square where you most often slept '
      '(00:00-05:00 local). Crossings count the Equator, the Tropics, the polar circles and the date line.',
      _FLIGHT_NOTE, badges=('far_home', 'hemispheres', 'crossings', 'timezones')),
    S('altitude', 'Altitude', 'climber', ['up, down and away', 'highest point reached'],
      'The highest and lowest ground you have been on.',
      'Altitude readings from accurate fixes only (flights excluded), taken from the recorded points.',
      '', badges=('highest',)),
    # ── Regulars ────────────────────────────────────────────────────────────
    S('regulars', 'Your regulars', 'regulars',
      ['the store you go to most', 'stores', 'groceries', 'cafés', 'food', 'bars', 'fuel',
       'most-visited places overall', 'your own places'],
      'The named places you stop at most.',
      'Counted from your Visits (stays) matched to named places. The category (café, fuel, grocery...) is guessed '
      'from the place\'s name, since the stored category is only the map tag key.',
      '', link=('/visits/', 'Open Visits'), badges=('pois', 'regulars', 'top_store', 'new_places_year')),
    S('chains', 'Chains', 'regulars', ['chains you have hopped between', 'chain loyalty'],
      'Brands you have visited in many different places.',
      'Visited place names are grouped by brand name; each distinct branch counts once.',
      '', badges=('chain',)),
    S('commute', 'Commute', 'journeys', ['commute king'],
      'Your most common trip.',
      'Journeys are grouped by their start and end place; the biggest group is your commute.',
      '', badges=('commute',)),
    # ── Rhythm ──────────────────────────────────────────────────────────────
    S('days-tracked', 'Days tracked', 'rhythm', ['days tracked', 'longest tracking streak'],
      'How many days you have recorded and your longest unbroken run.',
      'A day counts when it has at least one recorded point, in your own time zone.',
      '', value=('metrics.days_tracked', 'count', 'days'), badges=('days_tracked', 'track_streak')),
    S('rhythm', 'Your rhythm', 'rhythm',
      ['when you move', 'weekdays vs weekends', 'early bird', 'night owl'],
      'When in the week and the day you are on the move, and your early-morning and late-night days.',
      'Movement per hour and weekday in local time. Early bird days have movement before 6 am; night owl days '
      'have movement after midnight.',
      '', badges=('early_bird', 'night_owl', 'nights_away')),
    # ── Big days & climbing & journeys ──────────────────────────────────────
    S('big-days', 'Big days', 'bigdays',
      ['most towns in a day', 'most states or regions in a day', 'most countries in a day'],
      'The days you covered the most ground, counted in towns, states or regions, and countries.',
      'For each local day, the distinct towns, states and countries your points were in.',
      _FLIGHT_NOTE, badges=('towns_day', 'border_hopper', 'countries_day')),
    S('climbing', 'Climbing', 'climber', ['total climbed', 'biggest climbing day'],
      'The height you have climbed in total and in your best day.',
      'The sum of upward altitude changes between consecutive accurate fixes, ignoring small jitter. 8,849 m '
      'is one Everest.',
      'Flights and inaccurate fixes are excluded.', badges=('climbed', 'climb_day')),
    S('journeys', 'Epic journeys', 'journeys',
      ['longest journey', 'longest walk', 'longest ride', 'longest bike ride'],
      'Your longest single trips.',
      'A journey ends at a hop of more than 15 minutes, and a silent stationary hop of more than 10 minutes '
      'is a stop. A moving hop needs a displacement of at least 0.5 m/s, so a month between trips is never one walk.',
      '', badges=('long_journey', 'long_walk', 'long_ride', 'journeys')),
    # ── Town collector ──────────────────────────────────────────────────────
    S('alphabet', 'The alphabet', 'collector', ['the alphabet'],
      'The letters of the alphabet your visited towns start with.',
      'Each town you have been in is filed under its first letter; the page shows the most-visited town per letter.',
      '', value=('metrics.alphabet_letters', 'count', 'letters'), map=('towns', ''), badges=('alphabet',)),
    S('top-towns', 'Most-visited towns', 'collector', ['your most-visited towns'],
      'The towns you have spent the most distinct days in.',
      'For each town, the number of different days with a point inside it.',
      _FLIGHT_NOTE, map=('towns', 'top'), badges=('home_town',)),
    S('namesakes', 'Namesakes', 'collector', ['namesakes'],
      'Towns that share a name, in different places.',
      'Visited towns are grouped by name (ignoring case); groups with more than one place are namesakes.',
      '', map=('towns', ''), badges=('namesakes',)),
    S('one-and-done', 'One and done', 'collector', ['one and done'],
      'Towns you have only ever been in on a single day.',
      'A town counts here when it has points on exactly one local day. The map shows the ones whose outline is '
      'loaded and says how many have none (outside the US, or not downloaded).',
      _FLIGHT_NOTE, value=('collector.one_and_done', 'count', 'towns'), map=('towns', 'once')),
    S('comeback', 'Longest comeback', 'collector', ['longest comeback'],
      'The longest gap before you came back to the same town.',
      'For every town visited on more than one day, the biggest gap between two consecutive visit days.',
      '', map=('towns', 'comeback'), badges=('comeback',)),
    S('names', 'Longest and shortest names', 'collector', ['longest and shortest names'],
      'The towns with the longest and shortest names you have visited.',
      'Compared by number of characters across every town in your history.', ''),
    # ── Nature & culture ────────────────────────────────────────────────────
    S('parks', 'Parks & nature', 'nature', ['parks & nature', 'favourite outdoors'],
      'Distinct parks and nature spots you have stopped at.',
      'Visits matched to named places whose name looks like a park, forest, trail or reserve. The map shows '
      'exactly the places behind the number.',
      '', map=('park', ''), badges=('parks',)),
    S('culture', 'Museums & landmarks', 'nature', ['museums & landmarks', 'culture'],
      'Museums, galleries, landmarks and historic sites you have stopped at.',
      'Visits matched to named places classified as culture from their name.',
      '', map=('culture', ''), badges=('culture',)),
    S('beaches', 'Beaches', 'nature', ['beaches'],
      'Distinct beaches you have stopped at.',
      'Visits matched to named places classified as beaches from their name.',
      '', map=('beach', ''), badges=('beaches',)),
    S('food', 'Places to eat & drink', 'nature', ['places to eat & drink'],
      'Distinct restaurants, cafés and bars you have stopped at.',
      'Visits matched to named places classified as food or drink from their name.',
      '', map=('food', ''), badges=('eats',)),
    # ── Health, sky, years ──────────────────────────────────────────────────
    S('health', 'Health & fitness', 'health',
      ['steps', 'best step day', '10k-step days', 'active kcal burned', 'best calorie day', 'workouts imported',
       'activities recorded', 'longest activity', 'walked & run', 'steps by year'],
      'Steps, calories, workouts and activities from your Health data and your recorded activities.',
      'One source per day per kind (the larger of phone and watch), the same rule as the Health page.',
      'Needs Health Connect or a Zepp sync, or activities recorded in the app.',
      link=('/health/', 'Open Health'),
      badges=('steps', 'step_day', 'steps_10k', 'steps_streak', 'walked', 'kcal_total', 'kcal_day', 'workouts', 'activities')),
    S('sky', 'Sky & signals', 'sky',
      ['flights', 'flown', 'favourite route', 'aircraft types', 'cell sites seen', 'longest journal streak'],
      'Flights from your flight log, cell towers your phone has seen and your journal streak.',
      'Flights come from the Flights log, cell sites from signal samples (one per physical site), and the streak '
      'from consecutive days with a journal entry.',
      '', link=('/flights/', 'Open Flights'), badges=('flights', 'airports', 'flight_km', 'towers', 'journal')),
    S('years', 'Seasons & years', 'years',
      ['year by year', 'seasons', 'this year vs last year, to date', 'personal records by year'],
      'How your travelling splits across years and seasons.',
      'Distance, new towns and countries and days tracked, grouped by local year and meteorological season.',
      '', badges=('years',)),
])

LABELS = {}
for _slug, _s in STATS.items():
    for _l in _s['labels']:
        LABELS[_l.lower()] = _slug


def badge_entry(badge_id):
    """A detail entry for one badge, from its definition; None for an unknown id."""
    b = defs.BADGE_BY_ID.get(badge_id)
    if b is None:
        return None
    group = dict(defs.GROUPS).get(b.group, b.group)
    related = [s for s in STATS.values() if badge_id in s['badges']]
    tiers = ', '.join(f"{n.capitalize()} {t:,}" for n, t in zip(defs.TIER_NAMES, b.tiers, strict=False))
    return {
        'slug': f'badge-{b.id}', 'title': b.name, 'group': b.group, 'badge': b.id, 'labels': (),
        'meaning': b.blurb,
        'how': f'Counted in {b.unit}. Tiers: {tiers}. Each tier you reach earns XP '
               f'({", ".join(str(x) for x in defs.TIER_XP)} for bronze to platinum), and the date of the first unlock '
               'is back-dated to when the number was actually reached where that is known.',
        'caveats': 'A badge stays locked, rather than erroring, when its data is missing (no PostGIS, no health data).',
        'value': None, 'map': None, 'link': None, 'badges': (b.id,),
        'related': [{'slug': s['slug'], 'title': s['title']} for s in related], 'group_name': group,
    }


def entry_for(slug):
    if slug.startswith('badge-'):
        return badge_entry(slug[len('badge-'):])
    return STATS.get(slug)


def map_url(kind, sel=''):
    """The spotlight map a stat's ``map`` pair opens."""
    base = f'/achievements/map/{kind}/'
    return base + (f'?set={sel}' if sel else '')


def slug_for_map(kind, sel=''):
    """The stat a map belongs to, so the map can link to its explanation."""
    name = sel.partition(':')[0]
    if kind == 'towns':
        return {'once': 'one-and-done', 'top': 'top-towns', 'comeback': 'comeback', 'letter': 'alphabet',
                'namesake': 'namesakes'}.get(name, 'us-towns')
    if kind in ('counties', 'states', 'countries', 'regions'):
        return {'counties': 'us-counties', 'states': 'us-states', 'countries': 'countries',
                'regions': 'regions-abroad'}[kind]
    return next((slug for slug, s in STATS.items() if s['map'] and s['map'][0] == kind), '')


def _resolved_value(user, spec):
    """``{'raw': n, 'kind': k, 'unit': u}`` read from the stored snapshot, or None."""
    if not spec:
        return None
    from .models import AchievementSnapshot
    path, kind, unit = spec
    raw = (AchievementSnapshot.objects.filter(user=user)
           .values_list('payload_json__' + path.replace('.', '__'), flat=True).first())
    return None if raw is None else {'raw': raw, 'kind': kind, 'unit': unit}


@login_required
@require_GET
def achievement_stat_view(request, slug):
    e = entry_for(slug)
    if e is None:
        raise Http404
    m = e['map']
    ctx = {
        'stat': e, 'group_name': dict(defs.GROUPS).get(e['group'], ''),
        'map_src': (map_url(m[0], m[1]) + ('&' if '?' in map_url(m[0], m[1]) else '?') + 'embed=1') if m else '',
        'map_href': map_url(m[0], m[1]) if m else '',
        'value': _resolved_value(request.user, e['value']),
        'badge_ids': list(e['badges']),
        'related': e.get('related') or [],
    }
    return render(request, 'tracker/achievements_stat.html', ctx)


def stat_label_map():
    """Lower-case on-screen title -> slug, for the Achievements page's click-through."""
    return LABELS
