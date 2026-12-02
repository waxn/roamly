"""Road-following path reconstruction between consecutive snapped fixes.

Django-free on purpose (like flight_evidence.py): everything here is pure
geometry over plain lists, so it is unit-tested without PostGIS.

Snapping puts each fix *on* a road; this is what makes the line *follow* it
between fixes. The snapper (roads._local_snap) already knows which way each fix
landed on, so for consecutive fixes the road between them is almost always
answerable from those one or two ways alone, with no routing search:

  * both fixes on the same way      -> the stretch of that way between them;
  * on two ways that share a vertex -> fix a -> the shared vertex (a junction,
    since OSM ways connect by sharing a node) -> fix b;
  * one short way between them      -> a -> junction -> across it -> junction -> b,
    for the slip road or junction link a 10-second fix sequence jumps over.

That covers corners, turns onto another road and curves, which are exactly the
cases a straight chord between fixes draws wrong. Anything else returns None
and the caller decides (a budgeted A* route, or the chord).

A "position" on a way is (seg_index, (lng, lat)): the snapped point lies on the
segment coords[seg_index] -> coords[seg_index + 1].
"""

import math

# A path this much longer than the straight line between its ends is a bad
# match (the wrong carriageway, round the block) and loses to the chord. Plus
# a little absolute slack, so a short hop round a tight corner (where the ratio
# alone is jumpy) still follows the kerb.
MAX_DETOUR = 2.5
DETOUR_SLACK_M = 40.0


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


def _before(pa, pb):
    """Does position pa come before pb along the way's drawing direction?"""
    return (pa[0], pa[1]) <= (pb[0], pb[1])


def _slice(coords, pa, pb):
    """The way's own geometry from position pa to position pb (either direction).

    Positions are (seg_index, t, point). Forward: pa.point, the vertices after
    pa's segment start up to pb's segment start, pb.point. Backward is the
    mirror image.
    """
    ia, ta, qa = pa
    ib, tb, qb = pb
    if (ia, ta) <= (ib, tb):
        mid = coords[ia + 1:ib + 1]
    else:
        mid = list(reversed(coords[ib + 1:ia + 1]))
    out = [qa]
    for c in mid:
        if vkey(c) != vkey(out[-1]):
            out.append(c)
    if vkey(qb) != vkey(out[-1]):
        out.append(qb)
    return out


def _closed(coords):
    return len(coords) > 3 and vkey(coords[0]) == vkey(coords[-1])


def way_path(coords, oneway, pa, pb):
    """Path along one way from pa to pb, honouring oneway, wrapping a closed way.

    A roundabout is a closed oneway way: going "backwards" along it is wrong, so
    the path goes forward round the loop through its closing vertex instead. An
    open oneway traversed backwards is a GPS wobble while stopped (or a wrong
    match); it returns the short backward stretch for an open way, since that is
    a few metres at most, and the detour guard handles anything worse.
    """
    direct = _slice(coords, pa, pb)
    if not _closed(coords):
        return direct
    n = len(coords) - 1                       # coords[n] is coords[0] again
    end_pos = (n - 1, 1.0, coords[n])
    start_pos = (0, 0.0, coords[0])
    if _before(pa, pb):
        # Forward along the drawing direction. The other way round the loop
        # (backwards through the closing vertex) is only allowed on a two-way loop.
        if oneway:
            return direct
        wrap = _slice(coords, pa, start_pos) + _slice(coords, end_pos, pb)[1:]
    else:
        # Backward: the forward way round passes the closing vertex.
        wrap = _slice(coords, pa, end_pos) + _slice(coords, start_pos, pb)[1:]
        if oneway:
            return wrap
    return direct if path_length_m(direct) <= path_length_m(wrap) else wrap


def _vertex_positions(coords):
    """vkey -> [position] for every vertex, as a position at the vertex itself."""
    out = {}
    last = len(coords) - 1
    for i, c in enumerate(coords):
        pos = (i, 0.0, c) if i < last else (i - 1, 1.0, c)
        out.setdefault(vkey(c), []).append(pos)
    return out


