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
REMOTE = SimpleNamespace(snap_to_roads=True, road_provider_resolved='osrm', osrm_url='http://osrm.test',
                         mapbox_token='')


@pytest.fixture(autouse=True)
def _fresh_cache():
    # Matched runs are cached by content, so one test's run would answer the next's.
    from django.core.cache import cache
    cache.clear()
    yield
    cache.clear()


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


def _osrm_reply(chunk):
    """A Map Matching answer: every fix matched on the road, one matching, and
    each leg's step geometry passing through a bend no fix is on."""
    tps, legs = [], []
    for w, p in enumerate(chunk):
        tps.append({'location': [p[0], 44.401], 'matchings_index': 0, 'waypoint_index': w})
    for a, b in zip(chunk, chunk[1:]):
        mid = [(a[0] + b[0]) / 2, 44.4011]
        legs.append({'steps': [{'geometry': {'type': 'LineString',
                                             'coordinates': [[a[0], 44.401], mid]}},
                               {'geometry': {'type': 'LineString',
                                             'coordinates': [mid, [b[0], 44.401]]}}]})
    return {'code': 'Ok', 'tracepoints': tps, 'matchings': [{'legs': legs}]}


def test_remote_provider_draws_the_matched_road_geometry(monkeypatch):
    calls = []

    def fake(profile, provider, chunk, mode):
        calls.append(len(chunk))
        return _osrm_reply(chunk)
    monkeypatch.setattr(roads, '_match_request', fake)
    stats = {}
    fixes = [(-69.0005, 44.40104), (-69.0015, 44.40104), (-69.0025, 44.40104)]
    [seg] = views._build_line_segments(run(fixes), [], REMOTE, 3600, [5], stats=stats)
    assert calls == [3]
    assert on(seg['coords'], (-69.001, 44.4011)) and on(seg['coords'], (-69.002, 44.4011))
    assert stats['graph'] == 2 and 'chord' not in stats
    assert len(seg['vi']) == 3 and seg['routed']


def test_remote_requests_share_their_boundary_fix(monkeypatch):
    sizes = []

    def fake(profile, provider, chunk, mode):
        sizes.append(len(chunk))
        return _osrm_reply(chunk)
    monkeypatch.setattr(roads, '_match_request', fake)
    stats = {}
    fixes = [(-69.0 - 0.0002 * i, 44.40104) for i in range(150)]
    views._build_line_segments(run(fixes), [], REMOTE, 36000, [5], stats=stats)
    assert sizes == [100, 51]                      # 100 + 51 - 1 shared = 150
    assert stats['graph'] == 149 and 'chord' not in stats


def test_remote_budget_runs_out_and_the_run_is_not_cached(monkeypatch):
    monkeypatch.setattr(roads, '_match_request', lambda *a, **k: pytest.fail('budget is spent'))
    stats = {}
    [seg] = views._build_line_segments(run(CORNER), [], REMOTE, 3600, [0], stats=stats)
    assert seg['coords'] == seg['raw']
    assert stats['chord_budget'] == 3 and stats['incomplete_runs'] == 1
    # Next load, with budget, matches it: nothing stale was cached.
    monkeypatch.setattr(roads, '_match_request', lambda p, pr, chunk, m: _osrm_reply(chunk))
    stats = {}
    views._build_line_segments(run(CORNER), [], REMOTE, 3600, [5], stats=stats)
    assert stats['graph'] == 3


def test_remote_no_match_and_gaps_become_chords(monkeypatch):
    def fake(profile, provider, chunk, mode):
        reply = _osrm_reply(chunk)
        reply['tracepoints'][1] = None             # fix 1 matched nowhere
        return reply
    monkeypatch.setattr(roads, '_match_request', fake)
    stats = {}
    fixes = [(-69.0005, 44.40104), (-69.0015, 44.40104), (-69.0025, 44.40104)]
    views._build_line_segments(run(fixes), [], REMOTE, 3600, [5], stats=stats)
    assert stats['chord'] == 2 and stats['chord_no_candidate'] == 2


def test_matched_runs_are_cached(corridor, monkeypatch):
    stats = {}
    [first] = views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], stats=stats)
    monkeypatch.setattr(roads, 'ways_near', lambda *a, **k: pytest.fail('should come from the cache'))
    stats = {}
    [again] = views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], stats=stats)
    assert again == first
    assert stats['cached_runs'] == 1 and stats['graph'] == 3



def test_a_failed_local_match_is_not_cached(corridor, monkeypatch):
    from tracker import road_match

    def panic(*a, **k):
        raise RuntimeError('matcher panicked')
    monkeypatch.setattr(road_match, 'match_track', panic)
    stats = {}
    [seg] = views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], stats=stats)
    assert not seg['snapped']
    monkeypatch.undo()
    corridor_ways = dict(WAYS)
    monkeypatch.setattr(roads, 'ways_near', lambda coords, radius_m=250.0: corridor_ways)
    stats = {}
    [again] = views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5], stats=stats)
    assert 'cached_runs' not in stats and again['snapped']

def test_an_edited_point_misses_the_cache(corridor):
    views._build_line_segments(run(CORNER), [], LOCAL, 3600, [5])
    moved = run(CORNER)
    moved[2]['lat'] += 0.00001
    stats = {}
    views._build_line_segments(moved, [], LOCAL, 3600, [5], stats=stats)
    assert 'cached_runs' not in stats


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
