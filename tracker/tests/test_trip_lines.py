"""Trip Lines: snapped legs follow the matched ways, and both lines ship together."""
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace

import pytest

from tracker import roads, views

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=dt_timezone.utc)

MAIN = [(-69.000, 44.400), (-69.000, 44.401), (-69.000, 44.402)]
SIDE = [(-69.000, 44.401), (-69.001, 44.401), (-69.002, 44.401)]
WAYS = {1: {'coords': MAIN, 'oneway': False}, 2: {'coords': SIDE, 'oneway': False}}

# Recorded fixes 10s apart, a few metres off the kerb, turning MAIN -> SIDE.
FIXES = [(-69.00004, 44.4003, 1), (-69.00004, 44.4008, 1), (-69.0006, 44.40104, 2), (-69.0015, 44.40104, 2)]


def pts():
    return [{'id': i + 1, 'lat': lat, 'lng': lng, 'accuracy': 5, 'speed': 8.0,
             'transport_mode': 'vehicle', 'flag': '', 'ts': (T0 + timedelta(seconds=10 * i)).timestamp(),
             'dt': T0 + timedelta(seconds=10 * i)}
            for i, (lng, lat, _w) in enumerate(FIXES)]


@pytest.fixture
def matched(monkeypatch):
    def fake_snap(profile, ps, road_run=False):
        out = {}
        for p in ps:
            way = FIXES[p['id'] - 1][2]
            # On the road: MAIN is lng -69.0, SIDE is lat 44.401.
            out[p['id']] = (-69.0, p['lat'], 1) if way == 1 else (p['lng'], 44.401, 2)
        return out
    monkeypatch.setattr(roads, 'snap_points_matched', fake_snap)
    monkeypatch.setattr(roads, 'ways_near', lambda coords, radius_m=250.0: dict(WAYS))
    monkeypatch.setattr(roads, 'way_geometries', lambda ids: {w: WAYS[w] for w in set(ids) if w in WAYS})
    monkeypatch.setattr(roads, 'route_between', lambda *a, **k: pytest.fail('no routing needed'))


PROFILE = SimpleNamespace(snap_to_roads=True, road_provider_resolved='local')


def test_corner_follows_the_junction_without_routing(matched):
    [seg] = views._build_line_segments(pts(), [], PROFILE, 3600, [5])
    assert (-69.0, 44.401) in [tuple(c) for c in seg['coords']]
    assert seg['routed'] and seg['snapped']
    # Vertex k sits at coords[vi[k]]; raw keeps the recorded positions.
    assert len(seg['vi']) == len(seg['raw']) == 4
    assert seg['coords'][seg['vi'][2]] == (-69.0006, 44.401)
    assert seg['raw'][2] == (-69.0006, 44.40104)
    assert seg['sp'] == [8.0, 8.0, 8.0]


def test_snap_off_draws_the_recorded_line(matched):
    [seg] = views._build_line_segments(pts(), [], PROFILE, 3600, [5], snap=False)
    assert seg['coords'] == seg['raw']
    assert seg['vi'] == [0, 1, 2, 3]
    assert not seg['routed']


def test_unexplained_leg_uses_the_budgeted_fallback(monkeypatch, matched):
    monkeypatch.setattr(roads, 'ways_near', lambda coords, radius_m=250.0: {})
    monkeypatch.setattr(roads, 'way_geometries', lambda ids: {})
    calls = []

    def route(profile, a, b, mode=''):
        calls.append((a, b))
        return None
    monkeypatch.setattr(roads, 'route_between', route)
    monkeypatch.setattr(views.cache, 'get_many', lambda keys: {})
    monkeypatch.setattr(views.cache, 'set_many', lambda d, t=None: None)
    views._build_line_segments(pts(), [], PROFILE, 3600, [1])
    assert len(calls) == 1      # the budget, not one per leg


# SIDE -> LINK -> FAR, where no fix lands on LINK.
LINK = [(-69.002, 44.401), (-69.002, 44.4005)]
FAR = [(-69.002, 44.4005), (-69.003, 44.4005), (-69.004, 44.4005)]
CORRIDOR = {2: {'coords': SIDE, 'oneway': False}, 3: {'coords': LINK, 'oneway': False},
            4: {'coords': FAR, 'oneway': False}}


