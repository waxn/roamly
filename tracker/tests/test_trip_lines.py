"""Trip Lines: runs are map-matched onto the road graph, and both lines ship together."""
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace

import pytest

from tracker import roads, views

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=dt_timezone.utc)

MAIN = [(-69.000, 44.400), (-69.000, 44.401), (-69.000, 44.402)]
SIDE = [(-69.000, 44.401), (-69.001, 44.401), (-69.002, 44.401)]
LINK = [(-69.002, 44.401), (-69.002, 44.4005)]
FAR = [(-69.002, 44.4005), (-69.003, 44.4005), (-69.004, 44.4005)]
WAYS = {1: {'coords': MAIN, 'oneway': False}, 2: {'coords': SIDE, 'oneway': False},
        3: {'coords': LINK, 'oneway': False}, 4: {'coords': FAR, 'oneway': False}}

# Recorded fixes 10s apart, a few metres off the kerb, turning MAIN -> SIDE.
CORNER = [(-69.00004, 44.4003), (-69.00004, 44.4008), (-69.0006, 44.40104), (-69.0015, 44.40104)]
# SIDE -> LINK -> FAR, where no fix is on LINK.
ACROSS = [(-69.0005, 44.40104), (-69.0015, 44.40104), (-69.0025, 44.40046), (-69.0035, 44.40046)]

LOCAL = SimpleNamespace(snap_to_roads=True, road_provider_resolved='local')


def run(fixes, mode='', start_id=1):
    return [{'id': start_id + i, 'lat': lat, 'lng': lng, 'accuracy': 5, 'speed': 8.0,
             'transport_mode': mode, 'flag': '', 'ts': (T0 + timedelta(seconds=10 * i)).timestamp(),
             'dt': T0 + timedelta(seconds=10 * i)}
            for i, (lng, lat) in enumerate(fixes)]


@pytest.fixture
def corridor(monkeypatch):
    monkeypatch.setattr(roads, 'ways_near', lambda coords, radius_m=250.0: dict(WAYS))
    monkeypatch.setattr(roads, 'snap_points_matched', lambda *a, **k: pytest.fail('local lines are map-matched'))
    monkeypatch.setattr(roads, 'route_between', lambda *a, **k: pytest.fail('no routing needed'))


def on(coords, pt):
    return any(abs(c[0] - pt[0]) < 1e-6 and abs(c[1] - pt[1]) < 1e-6 for c in coords)


def test_corner_turns_at_the_junction(corridor):
    stats = {}
    [seg] = views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], stats=stats)
    assert on(seg['coords'], (-69.0, 44.401))
    assert seg['routed'] and seg['snapped']
    assert stats['graph'] == 3 and 'chord' not in stats
    assert stats['corridor_ways'] == len(WAYS) and 'match_ms' in stats
    # Vertex k sits at coords[vi[k]], on the road; raw keeps the recorded positions.
    assert len(seg['vi']) == len(seg['raw']) == 4
    assert abs(seg['coords'][seg['vi'][2]][1] - 44.401) < 1e-6
    assert seg['raw'][2] == (-69.0006, 44.40104)
    assert seg['sp'] == [8.0, 8.0, 8.0]


def test_leg_follows_a_road_no_fix_is_on(corridor):
    stats = {}
    [seg] = views._build_line_segments(run(ACROSS), [], LOCAL, 3600, [5], stats=stats)
    assert on(seg['coords'], (-69.002, 44.401)) and on(seg['coords'], (-69.002, 44.4005))
    assert stats['graph'] == 3 and 'chord' not in stats


def test_a_still_fix_at_the_junction_still_turns(corridor):
    """Detection labels a wait at a light 'still'; it must not break the corner."""
    fixes = run(CORNER)
    fixes[1]['transport_mode'] = 'still'
    [seg] = views._build_line_segments(fixes, [], LOCAL, 3600, [5])
    assert on(seg['coords'], (-69.0, 44.401))


def test_chords_say_why(corridor, monkeypatch):
    stats = {}
    views._build_line_segments(run(CORNER, mode='walk'), [], LOCAL, 3600, [5], stats=stats)
    assert stats['chord'] == stats['chord_ineligible'] == 3
    monkeypatch.setattr(roads, 'ways_near', lambda coords, radius_m=250.0: {})
    stats = {}
    views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], stats=stats)
    assert stats['chord_no_roads'] == 3 and stats['corridor_ways'] == 0


def test_fix_far_from_any_road_is_stepped_over(corridor):
    fixes = [ACROSS[0], (-69.0011, 44.4025), ACROSS[1], ACROSS[2]]   # ~160m north of SIDE
    [seg] = views._build_line_segments(run(fixes), [], LOCAL, 3600, [5])
    assert not on(seg['coords'], (-69.0011, 44.4025))
    assert len(seg['vi']) == len(seg['raw']) == 4
    assert seg['vi'] == sorted(seg['vi'])


def test_a_walk_stays_where_it_was_recorded(corridor):
    [seg] = views._build_line_segments(run(CORNER, mode='walk'), [], LOCAL, 3600, [5])
    assert seg['coords'] == seg['raw']
    assert not seg['routed']


def test_snap_off_draws_the_recorded_line(corridor):
    [seg] = views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], snap=False)
    assert seg['coords'] == seg['raw']
    assert seg['vi'] == [0, 1, 2, 3]
    assert not seg['routed']


def test_remote_provider_routes_under_the_budget(monkeypatch):
    """Mapbox/OSRM say nothing about which road, so legs are routed, budgeted."""
    monkeypatch.setattr(roads, 'snap_points_matched',
                        lambda profile, ps, **k: {p['id']: (p['lng'], p['lat'], None) for p in ps})
    calls = []

    def route(profile, a, b, mode=''):
        calls.append((a, b))
        return None
    monkeypatch.setattr(roads, 'route_between', route)
    monkeypatch.setattr(views.cache, 'get_many', lambda keys: {})
    monkeypatch.setattr(views.cache, 'set_many', lambda d, t=None: None)
    remote = SimpleNamespace(snap_to_roads=True, road_provider_resolved='osrm')
    views._build_line_segments(run(CORNER), [], remote, 3600, [1])
    assert len(calls) == 1      # the budget, not one per leg


@pytest.mark.django_db
def test_real_corridor_and_matcher_follow_the_road():
    """Nothing in roads stubbed: PostGIS finds the corridor, and the leg across
    LINK (which no fix is on) follows it."""
    from django.contrib.gis.geos import LineString
    from django.core.cache import cache
    from tracker.models import RoadSegment

    cache.clear()
    for wid in (2, 3, 4):
        RoadSegment.objects.create(way_id=900 + wid, highway='residential',
                                   geom=LineString(WAYS[wid]['coords'], srid=4326))
    RoadSegment.objects.create(way_id=999, highway='residential',
                               geom=LineString((-69.0, 44.45), (-69.01, 44.45), srid=4326))

    assert set(roads.ways_near(ACROSS)) == {902, 903, 904}

    stats = {}
    [seg] = views._build_line_segments(run(ACROSS, start_id=987_650_000), [], LOCAL, 3600, [5], stats=stats)
    assert on(seg['coords'], (-69.002, 44.401)) and on(seg['coords'], (-69.002, 44.4005))
    assert stats['graph'] == 3 and 'chord' not in stats
