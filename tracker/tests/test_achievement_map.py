"""The map behind a clickable Achievements count (tracker/achievement_map.py).

Every endpoint is scoped to the caller; the POI kinds count exactly what the
Nature & culture tile counts; the towns map outlines the towns the Visits
snapshot has points in and draws only the caller's own track inside one of
them (an imported flight track and another account's points never appear).
Needs PostGIS (outlines are MultiPolygons; the track read is a spatial filter).
"""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker.flight_points import FLIGHT_KML_DEVICE

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr('tracker.stats_tasks.start_stats_compute', lambda user_id: None)
    cache.clear()
    yield
    cache.clear()


def _user(django_user_model, name):
    return django_user_model.objects.create_user(name, password='pw-123456')


def _square(lat0, lon0, lat1, lon1):
    from django.contrib.gis.geos import MultiPolygon, Polygon
    return MultiPolygon(Polygon(((lon0, lat0), (lon1, lat0), (lon1, lat1), (lon0, lat1), (lon0, lat0)),
                                srid=4326), srid=4326)


def _visit(dev, poi, start, minutes=30):
    from tracker.models import Visit
    return Visit.objects.create(device=dev, start_time=start, end_time=start + timedelta(minutes=minutes),
                                latitude=poi.latitude, longitude=poi.longitude, poi=poi, city='Camden')


def _poi(name, category, lat=44.2, lon=-69.0):
    from tracker.models import POI
    return POI.objects.create(name=name, category=category, latitude=lat, longitude=lon)


# ── POI kinds ────────────────────────────────────────────────────────────────

def test_a_poi_kind_lists_exactly_what_the_tile_counts(client, django_user_model):
    from tracker import achievement_tasks as at
    from tracker.models import Device
    user = _user(django_user_model, 'hl1')
    dev = Device.objects.create(user=user, device_id='phone')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    park = _poi('Camden Hills State Park', 'leisure')
    museum = _poi('Farnsworth Art Museum', 'tourism', 44.1, -69.1)
    shop = _poi('Hannaford', 'shop', 44.3, -69.2)
    for i, p in enumerate((park, park, museum, shop)):
        _visit(dev, p, t + timedelta(days=i))

    client.force_login(user)
    r = client.get('/api/achievements/highlight/park/')
    assert r.status_code == 200
    d = r.json()
    assert d['count'] == 1 and d['label'] == 'Parks & nature'
    names = [f['properties']['name'] for f in d['places']['features']]
    assert names == ['Camden Hills State Park']
    assert d['places']['features'][0]['properties']['visits'] == 2

    # The number on the tile and the places on the map are one definition.
    metrics = {}
    at._places(user, metrics, None)
    for kind, metric in (('park', 'parks'), ('culture', 'culture'), ('beach', 'beaches'), ('food', 'food_places')):
        assert len(at_pois(user, kind)) == (metrics[metric] or 0), kind


def at_pois(user, kind):
    from tracker import achievement_map
    return achievement_map.pois_for_kind(user, kind)


def test_kinds_are_an_allow_list_and_scoped_to_the_caller(client, django_user_model):
    from tracker.models import Device
    me = _user(django_user_model, 'hl2')
    other = _user(django_user_model, 'hl3')
    theirs = Device.objects.create(user=other, device_id='theirs')
    _visit(theirs, _poi('Acadia National Park', 'leisure'), datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc))

    client.force_login(me)
    assert client.get('/api/achievements/highlight/park/').json()['count'] == 0
    assert client.get('/api/achievements/highlight/not-a-kind/').status_code == 404
    assert client.get('/achievements/map/not-a-kind/').status_code == 404
    client.logout()
    assert client.get('/api/achievements/highlight/park/').status_code in (301, 302)


def test_the_map_page_renders_for_a_signed_in_user(client, django_user_model):
    user = _user(django_user_model, 'hl4')
    client.force_login(user)
    for kind in ('towns', 'park', 'food'):
        r = client.get(f'/achievements/map/{kind}/')
        assert r.status_code == 200
        assert b'roamly-basemaps' in r.content


