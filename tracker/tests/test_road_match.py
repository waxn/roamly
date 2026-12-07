"""road_match: shortest road paths between snapped fixes over a corridor graph."""
import math
import time

import pytest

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


# -- Map matching -----------------------------------------------------------

def test_match_turns_at_the_corner_and_steps_over_a_stray_fix():
    g = rm.RoadGraph({1: W(MAIN), 2: W(SIDE)})
    pts = [(-69.00004, 44.4003, 5), (-69.00004, 44.4008, 5), (-69.0004, 44.4030, 5),   # stray, ~220m off
           (-69.0006, 44.40104, 5), (-69.0015, 44.40104, 5)]
    pos, legs = rm.match(g, pts)
    assert pos[2] is None
    assert [(i, j) for i, j, _c in legs] == [(0, 1), (1, 3), (3, 4)]
    corner = legs[1][2]
    assert (-69.0, 44.401) in corner


def test_match_keeps_ineligible_fixes_off_the_road():
    g = rm.RoadGraph({1: W(MAIN)})
    pts = [(-69.00004, 44.4003, 5), (-69.00004, 44.4008, 5), (-69.00004, 44.4015, 5)]
    pos, legs = rm.match(g, pts, eligible=[True, False, True])
    assert pos[1] is None and legs == []


def _grid(n=12, step=0.001, oneway_every=3):
    """n x n two-way grid of ~80-110m blocks, every third street one-way."""
    ways, wid = {}, 0
    for i in range(n):
        for j in range(n - 1):
            ways[wid] = W([(-69.0 + step * i, 44.4 + step * j), (-69.0 + step * i, 44.4 + step * (j + 1))],
                          oneway=(i % oneway_every == 1))
            wid += 1
            ways[wid] = W([(-69.0 + step * j, 44.4 + step * i), (-69.0 + step * (j + 1), 44.4 + step * i)],
                          oneway=(i % oneway_every == 2))
            wid += 1
    return ways


def test_noisy_drives_stay_on_the_roads_they_took():
    """Seeded drives over a grid, 10s fixes with 8m GPS noise: legs follow the true streets."""
    import random
    ways = _grid()
    g, free = rm.RoadGraph(ways), rm.RoadGraph(ways, honour_oneway=False)
    rnd = random.Random(7)
    good = total = 0
    for _ in range(8):
        while True:
            e1, e2 = rnd.randrange(len(g.edges)), rnd.randrange(len(g.edges))
            r = g.routes_from((e1, g.edges[e1].length / 2), [(e2, g.edges[e2].length / 2)], 5000).get(0)
            if r and r[0] > 800:
                break
        truth = r[1]
        cum = [0.0]
        for a, b in zip(truth, truth[1:]):
            cum.append(cum[-1] + rm.haversine_m(a[0], a[1], b[0], b[1]))
        pts, s = [], 0.0
        while s < cum[-1]:
            k = max(i for i in range(len(cum) - 1) if cum[i] <= s)
            t = (s - cum[k]) / ((cum[k + 1] - cum[k]) or 1)
            x = truth[k][0] + (truth[k + 1][0] - truth[k][0]) * t
            y = truth[k][1] + (truth[k + 1][1] - truth[k][1]) * t
            pts.append((x + rnd.gauss(0, 8) / 79500, y + rnd.gauss(0, 8) / 111320, 8))
            s += rnd.uniform(4, 14) * 10
        _pos, legs = rm.match(g, pts, free_graph=free)
        for _i, _j, coords in legs:
            total += 1
            dev = max(min(rm._project(c, truth[m], truth[m + 1])[2] for m in range(len(truth) - 1))
                      for c in coords)
            good += dev < 12
        assert sum(j - i for i, j, _c in legs) >= len(pts) - 2      # nearly every leg matched
    assert good / total >= 0.95


def test_native_matcher_agrees_with_python():
    """The Rust port (roadmatch/) against this reference; the Dockerfile runs the
    same check at build time. Skipped where it isn't built (CI's test job)."""
    import pytest
    if not rm.native_available():
        pytest.skip('roamly_roadmatch is not installed here')
    from tracker import road_match_parity
    assert road_match_parity.main() == 0


# -- Input guards (match_track) ----------------------------------------------
STREET = [(-69.0, 44.400), (-69.0, 44.401), (-69.0, 44.402), (-69.0, 44.403)]
DRIVE = [(-69.00004, 44.4003, 5), (-69.00004, 44.4012, 5), (-69.00004, 44.4027, 5)]


@pytest.fixture(params=['python', 'native'])
def side(request):
    if request.param == 'native' and not rm.native_available():
        pytest.skip('roamly_roadmatch is not installed here')
    return request.param == 'native'


