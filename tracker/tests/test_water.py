"""Boats: telling a ferry from a bridge, a train, a plane and a shore walk.

The bug this guards: a flight was counted as ground travel, and "boat" is a new
mode that must not be handed to the things that look like it. So:

* a car on a bridge over water is on a road (the road share vetoes it);
* a train crossing a bridge is mostly land (the water share is small), and fast;
* a plane over the sea is decided before this and is faster than any boat;
* a walk on a lakeside path is slower than a boat and inside the 30 m margin;
* missing water data is "can't say", never "boat".

No database: the decision and the coastline geometry are plain Python.
"""
from tracker import water


def _decide(p85=9.0, duration_s=1800, km=16.0, water_share=0.95, road_share=None):
    return water.boat_decision(p85, duration_s, km, water_share, road_share)


def test_a_ferry_is_a_boat():
    assert _decide()
    assert _decide(road_share=0.05)


def test_a_car_on_a_bridge_over_water_is_not_a_boat():
    # Every fix is over the water, and every fix is on the bridge road.
    assert not _decide(p85=25.0, water_share=0.95, road_share=0.95)


def test_a_train_crossing_a_bridge_is_not_a_boat():
    # Mostly land (its water share is small) and faster than any boat.
    assert not _decide(p85=60.0, water_share=0.9)
    assert not _decide(p85=30.0, water_share=0.15)


def test_a_plane_over_the_sea_is_not_a_boat():
    assert not _decide(p85=230.0, water_share=1.0)
    assert not _decide(p85=55.0, water_share=1.0)


def test_a_walk_on_a_lakeside_path_is_not_a_boat():
    assert not _decide(p85=1.4, water_share=0.8)


def test_missing_water_data_is_never_a_boat():
    assert not _decide(water_share=None)


def test_a_short_paddle_across_a_pond_is_not_a_journey():
    assert not _decide(duration_s=120, km=0.2)
    assert not _decide(duration_s=1800, km=0.4)


def test_unknown_roads_do_not_veto_a_boat():
    assert _decide(road_share=None)


def test_a_boat_that_hugs_the_shore_but_is_mostly_land_by_the_data_is_not_called():
    assert not _decide(water_share=0.5)


# ── Which side of the coastline is the sea ───────────────────────────────────
# OSM draws the coast with land on the LEFT, so the sea is on the right.

EAST = [(-70.0, 44.0), (-69.9, 44.0)]            # land to the north


def test_the_sea_is_to_the_right_of_the_coast():
    assert water.seaward(EAST, 43.99, -69.95)         # south: at sea
    assert not water.seaward(EAST, 44.01, -69.95)     # north: on land


def test_an_inside_corner_and_a_headland_tip():
    # East, then north: land fills the inside of the corner.
    corner = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    assert not water.seaward(corner, 0.5, 0.5)
    assert water.seaward(corner, -1.0, 2.0)           # off the vertex, beyond the corner
    # East, then south: a tip. Beyond it, up and to the right, is land.
    tip = [(0.0, 0.0), (1.0, 0.0), (1.0, -1.0)]
    assert not water.seaward(tip, 1.0, 2.0)
    assert water.seaward(tip, -1.0, 0.5)


def test_a_coast_of_one_point_says_nothing():
    assert water.seaward([(0.0, 0.0)], 1.0, 1.0) is False


# ── What Overpass hands back ─────────────────────────────────────────────────

def _way(i, coords, **tags):
    return {'type': 'way', 'id': i, 'tags': tags,
            'geometry': [{'lon': x, 'lat': y} for x, y in coords]}


def test_parse_keeps_coast_order_and_ferries_and_big_lakes_only():
    lake = [(0, 0), (0.01, 0), (0.01, 0.01), (0, 0.01), (0, 0)]       # ~1.5 km across
    pond = [(0, 0), (0.0005, 0), (0.0005, 0.0005), (0, 0.0005), (0, 0)]  # ~70 m
    els = [
        _way(1, [(0, 0), (1, 0), (2, 1)], natural='coastline'),
        _way(2, lake, natural='water', name='Mere'),
        _way(3, pond, natural='water'),
        _way(4, [(0, 0), (0.5, 0.5)], route='ferry'),
        _way(5, [(0, 0), (1, 1), (2, 3)], highway='primary'),
        _way(6, lake[:-1], natural='water'),                            # not closed
        {'type': 'relation', 'id': 7, 'tags': {'route': 'ferry'}, 'members': [
            {'type': 'way', 'geometry': [{'lon': 0, 'lat': 0}, {'lon': 1, 'lat': 0}]},
            {'type': 'node'}]},
        {'type': 'relation', 'id': 8, 'tags': {'natural': 'water'}, 'members': []},
    ]
    out = {f['ref']: f for f in water.parse_elements(els)}
    assert sorted(out) == ['r7', 'w1', 'w2', 'w4']
    assert out['w1']['kind'] == 'coast' and out['w1']['lines'] == [[(0, 0), (1, 0), (2, 1)]]
    assert out['w2']['kind'] == 'water' and out['w2']['name'] == 'Mere'
    assert out['w4']['kind'] == 'ferry' and out['r7']['kind'] == 'ferry'


def test_sample_spreads_over_the_middle_of_a_journey():
    rows = [{'latitude': 44.0 + i * 0.001, 'longitude': -70.0, 'accuracy': 5} for i in range(200)]
    s = water.sample_fixes(rows)
    assert 10 <= len(s) <= 14
    assert s[0][0] > 44.0 + 19 * 0.001 and s[-1][0] < 44.0 + 181 * 0.001
    vague = [{'latitude': 44.0, 'longitude': -70.0, 'accuracy': 500}] * 50
    assert water.sample_fixes(vague) == []