# ── Towns ────────────────────────────────────────────────────────────────────

def _snapshot(user, cities):
    from tracker.models import StatsSnapshot
    return StatsSnapshot.objects.create(
        user=user, status='done', computed_at=timezone.now(), visits_json={'cities': cities})


def _city(city, state, n, cc='US'):
    return {'city': city, 'state': state, 'country': 'United States', 'country_code': cc,
            'visit_count': n, 'first_seen': '2025-06-02T10:00:00+00:00',
            'last_seen': '2025-07-02T10:00:00+00:00', 'time_spent': 3600}


def test_towns_wait_for_the_visits_snapshot(client, django_user_model):
    user = _user(django_user_model, 'tw0')
    client.force_login(user)
    d = client.get('/api/achievements/highlight/towns/').json()
    assert d['status'] == 'pending'


def test_towns_outline_the_places_the_snapshot_knows(client, django_user_model):
    from tracker.models import Boundary
    user = _user(django_user_model, 'tw1')
    Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='cousub',
                            geom=_square(44.40, -69.20, 44.50, -69.00))
    Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                            geom=_square(44.42, -69.18, 44.48, -69.02))
    Boundary.objects.create(name='Elsewhere', state='Ohio', country_code='US', kind='place',
                            geom=_square(40.0, -83.0, 40.1, -82.9))
    _snapshot(user, [_city('Waldo', 'Maine', 120), _city('Sarnia', 'Ontario', 5, cc='CA'),
                     _city('Nowhere', 'Maine', 3)])
    client.force_login(user)
    d = client.get('/api/achievements/highlight/towns/').json()
    assert d['status'] == 'ready'
    names = [f['properties']['name'] for f in d['towns']['features']]
    assert names == ['Waldo']                       # one outline per town, only where the user has points
    props = d['towns']['features'][0]['properties']
    assert props['points'] == 120 and props['state'] == 'Maine'
    assert d['count'] == 2 and d['outlined'] == 1 and d['unmatched'] == 1   # Nowhere has no outline; Sarnia is not US


def test_parse_set_reads_one_town_by_name_and_state():
    from tracker.achievement_map import parse_set, set_label
    assert parse_set('town:Waldo|Maine') == ('town', 'Waldo|Maine')
    assert parse_set('town: Waldo | Maine ') == ('town', 'Waldo|Maine')
    assert parse_set('town:Waldo') is None and parse_set('town:|Maine') is None
    assert set_label('town', 'Waldo|Maine') == 'Waldo'


def test_a_town_set_outlines_just_that_town(client, django_user_model):
    from tracker.models import Boundary
    user = _user(django_user_model, 'tw5')
    Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                            geom=_square(44.42, -69.18, 44.48, -69.02))
    Boundary.objects.create(name='Belfast', state='Maine', country_code='US', kind='place',
                            geom=_square(44.40, -69.00, 44.45, -68.95))
    _snapshot(user, [_city('Waldo', 'Maine', 120), _city('Belfast', 'Maine', 40)])
    client.force_login(user)
    d = client.get('/api/achievements/highlight/towns/?set=' + 'town:Waldo%7CMaine').json()
    assert d['status'] == 'ready' and d['label'] == 'Waldo'
    assert [f['properties']['name'] for f in d['towns']['features']] == ['Waldo']
    page = client.get('/achievements/map/towns/?set=town:Waldo%7CMaine')
    assert page.status_code == 200 and b'/visits/' in page.content


