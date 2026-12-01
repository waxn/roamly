"""road_match: following the matched ways between consecutive snapped fixes."""
from tracker import road_match as rm

# A small grid near the equator-ish latitude used elsewhere in the tests.
# ~111m per 0.001 deg of latitude.
MAIN = [(-69.000, 44.400), (-69.000, 44.401), (-69.000, 44.402), (-69.000, 44.403)]   # north-south, bends nowhere
CURVE = [(-69.000, 44.403), (-68.999, 44.4035), (-68.998, 44.4037), (-68.997, 44.4037)]  # leaves MAIN's end eastward
SIDE = [(-69.000, 44.401), (-69.001, 44.401), (-69.002, 44.401)]   # T-junction off MAIN's 2nd vertex, westward
LINK = [(-69.002, 44.401), (-69.002, 44.4005)]                      # short connector off SIDE's end
FAR = [(-69.002, 44.4005), (-69.003, 44.4005), (-69.004, 44.4005)]  # reached only through LINK


def W(coords, oneway=False):
    return {'coords': coords, 'oneway': oneway}


def at(ways, wid, pt):
    return {'way': wid, 'pos': rm.locate(ways[wid]['coords'], pt)}


def test_same_way_follows_the_way_and_its_vertices():
    ways = {1: W(MAIN)}
    a = at(ways, 1, (-69.0001, 44.4002))
    b = at(ways, 1, (-69.0001, 44.4025))
    p = rm.leg_path(ways, a, b)
    # Starts and ends on the road, passes through both interior vertices.
    assert abs(p[0][0] + 69.0) < 1e-9 and abs(p[0][1] - 44.4002) < 1e-6
    assert (-69.000, 44.401) in p and (-69.000, 44.402) in p
    assert abs(p[-1][1] - 44.4025) < 1e-6


def test_same_way_backwards_is_reversed():
    ways = {1: W(MAIN)}
    a = at(ways, 1, (-69.0, 44.4025))
    b = at(ways, 1, (-69.0, 44.4002))
    p = rm.leg_path(ways, a, b)
    lats = [c[1] for c in p]
    assert lats == sorted(lats, reverse=True)
    assert (-69.000, 44.402) in p and (-69.000, 44.401) in p


def test_same_segment_is_a_straight_piece():
    ways = {1: W(MAIN)}
    p = rm.leg_path(ways, at(ways, 1, (-69.0, 44.4001)), at(ways, 1, (-69.0, 44.4008)))
    assert len(p) == 2


def test_turn_onto_another_road_goes_through_the_junction():
    """A corner between two fixes 10s apart: the line turns at the junction
    instead of cutting the corner."""
    ways = {1: W(MAIN), 2: W(SIDE)}
    a = at(ways, 1, (-69.0, 44.4003))
    b = at(ways, 2, (-69.0015, 44.401))
    p = rm.leg_path(ways, a, b)
    assert (-69.000, 44.401) in p             # the junction vertex
    assert (-69.001, 44.401) in p             # and along SIDE
    assert rm.acceptable(p, (-69.0, 44.4003), (-69.0015, 44.401))


def test_curve_at_the_end_of_a_way():
    ways = {1: W(MAIN), 2: W(CURVE)}
    p = rm.leg_path(ways, at(ways, 1, (-69.0, 44.4025)), at(ways, 2, (-68.9975, 44.4037)))
    assert (-69.000, 44.403) in p and (-68.999, 44.4035) in p and (-68.998, 44.4037) in p


def test_one_connector_in_between():
    ways = {2: W(SIDE), 3: W(LINK), 4: W(FAR)}
    p = rm.leg_path(ways, at(ways, 2, (-69.0012, 44.401)), at(ways, 4, (-69.0035, 44.4005)))
    assert p is not None
    assert (-69.002, 44.401) in p and (-69.002, 44.4005) in p


def test_unconnected_ways_say_nothing():
    ways = {1: W(MAIN), 4: W(FAR)}
    assert rm.leg_path(ways, at(ways, 1, (-69.0, 44.4002)), at(ways, 4, (-69.0035, 44.4005))) is None


def test_missing_way_says_nothing():
    ways = {1: W(MAIN)}
    a = at(ways, 1, (-69.0, 44.4002))
    assert rm.leg_path(ways, a, {'way': 99, 'pos': (0, 0.0, (0, 0))}) is None


# A square roundabout drawn anticlockwise and closed (first == last).
RING = [(-69.0, 44.40), (-68.999, 44.40), (-68.999, 44.401), (-69.0, 44.401), (-69.0, 44.40)]


def test_oneway_roundabout_goes_round_the_right_way():
    ways = {1: W(RING, oneway=True)}
    # From the north side's west end to the south side's west end: drawing
    # direction says go west->south via the closing vertex, never back east.
    a = at(ways, 1, (-68.9995, 44.401))       # on segment 2 (north edge, heading west)
    b = at(ways, 1, (-68.9995, 44.40))        # on segment 0 (south edge, heading east)
    p = rm.leg_path(ways, a, b)
    assert (-69.0, 44.401) in p and (-69.0, 44.40) in p
    assert (-68.999, 44.401) not in p


def test_twoway_loop_takes_the_shorter_side():
    ways = {1: W(RING, oneway=False)}
    a = at(ways, 1, (-68.9995, 44.40))        # south edge
    b = at(ways, 1, (-69.0, 44.4005))         # west edge: closer going backwards
    p = rm.leg_path(ways, a, b)
    assert (-68.999, 44.401) not in p


def test_detour_guard():
    a, b = (-69.0, 44.400), (-69.0, 44.401)   # ~111m apart
    assert rm.acceptable([a, (-69.0005, 44.4005), b], a, b)
    loop = [a, (-69.004, 44.400), (-69.004, 44.401), b]   # ~750m round the block
    assert not rm.acceptable(loop, a, b)
    assert not rm.acceptable([a], a, b)
