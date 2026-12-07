"""Road-following path reconstruction between consecutive snapped fixes.

Django-free on purpose (like flight_evidence.py): everything here is pure
geometry over plain lists, so it is unit-tested without PostGIS.

Snapping puts each fix *on* a road; this is what makes the line *follow* it
between fixes. Trip Lines loads every road in a corridor round a run once,
builds a junction graph from it ([RoadGraph]), places each snapped fix on its
edge, and draws each leg as the shortest road path between consecutive fixes,
capped at a detour limit. Because the graph holds *every* nearby road, not
only the ways some fix landed on, a leg that crosses a junction link, a bridge
stub or a short split of the road that no 10-second fix happened to touch
still follows the kerb.

An earlier version only searched the ways the fixes had matched (plus one
connector between them). OSM splits ways constantly, so a leg that skipped a
way fell through to a budgeted A* call per leg, the budget ran out early in any
real day, and everything after it was drawn as a straight chord.
"""

import heapq
import logging
import math

logger = logging.getLogger(__name__)

# A path this much longer than the straight line between its ends is a bad
# match (the wrong carriageway, round the block) and loses to the chord. Plus
# a little absolute slack, so a short hop round a tight corner (where the ratio
# alone is jumpy) still follows the kerb.
MAX_DETOUR = 2.5
DETOUR_SLACK_M = 40.0
# Going backwards along a one-way this little is GPS wobble while stopped at a
# light, not a U-turn: draw the short backward step instead of a loop round
# the block (which the detour guard would reject anyway, leaving a chord).
ONEWAY_WOBBLE_M = 15.0


def haversine_m(lng1, lat1, lng2, lat2):
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def path_length_m(coords):
    return sum(haversine_m(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
               for i in range(len(coords) - 1))


def vkey(c):
    """Vertex identity: connected OSM ways carry the identical coordinate."""
    return (round(c[0], 7), round(c[1], 7))


def max_path_m(a_pt, b_pt):
    """Longest road path still believable between two points (see acceptable)."""
    return haversine_m(a_pt[0], a_pt[1], b_pt[0], b_pt[1]) * MAX_DETOUR + DETOUR_SLACK_M


def acceptable(path, a_pt, b_pt):
    """Is this path a believable road between the two points, versus the chord?"""
    if not path or len(path) < 2:
        return False
    return path_length_m(path) <= max_path_m(a_pt, b_pt)


def _project(pt, s1, s2):
    """(t, point, distance_m) of pt's closest point on s1->s2 (planar, cos-scaled)."""
    scale = math.cos(math.radians(pt[1])) or 1e-9
    ax, ay = s1[0] * scale, s1[1]
    bx, by = s2[0] * scale, s2[1]
    px, py = pt[0] * scale, pt[1]
    dx, dy = bx - ax, by - ay
    den = dx * dx + dy * dy
    t = 0.0 if den <= 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / den))
    q = ((ax + dx * t) / scale, ay + dy * t)
    return t, q, haversine_m(pt[0], pt[1], q[0], q[1])


def locate(coords, pt):
    """Position of `pt` on the polyline `coords`: (seg_index, t, (lng, lat))."""
    best = None
    for i in range(len(coords) - 1):
        t, q, d = _project(pt, coords[i], coords[i + 1])
        if best is None or d < best[0]:
            best = (d, i, t, q)
    if best is None:
        return None
    return best[1], best[2], best[3]


def _append(out, c):
    if not out or vkey(c) != vkey(out[-1]):
        out.append(c)


