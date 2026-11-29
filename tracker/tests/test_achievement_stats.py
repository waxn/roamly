"""The "what does this mean?" pages (tracker/achievement_stats.py) and the whole-area
spotlight maps (counties, states, countries, regions abroad) that ride the towns pipeline."""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import achievement_defs as defs
from tracker import achievement_map as amap
from tracker import achievement_stats as stats

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr('tracker.stats_tasks.start_stats_compute', lambda user_id: None)
    monkeypatch.setattr('tracker.achievement_tasks.start_achievement_scan', lambda user_id: None)
    cache.clear()
    yield
    cache.clear()


def _user(django_user_model, name):
    return django_user_model.objects.create_user(name, password='pw-123456')


def _square(lat0, lon0, lat1, lon1):
    from django.contrib.gis.geos import MultiPolygon, Polygon
    return MultiPolygon(Polygon(((lon0, lat0), (lon1, lat0), (lon1, lat1), (lon0, lat1), (lon0, lat0)),
                                srid=4326), srid=4326)


def _snapshot(user, payload):
    from tracker.models import AchievementSnapshot
    return AchievementSnapshot.objects.create(user=user, status='done', computed_at=timezone.now(),
                                              payload_json=payload)


# ── Registry ────────────────────────────────────────────────────────────────

def test_every_label_opens_one_stat_and_every_stat_has_its_text():
    seen = {}
    for slug, s in stats.STATS.items():
        assert s['slug'] == slug and s['title'] and s['meaning'] and s['how'], slug
        assert s['group'] in dict(defs.GROUPS), slug
        for label in s['labels']:
            assert label == label.lower(), label
            assert seen.setdefault(label, slug) == slug, f'{label} opens two stats'
    assert stats.LABELS == seen


def test_stats_name_real_badges_and_every_badge_has_a_page():
    for slug, s in stats.STATS.items():
        for b in s['badges']:
            assert b in defs.BADGE_BY_ID, (slug, b)
    for b in defs.BADGES:
        e = stats.entry_for(f'badge-{b.id}')
        assert e and e['title'] == b.name and e['meaning'] == b.blurb
    assert stats.entry_for('badge-nope') is None and stats.entry_for('nope') is None


def test_a_stat_map_is_one_the_map_pages_serve():
    for slug, s in stats.STATS.items():
        if not s['map']:
            continue
        kind, sel = s['map']
        assert amap.valid_kind(kind), slug
        if kind == 'towns' or kind in amap.AREA_KINDS:
            assert amap.parse_set(sel) is not None, slug
        assert stats.slug_for_map(kind, sel) in stats.STATS, slug


def test_the_stat_page_renders_for_every_stat_and_badge(client, django_user_model):
    client.force_login(_user(django_user_model, 'st1'))
    for slug in list(stats.STATS) + [f'badge-{b.id}' for b in defs.BADGES]:
        r = client.get(f'/achievements/stat/{slug}/')
        assert r.status_code == 200, slug
    assert client.get('/achievements/stat/nope/').status_code == 404
    client.logout()
    assert client.get('/achievements/stat/countries/').status_code in (301, 302)


def test_the_stat_page_shows_the_callers_own_number(client, django_user_model):
    me = _user(django_user_model, 'st2')
    _snapshot(me, {'collector': {'one_and_done': 731}})
    client.force_login(me)
    r = client.get('/achievements/stat/one-and-done/')
    assert b'data-raw="731"' in r.content
    assert b'/achievements/map/towns/?set=once&amp;embed=1' in r.content or b'set=once&embed=1' in r.content
    other = _user(django_user_model, 'st3')
    client.force_login(other)
    assert b'data-raw="731"' not in client.get('/achievements/stat/one-and-done/').content


def test_the_achievements_page_hands_over_its_label_table(client, django_user_model):
    client.force_login(_user(django_user_model, 'st4'))
    r = client.get('/achievements/')
    assert r.status_code == 200 and b'ach-stat-labels' in r.content and b'one and done' in r.content


# ── Whole-area spotlight maps ───────────────────────────────────────────────