@pytest.mark.parametrize('bad', [math.nan, math.inf, -math.inf, 1e300])
def test_fixes_without_a_real_position_are_stepped_over(side, bad):
    """A NaN/inf/huge fix used to raise in Python (int(nan // c)) and reach the
    native matcher unchecked; now it is skipped and the chain carries on."""
    pts = [DRIVE[0], (bad, 44.4008, 5), DRIVE[1], (-69.00004, bad, None), DRIVE[2]]
    pos, legs = rm.match_track({1: W(STREET)}, pts, None, True, native=side)
    assert len(pos) == 5 and pos[1] is None and pos[3] is None
    assert all(pos[i] is not None for i in (0, 2, 4))
    assert [(i, j) for i, j, _c in legs] == [(0, 2), (2, 4)]


def test_a_non_finite_accuracy_reads_as_unknown(side):
    a = rm.match_track({1: W(STREET)}, [(x, y, None) for x, y, _a in DRIVE], native=side)
    b = rm.match_track({1: W(STREET)}, [(x, y, math.nan) for x, y, _a in DRIVE], native=side)
    assert a == b


def test_eligible_follows_the_kept_fixes(side):
    pts = [DRIVE[0], (math.nan, math.nan, 5), DRIVE[1], DRIVE[2]]
    pos, legs = rm.match_track({1: W(STREET)}, pts, [True, True, False, True], True, native=side)
    assert pos[1] is None and pos[2] is None and legs == []


def test_a_way_with_an_invalid_coordinate_is_dropped(side):
    bad = [(-69.0, 44.400), (math.nan, 44.401), (-69.0, 44.403)]
    pos, legs = rm.match_track({1: W(bad)}, DRIVE, native=side)
    assert pos == [None, None, None] and legs == []
    pos, _legs = rm.match_track({1: W(bad), 2: W(STREET)}, DRIVE, native=side)
    assert all(p is not None for p in pos)


def test_an_oversized_segment_is_cut_out_and_the_way_split(side, monkeypatch):
    """The way that took a worker down ran from a real road to (0, 0): ~170
    million index cells. Shown here just over a lowered cap, so a regressed
    guard costs a few cells, not gigabytes."""
    monkeypatch.setattr(rm, 'MAX_SEGMENT_CELLS', 100)
    jump = (-69.0 + 0.0219, 44.403 + 0.0219)          # 12 x 12 cells away
    way = STREET + [jump, (jump[0] + 0.0005, jump[1])]
    parts = rm._sanitise_ways({7: W(way)})
    assert [(k, len(cs)) for k, cs, _o in parts] == [((7, 0), 4), ((7, 1), 2)]
    pos, legs = rm.match_track({7: W(way)}, DRIVE, native=side)
    assert all(p is not None for p in pos) and len(legs) == 2


def test_a_corridor_too_large_to_index_is_refused(side, monkeypatch):
    monkeypatch.setattr(rm, 'MAX_INDEX_CELLS', 8)
    with pytest.raises(ValueError):
        rm.match_track({1: W(STREET), 2: W(LINK), 3: W(FAR)}, DRIVE, native=side)


class _Boom(BaseException):
    """Stands in for pyo3's PanicException, which derives from BaseException."""


class _FailingNative:
    def __init__(self, exc):
        self.exc, self.calls = exc, 0

    def match_track(self, *a):
        self.calls += 1
        raise self.exc


@pytest.mark.parametrize('exc', [RuntimeError('panicked'), _Boom('panicked')])
def test_a_native_failure_falls_back_to_python_and_logs_once(monkeypatch, caplog, exc):
    stub = _FailingNative(exc)
    monkeypatch.setattr(rm, '_native', stub)
    monkeypatch.setattr(rm, '_native_failure_logged', False)
    expected = rm.match_track({1: W(STREET)}, DRIVE, native=False)
    with caplog.at_level('WARNING', logger='tracker.road_match'):
        assert rm.match_track({1: W(STREET)}, DRIVE) == expected
        assert rm.match_track({1: W(STREET)}, DRIVE) == expected
    assert stub.calls == 2
    assert sum('native matcher failed' in r.getMessage() for r in caplog.records) == 1


def test_a_forced_native_failure_is_raised(monkeypatch):
    """The parity check forces native=True: a failure must fail it, not quietly
    compare Python with Python."""
    monkeypatch.setattr(rm, '_native', _FailingNative(RuntimeError('panicked')))
    with pytest.raises(RuntimeError):
        rm.match_track({1: W(STREET)}, DRIVE, native=True)


def test_keyboard_interrupt_is_not_swallowed(monkeypatch):
    monkeypatch.setattr(rm, '_native', _FailingNative(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        rm.match_track({1: W(STREET)}, DRIVE)