class _Edge:
    """A stretch of one way between two junctions."""
    __slots__ = ('coords', 'cum', 'length', 'oneway', 'u', 'v')

    def __init__(self, coords, oneway):
        self.coords = coords
        cum = [0.0]
        for i in range(len(coords) - 1):
            cum.append(cum[-1] + haversine_m(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1]))
        self.cum = cum
        self.length = cum[-1]
        self.oneway = oneway
        self.u = vkey(coords[0])
        self.v = vkey(coords[-1])

    def slice(self, oa, ob):
        """Geometry from offset oa to offset ob (metres along the edge), either direction."""
        pa, ia = self._at(oa)
        pb, ib = self._at(ob)
        out = [pa]
        if oa <= ob:
            for c in self.coords[ia + 1:ib + 1]:
                _append(out, c)
        else:
            for c in reversed(self.coords[ib + 1:ia + 1]):
                _append(out, c)
        _append(out, pb)
        return out

    def _at(self, off):
        """(point, seg_index) at `off` metres along the edge."""
        cum = self.cum
        if off <= 0:
            return self.coords[0], 0
        if off >= self.length:
            return self.coords[-1], len(self.coords) - 2
        lo, hi = 0, len(cum) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if cum[mid] <= off:
                lo = mid
            else:
                hi = mid
        seg = cum[hi] - cum[lo]
        t = (off - cum[lo]) / seg if seg > 0 else 0.0
        a, b = self.coords[lo], self.coords[lo + 1]
        return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), lo