def test_the_states_map_outlines_the_visited_states_from_the_shipped_geojson(client, django_user_model):
    me = _user(django_user_model, 'ar1')
    _snapshot(me, {'explorer': {'us': {'states': ['Maine', 'Atlantis']}}})
    client.force_login(me)
    d = client.get('/api/achievements/highlight/states/').json()
    assert d['status'] == 'ready' and d['label'] == 'US states visited'
    names = [f['properties']['name'] for f in d['towns']['features']]
    assert names == ['Maine']                       # Atlantis has no shipped outline
    assert d['count'] == 1 and d['outlined'] == 1
    assert d['towns']['features'][0]['properties']['focus'] == 'state:Maine'
    assert d['mask']['type'] in ('Polygon', 'MultiPolygon')
    assert not any(k.startswith('_') for k in d)    # internals never leave the server


def test_the_counties_map_uses_the_visited_county_outlines(client, django_user_model):
    from tracker.models import Boundary
    me = _user(django_user_model, 'ar2')
    a = Boundary.objects.create(name='Waldo County', state='Maine', country_code='US', kind='county',
                                geom=_square(44.0, -70.0, 45.0, -68.0))
    b = Boundary.objects.create(name='Knox County', state='Maine', country_code='US', kind='county',
                                geom=_square(43.0, -70.0, 43.9, -68.0))
    feats = [{'type': 'Feature', 'properties': {'id': a.id, 'name': a.name, 'state': 'Maine', 'v': 1}},
             {'type': 'Feature', 'properties': {'id': b.id, 'name': b.name, 'state': 'Maine', 'v': 0}}]
    _snapshot(me, {'explorer': {'us': {'county_geo': {'type': 'FeatureCollection', 'features': feats}}}})
    client.force_login(me)
    d = client.get('/api/achievements/highlight/counties/').json()
    assert [f['properties']['name'] for f in d['towns']['features']] == ['Waldo County']
    assert d['towns']['features'][0]['properties']['focus'] == f'boundary:{a.id}'
    # Drilling into a county (not a town outline) goes through the same pipeline.
    one = client.get(f'/api/achievements/highlight/towns/?set=boundary:{a.id}').json()
    assert [f['properties']['name'] for f in one['towns']['features']] == ['Waldo County']


def test_an_area_map_waits_for_a_snapshot_that_has_it(client, django_user_model):
    me = _user(django_user_model, 'ar3')
    client.force_login(me)
    assert client.get('/api/achievements/highlight/countries/').json()['status'] == 'stale'
    assert client.get('/api/achievements/highlight/regions:XX/').status_code == 404


def test_area_points_are_the_callers_own_inside_the_outline_and_dim_outside(client, django_user_model):
    from tracker.models import Device, Location
    me = _user(django_user_model, 'ar4')
    other = _user(django_user_model, 'ar5')
    _snapshot(me, {'explorer': {'us': {'states': ['Maine']}}})
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    mine = Device.objects.create(user=me, device_id='phone')
    theirs = Device.objects.create(user=other, device_id='theirs')
    for dev, lat, lon, dt in ((mine, 44.5, -69.0, 0), (mine, 42.0, -71.0, 1),     # Maine; Massachusetts (near)
                              (theirs, 44.6, -69.1, 0)):
        Location(device=dev, latitude=lat, longitude=lon, timestamp=t + timedelta(days=dt), accuracy=10.0).save()
    client.force_login(me)
    d = client.get('/api/achievements/highlight/towns/points/?set=states').json()
    assert d['status'] == 'ready'
    assert [-69.0, 44.5] in d['inside'] and [-69.1, 44.6] not in d['inside']
    assert [-71.0, 42.0] not in d['inside']


def test_the_area_map_pages_render(client, django_user_model):
    client.force_login(_user(django_user_model, 'ar6'))
    for kind in ('counties', 'states', 'countries', 'regions'):
        r = client.get(f'/achievements/map/{kind}/')
        assert r.status_code == 200 and b'data-towns="1"' in r.content, kind
    assert b'What does this mean?' in client.get('/achievements/map/states/').content
