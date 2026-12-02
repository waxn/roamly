"""road_match: shortest road paths between snapped fixes over a corridor graph."""
import time

from tracker import road_match as rm

# A small grid; ~111m per 0.001 deg of latitude.
MAIN = [(-69.000, 44.400), (-69.000, 44.401), (-69.000, 44.402), (-69.000, 44.403)]   # north-south
CURVE = [(-69.000, 44.403), (-68.999, 44.4035), (-68.998, 44.4037), (-68.997, 44.4037)]  # leaves MAIN's end eastward
SIDE = [(-69.000, 44.401), (-69.001, 44.401), (-69.002, 44.401)]   # T-junction off MAIN's 2nd vertex, westward
LINK = [(-69.002, 44.401), (-69.002, 44.4005)]                      # short connector off SIDE's end
FAR = [(-69.002, 44.4005), (-69.003, 44.4005), (-69.004, 44.4005)]  # reached only through LINK


def W(coords, oneway=False):
    return {'coords': coords, 'oneway': oneway}


def leg(ways, wa, a, wb, b, honour_oneway=True):
    g = rm.RoadGraph(ways, honour_oneway=honour_oneway)
    return g.path(g.place(wa, a), g.place(wb, b), rm.max_path_m(a, b))


def test_same_way_follows_the_way_and_its_vertices():
    p = leg({1: W(MAIN)}, 1, (-69.0, 44.4002), 1, (-69.0, 44.4025))
    assert abs(p[0][1] - 44.4002) < 1e-6 and abs(p[-1][1] - 44.4025) < 1e-6
    assert (-69.000, 44.401) in p and (-69.000, 44.402) in p


def test_same_way_backwards_is_reversed():
    p = leg({1: W(MAIN)}, 1, (-69.0, 44.4025), 1, (-69.0, 44.4002))
    lats = [c[1] for c in p]
    assert lats == sorted(lats, reverse=True)
    assert (-69.000, 44.402) in p and (-69.000, 44.401) in p


def test_same_segment_is_a_straight_piece():
    assert len(leg({1: W(MAIN)}, 1, (-69.0, 44.4001), 1, (-69.0, 44.4008))) == 2


def test_turn_onto_another_road_goes_through_the_junction():
    """A corner between two fixes 10s apart turns at the junction instead of cutting it."""
    p = leg({1: W(MAIN), 2: W(SIDE)}, 1, (-69.0, 44.4003), 2, (-69.0015, 44.401))
    assert (-69.000, 44.401) in p and (-69.001, 44.401) in p


def test_curve_at_the_end_of_a_way():
    p = leg({1: W(MAIN), 2: W(CURVE)}, 1, (-69.0, 44.4025), 2, (-68.9975, 44.4037))
    assert (-69.000, 44.403) in p and (-68.999, 44.4035) in p and (-68.998, 44.4037) in p


def test_way_no_fix_landed_on_is_followed():
    """Fixes on SIDE and FAR only; LINK between them came from the corridor."""
    p = leg({2: W(SIDE), 3: W(LINK), 4: W(FAR)}, 2, (-69.0012, 44.401), 4, (-69.0035, 44.4005))
    assert (-69.002, 44.401) in p and (-69.002, 44.4005) in p and (-69.003, 44.4005) in p


def test_several_ways_in_between():
    """OSM splits a road at every tag change: three short pieces between two fixes."""
    pieces = {i: W([(-69.0, 44.400 + 0.0004 * i), (-69.0, 44.400 + 0.0004 * (i + 1))]) for i in range(6)}
    p = leg(pieces, 0, (-69.0, 44.4001), 5, (-69.0, 44.4023))
    assert abs(p[0][1] - 44.4001) < 1e-6 and abs(p[-1][1] - 44.4023) < 1e-6
    assert all(c in p for c in [(-69.0, 44.4004), (-69.0, 44.4008), (-69.0, 44.4020)])