def _join(paths):
    out = []
    for p in paths:
        for c in p:
            if not out or vkey(c) != vkey(out[-1]):
                out.append(c)
    return out


def _via_shared(way_a, pa, way_b, pb, pos_a=None, pos_b=None):
    """Best path a -> shared vertex -> b over two ways, or None if they don't touch."""
    va = pos_a if pos_a is not None else _vertex_positions(way_a['coords'])
    vb = pos_b if pos_b is not None else _vertex_positions(way_b['coords'])
    best = None
    for k, a_list in va.items():
        b_list = vb.get(k)
        if not b_list:
            continue
        for xa in a_list:
            for xb in b_list:
                p = _join([way_path(way_a['coords'], way_a['oneway'], pa, xa),
                           way_path(way_b['coords'], way_b['oneway'], xb, pb)])
                ln = path_length_m(p)
                if best is None or ln < best[0]:
                    best = (ln, p)
    return best[1] if best else None


class WayIndex:
    """Per-run lookups for leg_path, built once rather than once per leg.

    Without it the connector search rebuilt every matched way's vertex table
    for every leg it tried, which on a day of 10-second fixes was seconds.
    """

    def __init__(self, ways):
        self.ways = ways
        self._pos = {}
        self.touching = {}                     # vkey -> {way_id}
        for wid, w in ways.items():
            for c in w['coords']:
                self.touching.setdefault(vkey(c), set()).add(wid)

    def positions(self, wid):
        p = self._pos.get(wid)
        if p is None:
            p = self._pos[wid] = _vertex_positions(self.ways[wid]['coords'])
        return p

    def neighbours(self, wid):
        out = set()
        for k in self.positions(wid):
            out |= self.touching.get(k, set())
        out.discard(wid)
        return out


def leg_path(ways, a, b, index=None):
    """Road path between two snapped fixes, or None when the ways alone can't say.

    `ways` maps way_id -> {'coords': [(lng, lat), ...], 'oneway': bool}.
    `a`/`b` are {'way': way_id, 'pos': (seg_index, t, (lng, lat))}.
    Tries the same way, then two ways meeting at a vertex, then one intermediate
    way from `ways` (the other ways this run matched) joining both. The result
    starts at a's snapped point and ends at b's. Pass a WayIndex over the same
    `ways` when calling this for many legs.
    """
    wa, wb = ways.get(a['way']), ways.get(b['way'])
    if not wa or not wb:
        return None
    if a['way'] == b['way']:
        return way_path(wa['coords'], wa['oneway'], a['pos'], b['pos'])

    idx = index or WayIndex(ways)
    va, vb = idx.positions(a['way']), idx.positions(b['way'])
    near_a = idx.neighbours(a['way'])
    if b['way'] in near_a:
        direct = _via_shared(wa, a['pos'], wb, b['pos'], va, vb)
        if direct:
            return direct

    # One way in between: a junction link or a short connector the fixes skipped.
    best = None
    for wid in near_a & idx.neighbours(b['way']):
        wc = ways[wid]
        vc = idx.positions(wid)
        touch_a = [k for k in vc if k in va]
        touch_b = [k for k in vc if k in vb]
        for ka in touch_a:
            for kb in touch_b:
                if ka == kb:
                    continue
                xa, ca1 = va[ka][0], vc[ka][0]
                cb1, xb = vc[kb][0], vb[kb][0]
                p = _join([way_path(wa['coords'], wa['oneway'], a['pos'], xa),
                           way_path(wc['coords'], wc['oneway'], ca1, cb1),
                           way_path(wb['coords'], wb['oneway'], xb, b['pos'])])
                ln = path_length_m(p)
                if best is None or ln < best[0]:
                    best = (ln, p)
    return best[1] if best else None


def acceptable(path, a_pt, b_pt):
    """Is this path a believable road between the two points, versus the chord?"""
    if not path or len(path) < 2:
        return False
    chord = haversine_m(a_pt[0], a_pt[1], b_pt[0], b_pt[1])
    return path_length_m(path) <= chord * MAX_DETOUR + DETOUR_SLACK_M
