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
import math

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