def test_unconnected_ways_say_nothing():
    assert leg({1: W(MAIN), 4: W(FAR)}, 1, (-69.0, 44.4002), 4, (-69.0035, 44.4005)) is None


def test_unknown_way_cannot_be_placed():
    g = rm.RoadGraph({1: W(MAIN)})
    assert g.place(99, (-69.0, 44.4)) is None
    assert 99 not in g and 1 in g


# A square roundabout drawn anticlockwise and closed (first == last).
RING = [(-69.0, 44.40), (-68.999, 44.40), (-68.999, 44.401), (-69.0, 44.401), (-69.0, 44.40)]


def test_oneway_roundabout_goes_round_the_right_way():
    # North edge (heading west) to south edge (heading east): via the west side.
    p = leg({1: W(RING, oneway=True)}, 1, (-68.9995, 44.401), 1, (-68.9995, 44.40))
    assert (-69.0, 44.401) in p and (-69.0, 44.40) in p
    assert (-68.999, 44.401) not in p


def test_twoway_loop_takes_the_shorter_side():
    p = leg({1: W(RING)}, 1, (-68.9995, 44.40), 1, (-69.0, 44.4005))
    assert (-68.999, 44.401) not in p


def test_oneway_is_not_driven_backwards_but_is_walked():
    ways = {1: W(MAIN, oneway=True), 2: W(SIDE)}
    # From SIDE onto MAIN southwards: against MAIN's direction.
    a, b = (-69.0015, 44.401), (-69.0, 44.4003)
    assert leg(ways, 2, a, 1, b) is None
    assert leg(ways, 2, a, 1, b, honour_oneway=False) is not None


def test_oneway_wobble_backwards_is_a_short_step():
    p = leg({1: W(MAIN, oneway=True)}, 1, (-69.0, 44.40205), 1, (-69.0, 44.4020))
    assert len(p) == 2


def test_detour_limit_rejects_round_the_block():
    # Two parallel streets joined only far to the north: fixes across from each other.
    west = [(-69.001, 44.400), (-69.001, 44.405)]
    east = [(-69.000, 44.400), (-69.000, 44.405)]
    top = [(-69.001, 44.405), (-69.000, 44.405)]
    assert leg({1: W(west), 2: W(east), 3: W(top)}, 1, (-69.001, 44.4001), 2, (-69.0, 44.4001)) is None


def test_detour_guard():
    a, b = (-69.0, 44.400), (-69.0, 44.401)
    assert rm.acceptable([a, (-69.0005, 44.4005), b], a, b)
    assert not rm.acceptable([a, (-69.004, 44.400), (-69.004, 44.401), b], a, b)
    assert not rm.acceptable([a], a, b)


def test_a_day_of_fixes_is_fast():
    """A 40x40 grid of two-way streets and 2,000 legs: well under a second."""
    ways, wid = {}, 0
    for i in range(40):
        for j in range(39):
            ways[wid] = W([(-69.0 + 0.001 * i, 44.4 + 0.001 * j), (-69.0 + 0.001 * i, 44.4 + 0.001 * (j + 1))])
            wid += 1
            ways[wid] = W([(-69.0 + 0.001 * j, 44.4 + 0.001 * i), (-69.0 + 0.001 * (j + 1), 44.4 + 0.001 * i)])
            wid += 1
    t0 = time.perf_counter()
    g = rm.RoadGraph(ways)
    # Drive north up column 5, 25m per fix, crossing a junction every 4 fixes.
    pts = [(-68.995, 44.4 + 0.000225 * k) for k in range(2000 // 13)]
    found = 0
    for _ in range(13):
        prev = None
        for k, pt in enumerate(pts):
            j = min(38, int((pt[1] - 44.4) / 0.001))
            pos = g.place(5 * 78 + 2 * j, pt)
            if prev is not None and g.path(prev[0], pos, rm.max_path_m(prev[1], pt)):
                found += 1
            prev = (pos, pt)
    assert found >= 12 * len(pts)
    assert time.perf_counter() - t0 < 1.0