def test_a_town_track_is_only_the_callers_own_points_inside_the_outline(client, django_user_model):
    from tracker.models import Boundary, Device, Location
    user = _user(django_user_model, 'tw2')
    other = _user(django_user_model, 'tw3')
    town = Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                                   geom=_square(44.40, -69.20, 44.50, -69.00))
    phone = Device.objects.create(user=user, device_id='phone')
    flown = Device.objects.create(user=user, device_id=FLIGHT_KML_DEVICE)
    theirs = Device.objects.create(user=other, device_id='theirs')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)

    def fix(dev, lat, lon, ts, **kw):
        loc = Location(device=dev, latitude=lat, longitude=lon, timestamp=ts, accuracy=10.0, **kw)
        loc.save()                                   # .save(): bulk_create would leave the PostGIS point NULL

    for i in range(10):                              # a walk north through town, 1 fix a minute
        fix(phone, 44.41 + 0.005 * i, -69.1, t + timedelta(minutes=i))
    fix(phone, 44.45, -69.1, t + timedelta(hours=5))   # a lone later fix: its own line
    fix(phone, 45.5, -69.1, t + timedelta(minutes=2, days=1))                       # outside the town
    fix(flown, 44.46, -69.05, t + timedelta(minutes=3))                             # imported flight track
    fix(theirs, 44.47, -69.04, t + timedelta(minutes=3))                            # somebody else
    fix(phone, 44.48, -69.04, t + timedelta(minutes=4, days=2), flag='suspect')     # a flagged fix

    client.force_login(user)
    d = client.get(f'/api/achievements/highlight/towns/{town.id}/track/').json()
    assert d['points'] == 11                         # the walk and the lone fix; nothing else
    assert len(d['lines']) == 2
    assert len(d['lines'][0]) == 10 and len(d['lines'][1]) == 2
    lats = [p[1] for line in d['lines'] for p in line]
    assert all(44.40 <= la <= 44.50 for la in lats)

    # Not a town outline: no track.
    county = Boundary.objects.create(name='Waldo County', state='Maine', country_code='US', kind='county',
                                     geom=_square(44.0, -70.0, 45.0, -68.0))
    assert client.get(f'/api/achievements/highlight/towns/{county.id}/track/').status_code == 404


def test_a_dense_track_is_thinned_to_the_cap(django_user_model, monkeypatch):
    from tracker import achievement_map
    from tracker.models import Boundary, Device, Location
    user = _user(django_user_model, 'tw4')
    town = Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                                   geom=_square(44.40, -69.20, 44.50, -69.00))
    dev = Device.objects.create(user=user, device_id='phone')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    for i in range(300):
        Location(device=dev, latitude=44.41 + 0.0002 * i, longitude=-69.1,
                 timestamp=t + timedelta(seconds=10 * i), accuracy=5.0).save()
    monkeypatch.setattr(achievement_map, 'TRACK_POINT_CAP', 20)
    d = achievement_map.town_track(user, town.id)
    assert d['points'] == 300 and 2 <= d['kept'] <= 20



def test_a_town_track_follows_filled_in_fixes_inside_the_outline(django_user_model):
    from tracker import achievement_map, editor_tasks
    from tracker.models import Boundary, Device, Location
    user = _user(django_user_model, 'tw5')
    town = Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                                   geom=_square(44.40, -69.20, 44.50, -69.00))
    from tracker.models import UserProfile
    UserProfile.objects.create(user=user, fill_missed_fixes=True)
    dev = Device.objects.create(user=user, device_id='phone')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    for i, lat in enumerate([44.41, 44.44]):
        Location(device=dev, latitude=lat, longitude=-69.1,
                 timestamp=t + timedelta(seconds=30 * i), accuracy=5.0).save()
    editor_tasks.create_batch(user, dev, 'auto', [
        (-69.09, 44.42, t + timedelta(seconds=10), 20.0),      # inside: a bend in the road
        (-68.90, 44.43, t + timedelta(seconds=20), 20.0),      # outside the outline
    ])
    d = achievement_map.town_track(user, town.id)
    assert d['points'] == 2                          # recorded points only
    assert d['lines'] == [[[-69.1, 44.41], [-69.09, 44.42], [-69.1, 44.44]]]


# ── Town sets (one and done, most visited, …) ───────────────────────────────

def _achievement_snapshot(user, town_days, comeback=None):
    from tracker.models import AchievementSnapshot
    return AchievementSnapshot.objects.create(
        user=user, status='done', computed_at=timezone.now(),
        payload_json={'collector': {'town_days': town_days, 'comeback': comeback}})


