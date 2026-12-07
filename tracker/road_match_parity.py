"""Check the Rust map matcher against the Python reference.

Django-free, so the Dockerfile can run it right after installing the
extension: `python -m tracker.road_match_parity`. Exits non-zero (failing the
image build) if the native matcher is missing or disagrees with
road_match.match on any of a set of seeded noisy drives over a synthetic
street grid with one-way streets, a roundabout, ineligible fixes and stray
fixes far from any road, plus one drive through the input guards (invalid
fixes, an invalid way, an oversized segment).
"""
import math
import random
import sys
import time

from tracker import road_match as rm

TOL = 1e-9


def grid_ways(n=14, step=0.001):
    ways, wid = {}, 0
    for i in range(n):
        for j in range(n - 1):
            ways[wid] = {'coords': [(-69.0 + step * i, 44.4 + step * j), (-69.0 + step * i, 44.4 + step * (j + 1))],
                         'oneway': i % 3 == 1}
            wid += 1
            ways[wid] = {'coords': [(-69.0 + step * j, 44.4 + step * i), (-69.0 + step * (j + 1), 44.4 + step * i)],
                         'oneway': i % 4 == 2}
            wid += 1
    # A curved road and a one-way roundabout, so edges have interior vertices.
    ways[wid] = {'coords': [(-69.0 + 0.0005 * k, 44.4 + 0.0003 * math.sin(k / 2.0)) for k in range(25)],
                 'oneway': False}
    wid += 1
    ring = [(-68.9935 + 0.0004 * math.cos(a / 8 * 2 * math.pi), 44.4065 + 0.0003 * math.sin(a / 8 * 2 * math.pi))
            for a in range(9)]
    ring[-1] = ring[0]
    ways[wid] = {'coords': ring, 'oneway': True}
    return ways


def drives(ways, seed, count):
    g = rm.RoadGraph(ways)
    rnd = random.Random(seed)
    out = []
    while len(out) < count:
        e1, e2 = rnd.randrange(len(g.edges)), rnd.randrange(len(g.edges))
        r = g.routes_from((e1, g.edges[e1].length / 2), [(e2, g.edges[e2].length / 2)], 6000).get(0)
        if not r or r[0] < 600:
            continue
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
            noise = rnd.choice([3, 6, 10, 18])
            acc = rnd.choice([None, 0, 4, 8, 15, 40])
            pts.append((x + rnd.gauss(0, noise) / 79500, y + rnd.gauss(0, noise) / 111320, acc))
            if rnd.random() < 0.05:      # a stray fix nowhere near a road
                pts.append((x + 0.004, y + 0.004, 10))
            s += rnd.uniform(3, 16) * 10
        eligible = [rnd.random() > 0.04 for _ in pts]
        out.append((pts, eligible if rnd.random() < 0.5 else None, rnd.random() < 0.85))
    return out


def guarded_case(ways, pts):
    """The input guards (road_match._sanitise_*) in front of both matchers:
    fixes with NaN / infinite / out-of-range positions or a NaN accuracy, a
    way with a NaN vertex, and a way with a segment just over
    MAX_SEGMENT_CELLS (~0.6 degrees on the diagonal), which is cut out."""
    ways = dict(ways)
    ways['nan'] = {'coords': [(-69.0, 44.4), (float('nan'), 44.401), (-69.0, 44.402)], 'oneway': False}
    ways['jump'] = {'coords': [(-69.0, 44.41), (-69.0005, 44.41), (-68.4, 45.01), (-68.3995, 45.01)],
                    'oneway': False}
    pts = list(pts)
    for k, bad in enumerate([(float('nan'), 44.4, 5), (-69.0, float('inf'), 5), (1e300, 1e300, None),
                             (pts[3][0], pts[3][1], float('nan'))]):
        pts.insert(2 + 3 * k, bad)
    return ways, pts


def same(a, b):
    pa, la = a
    pb, lb = b
    if len(pa) != len(pb) or len(la) != len(lb):
        return 'length'
    for x, y in zip(pa, pb):
        if (x is None) != (y is None):
            return 'matched/unmatched differs'
        if x is not None and (abs(x[0] - y[0]) > TOL or abs(x[1] - y[1]) > TOL):
            return f'position {x} != {y}'
    for (i, j, c), (i2, j2, c2) in zip(la, lb):
        if (i, j) != (i2, j2):
            return f'leg {(i, j)} != {(i2, j2)}'
        if len(c) != len(c2):
            return f'leg {(i, j)} has {len(c)} vs {len(c2)} points'
        for p, q in zip(c, c2):
            if abs(p[0] - q[0]) > TOL or abs(p[1] - q[1]) > TOL:
                return f'leg {(i, j)} point {p} != {q}'
    return None


def main():
    if not rm.native_available():
        print('road_match_parity: roamly_roadmatch is not installed', file=sys.stderr)
        return 1
    ways = grid_ways()
    cases = drives(ways, seed=11, count=40)
    t_py = t_rs = 0.0
    legs = 0
    for n, (pts, eligible, honour) in enumerate(cases):
        t0 = time.perf_counter()
        py = rm.match_track(ways, pts, eligible, honour, native=False)
        t1 = time.perf_counter()
        rs = rm.match_track(ways, pts, eligible, honour, native=True)
        t2 = time.perf_counter()
        t_py += t1 - t0
        t_rs += t2 - t1
        legs += len(py[1])
        diff = same(py, rs)
        if diff:
            print(f'road_match_parity: case {n} differs: {diff}', file=sys.stderr)
            return 1
    gways, gpts = guarded_case(ways, cases[0][0])
    diff = same(rm.match_track(gways, gpts, None, True, native=False),
                rm.match_track(gways, gpts, None, True, native=True))
    if diff:
        print(f'road_match_parity: guarded case differs: {diff}', file=sys.stderr)
        return 1
    print(f'road_match_parity: {len(cases)} drives, {legs} legs identical; '
          f'python {t_py * 1000:.0f}ms, native {t_rs * 1000:.0f}ms')
    return 0


if __name__ == '__main__':
    sys.exit(main())