def _run(fixes):
    return [{'id': i + 1, 'lat': lat, 'lng': lng, 'accuracy': 5, 'speed': 8.0,
             'transport_mode': 'vehicle', 'flag': '', 'ts': (T0 + timedelta(seconds=10 * i)).timestamp(),
             'dt': T0 + timedelta(seconds=10 * i)}
            for i, (lng, lat, _w) in enumerate(fixes)]


def _corridor(monkeypatch, fixes):
    from tracker import road_match

    def fake_snap(profile, ps, road_run=False):
        out = {}
        for p in ps:
            w = fixes[p['id'] - 1][2]
            if w is not None:
                q = road_match.locate(CORRIDOR[w]['coords'], (p['lng'], p['lat']))[2]
                out[p['id']] = (q[0], q[1], w)
        return out
    monkeypatch.setattr(roads, 'snap_points_matched', fake_snap)
    monkeypatch.setattr(roads, 'ways_near', lambda coords, radius_m=250.0: dict(CORRIDOR))
    monkeypatch.setattr(roads, 'way_geometries', lambda ids: {})
    monkeypatch.setattr(roads, 'route_between', lambda *a, **k: pytest.fail('no routing needed'))


def test_leg_follows_a_way_no_fix_landed_on(monkeypatch):
    fixes = [(-69.0005, 44.40104, 2), (-69.0015, 44.40104, 2), (-69.0025, 44.40046, 4), (-69.0035, 44.40046, 4)]
    _corridor(monkeypatch, fixes)
    stats = {}
    [seg] = views._build_line_segments(_run(fixes), [], PROFILE, 3600, [5], stats=stats)
    coords = [tuple(c) for c in seg['coords']]
    assert (-69.002, 44.401) in coords and (-69.002, 44.4005) in coords
    assert stats == {'graph': 3}


def test_unsnapped_spike_is_stepped_over(monkeypatch):
    fixes = [(-69.0005, 44.40104, 2), (-69.0011, 44.4013, None), (-69.0015, 44.40104, 2), (-69.0025, 44.40046, 4)]
    _corridor(monkeypatch, fixes)
    [seg] = views._build_line_segments(_run(fixes), [], PROFILE, 3600, [5])
    assert (-69.0011, 44.4013) not in [tuple(c) for c in seg['coords']]
    assert len(seg['vi']) == len(seg['raw']) == 4
    assert seg['vi'] == sorted(seg['vi'])


def test_a_mostly_road_run_snaps_every_fix(monkeypatch, matched):
    """A slow fix at a corner fails the per-point speed bar; the run decides instead."""
    seen = {}
    monkeypatch.setattr(roads, 'snappable', lambda ps: [True, True, False, True])
    def fake_snap(profile, ps, road_run=False):
        seen['road_run'] = road_run
        return {}
    monkeypatch.setattr(roads, 'snap_points_matched', fake_snap)
    views._build_line_segments(pts(), [], PROFILE, 3600, [5])
    assert seen['road_run'] is True


@pytest.mark.django_db
def test_real_corridor_query_and_snap_follow_the_unmatched_way():
    """Nothing in roads stubbed: PostGIS finds the corridor, the local snapper
    matches the fixes, and the leg across LINK (which no fix is on) follows it."""
    from django.contrib.gis.geos import LineString
    from django.core.cache import cache
    from tracker.models import RoadSegment

    cache.clear()
    for wid, coords in ((902, SIDE), (903, LINK), (904, FAR)):
        RoadSegment.objects.create(way_id=wid, highway='residential', geom=LineString(coords, srid=4326))
    RoadSegment.objects.create(way_id=999, highway='residential',
                               geom=LineString((-69.0, 44.45), (-69.01, 44.45), srid=4326))

    fixes = [(-69.0005, 44.40104, 0), (-69.0015, 44.40104, 0), (-69.0025, 44.40046, 0), (-69.0035, 44.40046, 0)]
    run = _run(fixes)
    for i, p in enumerate(run):
        p['id'] = 987_650_000 + i     # no stale snap-cache entry can answer for these

    near = roads.ways_near([(lng, lat) for lng, lat, _w in fixes])
    assert set(near) == {902, 903, 904}

    stats = {}
    [seg] = views._build_line_segments(run, [], PROFILE, 3600, [5], stats=stats)
    coords = [(round(c[0], 6), round(c[1], 6)) for c in seg['coords']]
    assert (-69.002, 44.401) in coords and (-69.002, 44.4005) in coords
    assert stats.get('chord', 0) == 0 and stats.get('graph') == 3