def _fix(dev, lat, lon, ts):
    from tracker.models import Location
    Location(device=dev, latitude=lat, longitude=lon, timestamp=ts, accuracy=10.0).save()


def test_a_set_picks_the_towns_by_days_and_counts_what_has_no_outline(client, django_user_model):
    from tracker.models import Boundary
    user = _user(django_user_model, 'ts1')
    for name, box in (('Waldo', (44.40, -69.20, 44.50, -69.00)), ('Camden', (44.20, -69.10, 44.30, -69.00)),
                      ('Elsewhere', (40.0, -83.0, 40.1, -82.9))):
        Boundary.objects.create(name=name, state='Maine' if name != 'Elsewhere' else 'Ohio',
                                country_code='US', kind='place', geom=_square(*box))
    _snapshot(user, [_city('Waldo', 'Maine', 120), _city('Camden', 'Maine', 40), _city('Elsewhere', 'Ohio', 9)])
    _achievement_snapshot(user, [['Waldo', 'Maine', 'US', 12], ['Camden', 'Maine', 'US', 1],
                                 ['Elsewhere', 'Ohio', 'US', 1], ['Nowhere', 'Maine', 'US', 1],
                                 ['Sarnia', 'Ontario', 'CA', 1]])
    client.force_login(user)

    d = client.get('/api/achievements/highlight/towns/?set=once').json()
    names = sorted(f['properties']['name'] for f in d['towns']['features'])
    assert names == ['Camden', 'Elsewhere']
    # The tile says 4 one-and-done towns: 2 outlined, Nowhere has no outline, Sarnia is abroad.
    assert d['count'] == 4 and d['outlined'] == 2 and d['unmatched'] == 2 and d['abroad'] == 1
    assert all(f['properties']['days'] == 1 for f in d['towns']['features'])
    assert d['mask']['type'] in ('Polygon', 'MultiPolygon')

    top = client.get('/api/achievements/highlight/towns/?set=top').json()
    assert {f['properties']['name'] for f in top['towns']['features']} == {'Waldo', 'Camden', 'Elsewhere'}
    letter = client.get('/api/achievements/highlight/towns/?set=letter:W').json()
    assert [f['properties']['name'] for f in letter['towns']['features']] == ['Waldo']
    one = client.get(f"/api/achievements/highlight/towns/?set=boundary:{Boundary.objects.get(name='Camden').id}").json()
    assert [f['properties']['name'] for f in one['towns']['features']] == ['Camden'] and one['label'] == 'Camden'


def test_an_unknown_set_is_a_404_and_an_old_snapshot_says_stale(client, django_user_model):
    user = _user(django_user_model, 'ts2')
    _snapshot(user, [_city('Waldo', 'Maine', 120)])
    client.force_login(user)
    assert client.get('/api/achievements/highlight/towns/?set=bogus').status_code == 404
    assert client.get('/api/achievements/highlight/towns/?set=letter:12').status_code == 404
    # Visits snapshot is ready but the Achievements snapshot has no town_days yet.
    assert client.get('/api/achievements/highlight/towns/?set=once').json()['status'] == 'stale'


def test_group_points_split_inside_from_context_and_are_the_callers_own(client, django_user_model):
    from tracker.models import Boundary, Device
    user = _user(django_user_model, 'ts3')
    other = _user(django_user_model, 'ts4')
    Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                            geom=_square(44.40, -69.20, 44.50, -69.00))
    _snapshot(user, [_city('Waldo', 'Maine', 120)])
    _achievement_snapshot(user, [['Waldo', 'Maine', 'US', 1]])
    phone = Device.objects.create(user=user, device_id='phone')
    flown = Device.objects.create(user=user, device_id=FLIGHT_KML_DEVICE)
    theirs = Device.objects.create(user=other, device_id='theirs')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    _fix(phone, 44.45, -69.10, t)                      # inside
    _fix(phone, 44.52, -69.10, t + timedelta(days=1))  # just outside, within the context ring
    _fix(flown, 44.46, -69.05, t)                      # imported flight track: never
    _fix(theirs, 44.47, -69.04, t)                     # somebody else: never
    _fix(phone, 10.0, 10.0, t)                         # far away: outside the ring

    client.force_login(user)
    d = client.get('/api/achievements/highlight/towns/points/?set=once').json()
    assert d['status'] == 'ready'
    assert d['inside'] == [[-69.1, 44.45]]
    assert d['context'] == [[-69.1, 44.52]]
    assert client.get('/api/achievements/highlight/towns/points/?set=nope').status_code == 404