class RoadGraph:
    """Junction graph over a set of ways, for shortest road paths between fixes.

    `ways` maps way_id -> {'coords': [(lng, lat), ...], 'oneway': bool}. A
    coordinate shared by two ways (or met twice by one) is a junction, and
    every way is cut into edges at its junctions and ends, the same rule
    roads._load_graph uses for A* routing.

    `honour_oneway=False` for a walk or a ride, where one-way rules don't apply.
    """

    def __init__(self, ways, honour_oneway=True):
        self.honour_oneway = honour_oneway
        self.edges = []
        self.adj = {}              # vkey -> [(edge_index, forward)]
        self._way_edges = {}       # way_id -> [(first_coord_index, edge_index)]
        self._ways = ways

        seen, junctions = set(), set()
        for w in ways.values():
            coords = w['coords']
            if len(coords) < 2:
                continue
            junctions.add(vkey(coords[0]))
            junctions.add(vkey(coords[-1]))
            for c in coords:
                k = vkey(c)
                if k in seen:
                    junctions.add(k)
                else:
                    seen.add(k)
        del seen

        for wid, w in ways.items():
            coords = w['coords']
            if len(coords) < 2:
                continue
            oneway = bool(w.get('oneway')) and honour_oneway
            cuts = [i for i, c in enumerate(coords) if i == 0 or i == len(coords) - 1 or vkey(c) in junctions]
            parts = []
            for a, b in zip(cuts, cuts[1:]):
                edge = _Edge(list(coords[a:b + 1]), oneway)
                idx = len(self.edges)
                self.edges.append(edge)
                parts.append((a, idx))
                self.adj.setdefault(edge.u, []).append((idx, True))
                if not oneway:
                    self.adj.setdefault(edge.v, []).append((idx, False))
            self._way_edges[wid] = parts

    def __contains__(self, way_id):
        return way_id in self._way_edges

    def place(self, way_id, pt):
        """Where `pt` (already on or beside `way_id`) sits in the graph.

        Returns (edge_index, offset_m) or None when the way isn't loaded.
        """
        parts = self._way_edges.get(way_id)
        if not parts:
            return None
        loc = locate(self._ways[way_id]['coords'], pt)
        if loc is None:
            return None
        seg, _t, q = loc
        first, idx = parts[0]
        for start, e in parts:
            if start <= seg:
                first, idx = start, e
            else:
                break
        edge = self.edges[idx]
        local = seg - first
        a = edge.coords[local]
        return idx, edge.cum[local] + haversine_m(a[0], a[1], q[0], q[1])

    def path(self, pa, pb, limit_m):
        """Shortest road path between two placed positions, or None.

        Dijkstra over the junction graph, bounded by `limit_m` so a hopeless
        leg costs a few node pops, not a search of the whole corridor. The
        result starts at pa's point and ends at pb's.
        """
        ea, oa = pa
        eb, ob = pb
        A, B = self.edges[ea], self.edges[eb]

        best = None                      # (length, coords or None for the searched path)
        if ea == eb:
            back = oa - ob
            if back <= 0 or not A.oneway or back <= ONEWAY_WOBBLE_M:
                direct = A.slice(oa, ob)
                if A.u != A.v:
                    # Along an open edge: nothing through the network can beat it.
                    return direct
                # A closed loop (a two-way ring) may be shorter the other way round.
                best = (abs(back), direct)

        # Leaving pa: forward to A.v, or backward to A.u where allowed.
        # Arriving at pb: from B.u going forward, or from B.v backwards where allowed.
        starts = [(A.length - oa, A.v, ('a', True))]
        if not A.oneway:
            starts.append((oa, A.u, ('a', False)))
        ends = {B.u: [(ob, True)]}
        if not B.oneway:
            ends.setdefault(B.v, []).append((B.length - ob, False))

        dist, prev, heap = {}, {}, []
        for d, node, how in starts:
            if d <= limit_m and d < dist.get(node, float('inf')):
                dist[node] = d
                prev[node] = (None, how)
                heapq.heappush(heap, (d, node))
        goal = None
        while heap:
            d, node = heapq.heappop(heap)
            if d > dist.get(node, float('inf')):
                continue
            if best is not None and d >= best[0]:
                break
            for tail, forward in ends.get(node, ()):
                total = d + tail
                if total <= limit_m and (best is None or total < best[0]):
                    best = (total, None)
                    goal = (node, forward)
            for idx, forward in self.adj.get(node, ()):
                e = self.edges[idx]
                nd = d + e.length
                if nd > limit_m:
                    continue
                nxt = e.v if forward else e.u
                if nd < dist.get(nxt, float('inf')):
                    dist[nxt] = nd
                    prev[nxt] = (node, (idx, forward))
                    heapq.heappush(heap, (nd, nxt))
        if goal is None:
            return best[1] if best else None

        # Walk back to pa, then lay the geometry out forwards.
        node, forward_b = goal
        legs = []
        while True:
            parent, how = prev[node]
            if parent is None:
                break
            legs.append(how)
            node = parent
        legs.reverse()
        _, first_how = prev[node]
        out = A.slice(oa, A.length) if first_how[1] else A.slice(oa, 0.0)
        for idx, forward in legs:
            e = self.edges[idx]
            for c in (e.coords if forward else reversed(e.coords)):
                _append(out, c)
        for c in (B.slice(0.0, ob) if forward_b else B.slice(B.length, ob)):
            _append(out, c)
        return out

    # -- Map matching ------------------------------------------------------

    _CELL_DEG = 0.002              # ~200m spatial buckets for candidate search

    def _ensure_index(self):
        if getattr(self, '_index', None) is not None:
            return
        idx = {}
        c = self._CELL_DEG
        for e_i, e in enumerate(self.edges):
            pts = e.coords
            for s in range(len(pts) - 1):
                a, b = pts[s], pts[s + 1]
                x0, x1 = int(min(a[0], b[0]) // c), int(max(a[0], b[0]) // c)
                y0, y1 = int(min(a[1], b[1]) // c), int(max(a[1], b[1]) // c)
                for x in range(x0, x1 + 1):
                    for y in range(y0, y1 + 1):
                        idx.setdefault((x, y), []).append((e_i, s))
        self._index = idx

    def candidates(self, pt, radius_m, k=6):
        """Nearest point of each edge within `radius_m` of `pt`, closest first.

        Returns up to `k` of (distance_m, (edge_index, offset_m), (lng, lat)).
        """
        self._ensure_index()
        c = self._CELL_DEG
        reach_y = int(radius_m / 111320.0 // c) + 1
        reach_x = int(radius_m / (111320.0 * max(0.2, math.cos(math.radians(pt[1])))) // c) + 1
        cx, cy = int(pt[0] // c), int(pt[1] // c)
        best = {}
        for x in range(cx - reach_x, cx + reach_x + 1):
            for y in range(cy - reach_y, cy + reach_y + 1):
                for e_i, s in self._index.get((x, y), ()):
                    e = self.edges[e_i]
                    t, q, d = _project(pt, e.coords[s], e.coords[s + 1])
                    if d <= radius_m and (e_i not in best or d < best[e_i][0]):
                        a = e.coords[s]
                        best[e_i] = (d, (e_i, e.cum[s] + haversine_m(a[0], a[1], q[0], q[1])), q)
        return sorted(best.values(), key=lambda r: r[0])[:k]

    def routes_from(self, pa, targets, limit_m):
        """Shortest road path from `pa` to each of `targets` (positions), within `limit_m`.

        One bounded Dijkstra for all targets. Returns {target_index: (length_m, coords)}.
        """
        ea, oa = pa
        A = self.edges[ea]
        out = {}
        ends = {}
        for ti, (eb, ob) in enumerate(targets):
            B = self.edges[eb]
            if eb == ea:
                back = oa - ob
                if back <= 0 or not A.oneway or back <= ONEWAY_WOBBLE_M:
                    out[ti] = (abs(back), A.slice(oa, ob))
                    if A.u != A.v:
                        continue          # nothing through the network beats an open edge
            ends.setdefault(B.u, []).append((ti, ob, True))
            if not B.oneway:
                ends.setdefault(B.v, []).append((ti, B.length - ob, False))
        if not ends:
            return out

        dist, prev, heap = {}, {}, []
        for d, node, fwd in ((A.length - oa, A.v, True), (oa, A.u, False)):
            if not fwd and A.oneway:
                continue
            if d <= limit_m and d < dist.get(node, float('inf')):
                dist[node] = d
                prev[node] = (None, fwd)
                heapq.heappush(heap, (d, node))
        found = {}                         # ti -> (total, node, forward_into_target)
        pending = {ti for lst in ends.values() for ti, _o, _f in lst}
        while heap:
            d, node = heapq.heappop(heap)
            if d > dist.get(node, float('inf')):
                continue
            # Every target whose best is already no worse than this frontier is final.
            if pending and all(ti in found and found[ti][0] <= d for ti in pending):
                break
            for ti, tail, fwd in ends.get(node, ()):
                tot = d + tail
                if tot <= limit_m and (ti not in found or tot < found[ti][0]):
                    found[ti] = (tot, node, fwd)
            for e_i, fwd in self.adj.get(node, ()):
                e = self.edges[e_i]
                nd = d + e.length
                if nd > limit_m:
                    continue
                nxt = e.v if fwd else e.u
                if nd < dist.get(nxt, float('inf')):
                    dist[nxt] = nd
                    prev[nxt] = (node, (e_i, fwd))
                    heapq.heappush(heap, (nd, nxt))

        for ti, (tot, node, fwd_b) in found.items():
            if ti in out and out[ti][0] <= tot:
                continue
            legs = []
            n = node
            while prev[n][0] is not None:
                legs.append(prev[n][1])
                n = prev[n][0]
            legs.reverse()
            first_fwd = prev[n][1]
            coords = A.slice(oa, A.length) if first_fwd else A.slice(oa, 0.0)
            for e_i, f in legs:
                e = self.edges[e_i]
                for c in (e.coords if f else reversed(e.coords)):
                    _append(coords, c)
            eb, ob = targets[ti]
            B = self.edges[eb]
            for c in (B.slice(0.0, ob) if fwd_b else B.slice(B.length, ob)):
                _append(coords, c)
            out[ti] = (tot, coords)
        return out


# Bump when the matcher's output changes (constants included): it is part of
# the Trip Lines run-cache key, so cached lines from the old matcher expire.
MATCHER_VERSION = '2'

# Map matching (hidden Markov model, after Newson & Krumm 2009). Each fix has
# a few candidate positions on nearby roads; the chosen sequence is the one
# that best balances "the candidate is close to the fix" against "the road
# distance between consecutive candidates is close to the straight distance
# between the fixes". The second term is what picks the right road at an
# intersection: the road you actually turned onto is the one that gets you to
# the next fix without a detour.
SIGMA_MIN_M = 8.0          # GPS noise floor, even for a fix reporting 2m accuracy (tuned on simulated drives)
SIGMA_MAX_M = 20.0
RADIUS_MIN_M = 30.0        # candidate search radius floor
RADIUS_MAX_M = 60.0
BETA_M = 8.0               # transition scale: how hard a road-vs-straight mismatch is punished
MAX_CANDIDATES = 6


def _sigma(acc):
    return min(SIGMA_MAX_M, max(SIGMA_MIN_M, float(acc) if acc else 10.0))


def match(graph, pts, eligible=None, free_graph=None):
    """Match a time-ordered track onto `graph`.

    `pts` are (lng, lat, accuracy_m). `eligible[i]` False keeps fix i off the
    roads (a walk inside a building, a ferry). `free_graph` is the same graph
    without one-way rules, used for a step the one-way graph can't explain
    (the snapper picking the opposite carriageway of a dual carriageway).

    Returns (positions, legs): positions[i] is (lng, lat) on the road for a
    matched fix or None; legs is a list of (i, j, coords) where coords is the
    road path from fix i to fix j, consecutive matched fixes of one chain.
    Unmatched fixes between i and j are stepped over.
    """
    n = len(pts)
    positions = [None] * n
    legs = []
    chain = []           # [(i, cands, scores, back)] ; back[c] = (prev_c, coords) or None

    def close_chain():
        if not chain:
            return
        last_i, cands, scores, _b = chain[-1]
        c = max(range(len(cands)), key=lambda x: scores[x])
        for step in range(len(chain) - 1, -1, -1):
            i, cands, _s, back = chain[step]
            positions[i] = cands[c][2]
            link = back[c]
            if link is None:
                break
            pc, coords = link
            legs.append((chain[step - 1][0], i, coords))
            c = pc
        chain.clear()

    for i, (lng, lat, acc) in enumerate(pts):
        if eligible is not None and not eligible[i]:
            close_chain()
            continue
        sigma = _sigma(acc)
        radius = min(RADIUS_MAX_M, max(RADIUS_MIN_M, 3 * sigma))
        cands = graph.candidates((lng, lat), radius, MAX_CANDIDATES)
        if not cands:
            continue     # no road here: step over it, the chain carries on
        emis = [-0.5 * (d / sigma) ** 2 for d, _p, _q in cands]
        if not chain:
            chain.append((i, cands, emis, [None] * len(cands)))
            continue

        pi, pcands, pscores, _pb = chain[-1]
        p_lng, p_lat, _pa = pts[pi]
        gc = haversine_m(p_lng, p_lat, lng, lat)
        limit = gc * MAX_DETOUR + DETOUR_SLACK_M + 2 * radius
        targets = [p for _d, p, _q in cands]
        best = [None] * len(cands)
        for g in (graph, free_graph):
            if g is None:
                continue
            for pc, (_d, ppos, _q) in enumerate(pcands):
                if pscores[pc] is None:
                    continue
                for ti, (length, coords) in g.routes_from(ppos, targets, limit).items():
                    s = pscores[pc] + emis[ti] - abs(length - gc) / BETA_M
                    if best[ti] is None or s > best[ti][0]:
                        best[ti] = (s, pc, coords)
            if any(b is not None for b in best):
                break
        if all(b is None for b in best):
            # No road path from the last fix: a recording hole or a bad match.
            close_chain()
            chain.append((i, cands, emis, [None] * len(cands)))
            continue
        # Drop candidates nothing reaches, rather than keep them with no history.
        keep = [ti for ti in range(len(cands)) if best[ti] is not None]
        chain.append((i, [cands[t] for t in keep], [best[t][0] for t in keep],
                      [(best[t][1], best[t][2]) for t in keep]))
    close_chain()
    legs.sort(key=lambda x: x[0])
    return positions, legs


# -- Input guards ------------------------------------------------------------
#
# match_track sanitises its input before either matcher sees it, so both get
# the same thing (parity) and neither can be taken down by it. The index
# buckets every segment's bounding box into _CELL_DEG cells, so one bogus
# segment -- a way from (0, 0) to a real road, or one jumping the
# antimeridian -- asked for ~170 million cells: gigabytes in Python, and an
# allocation abort in the native matcher that killed the whole gunicorn worker.

# Cells one segment may cover: a ~70 km diagonal hop between two nodes, far
# beyond any real road segment, while 1/2500th of the case above.
MAX_SEGMENT_CELLS = 65536
# Cells the whole corridor may cover, counting every short segment (inside one
# cell in both axes) as 4. A 40,000-way corridor (roads._CORRIDOR_MAX_WAYS) of
# 20-node ways counts ~3 million.
MAX_INDEX_CELLS = 6_000_000


def _valid_lnglat(x, y):
    # NaN fails every comparison; inf and 1e300 fail the range.
    return -180.0 <= x <= 180.0 and -90.0 <= y <= 90.0


def _segment_cells(a, b, c=None):
    """Index cells the segment a->b covers (RoadGraph._ensure_index's box)."""
    c = c or RoadGraph._CELL_DEG
    return ((int(max(a[0], b[0]) // c) - int(min(a[0], b[0]) // c) + 1)
            * (int(max(a[1], b[1]) // c) - int(min(a[1], b[1]) // c) + 1))


def _sanitise_ways(ways):
    """`ways` as [(key, coords, oneway)], safe to index.

    A way with a coordinate that isn't a real longitude/latitude is dropped
    whole. A segment covering more than MAX_SEGMENT_CELLS is cut out and the
    way split around it (the pieces keep their own keys). Raises ValueError if
    the whole corridor would still cover more than MAX_INDEX_CELLS.
    """
    c = RoadGraph._CELL_DEG
    out, total, dropped, cut = [], 0, 0, 0
    for wid, w in ways.items():
        oneway = bool(w.get('oneway'))
        coords = []
        for p in w['coords']:
            x, y = float(p[0]), float(p[1])
            if not _valid_lnglat(x, y):
                coords = None
                break
            coords.append((x, y))
        if coords is None:
            dropped += 1
            continue
        pieces, piece = [], coords[:1]
        for i in range(1, len(coords)):
            a, b = coords[i - 1], coords[i]
            if -c < b[0] - a[0] < c and -c < b[1] - a[1] < c:
                total += 4             # fast path: inside one cell in both axes, so at most 2 x 2
            else:
                n = _segment_cells(a, b, c)
                if n > MAX_SEGMENT_CELLS:
                    cut += 1
                    pieces.append(piece)
                    piece = [b]
                    continue
                total += n
            piece.append(b)
        if not pieces:
            out.append((wid, piece, oneway))        # the common case: untouched
            continue
        pieces.append(piece)
        out.extend(((wid, k), p, oneway) for k, p in enumerate(pieces) if len(p) >= 2)
    if dropped or cut:
        logger.warning('road_match: dropped %d way(s) with invalid coordinates, cut %d oversized segment(s)',
                       dropped, cut)
    if total > MAX_INDEX_CELLS:
        raise ValueError(f'road corridor too large to index ({total} cells > {MAX_INDEX_CELLS})')
    return out


def _sanitise_points(pts, eligible):
    """(kept, pts, eligible): fixes without a real position are dropped (the
    chain steps over them, as over a fix with no road near), `kept` maps the
    remaining ones back to their original index. A non-finite accuracy reads
    as unknown."""
    kept, out, el = [], [], []
    for i, p in enumerate(pts):
        x, y = float(p[0]), float(p[1])
        if not _valid_lnglat(x, y):
            continue
        acc = p[2]
        if acc is not None:
            acc = float(acc)
            if not math.isfinite(acc):
                acc = None
        kept.append(i)
        out.append((x, y, acc))
        if eligible is not None:
            el.append(bool(eligible[i]))
    return kept, out, (el if eligible is not None else None)


# -- Native fast path -------------------------------------------------------
#
# roadmatch/ (Rust, built into the Docker image) is a line-for-line port of
# RoadGraph + match above. This module stays the reference and the fallback:
# the CI test container has no Rust toolchain, so the suite runs this Python
# version, the Dockerfile runs road_match_parity against the built extension
# so an image whose native matcher disagrees with it never builds, and a
# native failure at run time (a panic surfaces as RuntimeError) falls back to
# the Python matcher for that call.

try:
    import roamly_roadmatch as _native
except ImportError:          # not built (CI, a bare checkout): pure Python
    _native = None

_native_failure_logged = False


def _native_params():
    return (MAX_DETOUR, DETOUR_SLACK_M, ONEWAY_WOBBLE_M, SIGMA_MIN_M, SIGMA_MAX_M,
            RADIUS_MIN_M, RADIUS_MAX_M, BETA_M, MAX_CANDIDATES, RoadGraph._CELL_DEG,
            MAX_SEGMENT_CELLS, MAX_INDEX_CELLS)


def native_available():
    return _native is not None


def _match_native(way_list, pts, eligible, honour_oneway):
    positions, legs = _native.match_track(
        [(cs, ow) for _k, cs, ow in way_list], pts, eligible, bool(honour_oneway), _native_params())
    return [tuple(p) if p else None for p in positions], [(i, j, [tuple(c) for c in cs]) for i, j, cs in legs]


def _match_python(way_list, pts, eligible, honour_oneway):
    ways = {k: {'coords': cs, 'oneway': ow} for k, cs, ow in way_list}
    graph = RoadGraph(ways, honour_oneway=honour_oneway)
    free = RoadGraph(ways, honour_oneway=False) if honour_oneway else None
    return match(graph, pts, eligible, free_graph=free)


def match_track(ways, pts, eligible=None, honour_oneway=True, native=None):
    """Map-match `pts` over `ways` in one call: [match] on a fresh graph.

    `ways` is way_id -> {'coords', 'oneway'}; `pts` (lng, lat, accuracy).
    Uses the Rust extension when it is installed (`native=None`; any failure
    of it falls back to Python), or forces one side with `native=True/False`
    (the parity check does; a forced native failure is raised). Same result
    either way; see road_match_parity. The input goes through the guards above
    first; the result is indexed like `pts`.
    """
    global _native_failure_logged
    n = len(pts)
    if eligible is not None and len(eligible) != n:
        raise ValueError('eligible must match pts')
    way_list = _sanitise_ways(ways)
    kept, clean, el = _sanitise_points(pts, eligible)

    use_native = _native is not None if native is None else native
    if use_native and _native is None:
        raise RuntimeError('roamly_roadmatch is not installed')
    result = None
    if use_native:
        try:
            result = _match_native(way_list, clean, el, honour_oneway)
        except (KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        except BaseException:        # a Rust panic is a BaseException (pyo3 PanicException)
            if native:
                raise
            if not _native_failure_logged:
                _native_failure_logged = True
                logger.exception('road_match: native matcher failed; using the Python matcher '
                                 '(logged once per process)')
    if result is None:
        result = _match_python(way_list, clean, el, honour_oneway)

    positions, legs = result
    if len(kept) == n:
        return positions, legs
    full = [None] * n
    for k, p in zip(kept, positions, strict=True):
        full[k] = p
    return full, [(kept[i], kept[j], cs) for i, j, cs in legs]