def test_group_points_detail_is_clipped_to_the_viewport_on_a_finer_grid(client, django_user_model):
    from tracker.models import Boundary, Device
    user = _user(django_user_model, 'ts5')
    Boundary.objects.create(name='Waldo', state='Maine', country_code='US', kind='place',
                            geom=_square(44.40, -69.20, 44.50, -69.00))
    _snapshot(user, [_city('Waldo', 'Maine', 120)])
    _achievement_snapshot(user, [['Waldo', 'Maine', 'US', 1]])
    phone = Device.objects.create(user=user, device_id='phone')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    # Two fixes ~20 m apart: one cell of the whole-town grid, two cells zoomed in.
    # Kept off 44.45, the box's midpoint: a whole-grid cell edge falls there, and
    # which side a fix lands on turns on the last bits of the extent.
    _fix(phone, 44.4506, -69.1000, t)
    _fix(phone, 44.4508, -69.1000, t + timedelta(minutes=1))
    _fix(phone, 44.4100, -69.1900, t + timedelta(minutes=9))   # inside, but off the viewport

    client.force_login(user)
    url = '/api/achievements/highlight/towns/points/?set=once'
    whole = client.get(url).json()
    assert len(whole['inside']) == 2 and 'bbox' not in whole

    d = client.get(url + '&bbox=-69.11,44.445,-69.09,44.455').json()
    assert d['status'] == 'ready'
    assert sorted(d['inside']) == [[-69.1, 44.4506], [-69.1, 44.4508]]
    assert d['step'] < whole['step']
    assert d['bbox'] == [-69.11, 44.445, -69.09, 44.455]

    # A viewport off past the context ring reads nothing; a malformed one is refused.
    far = client.get(url + '&bbox=10,10,11,11').json()
    assert far['inside'] == [] and far['context'] == []
    for bad in ('1,2,3', 'a,b,c,d', '5,5,1,1', 'nan,0,1,1'):
        assert client.get(url + '&bbox=' + bad).status_code == 400


# ── Longest activity ─────────────────────────────────────────────────────────

def test_longest_activity_opens_the_callers_own(client, django_user_model):
    from tracker.models import Activity, Device
    me = _user(django_user_model, 'la1')
    other = _user(django_user_model, 'la2')
    dev = Device.objects.create(user=me, device_id='phone')
    odev = Device.objects.create(user=other, device_id='theirs')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    short = Activity.objects.create(user=me, device=dev, client_id='a', kind='walk', start_time=t,
                                    end_time=t + timedelta(hours=1), distance_km=3.0)
    long_ = Activity.objects.create(user=me, device=dev, client_id='b', kind='ride', title='Coast loop',
                                    start_time=t, end_time=t + timedelta(hours=3), distance_km=62.0)
    Activity.objects.create(user=other, device=odev, client_id='c', kind='ride', start_time=t,
                            end_time=t + timedelta(hours=3), distance_km=400.0)

    client.force_login(me)
    d = client.get('/api/achievements/longest-activity/').json()
    assert d['found'] and d['id'] == long_.id and d['url'] == f'/activities/{long_.id}/' and d['km'] == 62.0
    assert short.id != d['id']
    client.logout()
    client.force_login(_user(django_user_model, 'la3'))
    assert client.get('/api/achievements/longest-activity/').json() == {'found': False}
