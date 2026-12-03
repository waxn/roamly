//! Native map matcher for Roamly's Trip Lines.
//!
//! A line-for-line port of `tracker/road_match.py` (`RoadGraph`, `candidates`,
//! `routes_from` and `match`). The Python module stays the reference and the
//! fallback: `road_match.match_track` calls this when it is installed, and
//! `tracker/road_match_parity.py` (run by the Dockerfile at build time) checks
//! that both produce the same result on simulated drives. Change one, change
//! the other.
//!
//! Iteration orders deliberately mirror Python's (dict insertion order, the
//! cell scan order, heap tie-breaks on the vertex key, first-max on ties) so
//! that ties resolve the same way and the two implementations agree exactly,
//! not just approximately.

use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap, HashSet};

type Pt = (f64, f64);
/// Vertex identity: the coordinate rounded to 7 decimals (connected OSM ways
/// carry the identical coordinate at a shared node), as integers.
type Key = (i64, i64);

#[derive(Clone, Copy)]
struct Params {
    max_detour: f64,
    detour_slack_m: f64,
    oneway_wobble_m: f64,
    sigma_min_m: f64,
    sigma_max_m: f64,
    radius_min_m: f64,
    radius_max_m: f64,
    beta_m: f64,
    max_candidates: usize,
    cell_deg: f64,
}

fn vkey(c: Pt) -> Key {
    ((c.0 * 1e7).round() as i64, (c.1 * 1e7).round() as i64)
}

fn haversine_m(lng1: f64, lat1: f64, lng2: f64, lat2: f64) -> f64 {
    let r = 6371008.8;
    let p1 = lat1.to_radians();
    let p2 = lat2.to_radians();
    let dp = p2 - p1;
    let dl = (lng2 - lng1).to_radians();
    let s1 = (dp / 2.0).sin();
    let s2 = (dl / 2.0).sin();
    // Same evaluation order as Python's `sin(dp/2)**2 + cos(p1)*cos(p2)*sin(dl/2)**2`.
    let a = s1 * s1 + p1.cos() * p2.cos() * (s2 * s2);
    2.0 * r * a.sqrt().min(1.0).asin()
}

/// (t, point, distance_m) of pt's closest point on s1->s2 (planar, cos-scaled).
fn project(pt: Pt, s1: Pt, s2: Pt) -> (f64, Pt, f64) {
    let mut scale = pt.1.to_radians().cos();
    if scale == 0.0 {
        scale = 1e-9;
    }
    let (ax, ay) = (s1.0 * scale, s1.1);
    let (bx, by) = (s2.0 * scale, s2.1);
    let (px, py) = (pt.0 * scale, pt.1);
    let (dx, dy) = (bx - ax, by - ay);
    let den = dx * dx + dy * dy;
    let t = if den <= 0.0 {
        0.0
    } else {
        (((px - ax) * dx + (py - ay) * dy) / den).clamp(0.0, 1.0)
    };
    let q = ((ax + dx * t) / scale, ay + dy * t);
    (t, q, haversine_m(pt.0, pt.1, q.0, q.1))
}

/// Python's float floor division (CPython float_divmod), so the candidate
/// grid buckets are identical to the Python implementation's.
fn py_floordiv(vx: f64, wx: f64) -> f64 {
    let m = vx % wx;
    let mut div = (vx - m) / wx;
    if m != 0.0 && (wx < 0.0) != (m < 0.0) {
        div -= 1.0;
    }
    if div != 0.0 {
        let mut fd = div.floor();
        if div - fd > 0.5 {
            fd += 1.0;
        }
        fd
    } else {
        (0.0f64).copysign(vx / wx)
    }
}

fn append(out: &mut Vec<Pt>, c: Pt) {
    if out.last().is_none_or(|l| vkey(*l) != vkey(c)) {
        out.push(c);
    }
}

struct Edge {
    coords: Vec<Pt>,
    cum: Vec<f64>,
    length: f64,
    oneway: bool,
    u: Key,
    v: Key,
}

impl Edge {
    fn new(coords: Vec<Pt>, oneway: bool) -> Edge {
        let mut cum = Vec::with_capacity(coords.len());
        cum.push(0.0);
        for i in 0..coords.len() - 1 {
            let last = *cum.last().unwrap();
            cum.push(last + haversine_m(coords[i].0, coords[i].1, coords[i + 1].0, coords[i + 1].1));
        }
        let length = *cum.last().unwrap();
        let u = vkey(coords[0]);
        let v = vkey(*coords.last().unwrap());
        Edge { coords, cum, length, oneway, u, v }
    }

    /// (point, seg_index) at `off` metres along the edge.
    fn at(&self, off: f64) -> (Pt, usize) {
        let n = self.coords.len();
        if off <= 0.0 {
            return (self.coords[0], 0);
        }
        if off >= self.length {
            return (self.coords[n - 1], n - 2);
        }
        let (mut lo, mut hi) = (0usize, self.cum.len() - 1);
        while hi - lo > 1 {
            let mid = (lo + hi) / 2;
            if self.cum[mid] <= off {
                lo = mid;
            } else {
                hi = mid;
            }
        }
        let seg = self.cum[hi] - self.cum[lo];
        let t = if seg > 0.0 { (off - self.cum[lo]) / seg } else { 0.0 };
        let (a, b) = (self.coords[lo], self.coords[lo + 1]);
        ((a.0 + (b.0 - a.0) * t, a.1 + (b.1 - a.1) * t), lo)
    }

    /// Geometry from offset oa to offset ob, either direction.
    fn slice(&self, oa: f64, ob: f64) -> Vec<Pt> {
        let (pa, ia) = self.at(oa);
        let (pb, ib) = self.at(ob);
        let mut out = vec![pa];
        if oa <= ob {
            // coords[ia+1 : ib+1]
            let (s, e) = (ia + 1, (ib + 1).min(self.coords.len()));
            if s < e {
                for c in &self.coords[s..e] {
                    append(&mut out, *c);
                }
            }
        } else {
            // reversed(coords[ib+1 : ia+1])
            let (s, e) = (ib + 1, (ia + 1).min(self.coords.len()));
            if s < e {
                for c in self.coords[s..e].iter().rev() {
                    append(&mut out, *c);
                }
            }
        }
        append(&mut out, pb);
        out
    }
}

struct Graph {
    edges: Vec<Edge>,
    honour: bool,
    adj: HashMap<Key, Vec<(usize, bool)>>,
    adj_free: HashMap<Key, Vec<(usize, bool)>>,
    index: HashMap<(i64, i64), Vec<(usize, usize)>>,
    p: Params,
}

/// Heap entry ordered like Python's `(d, node)` tuples in a min-heap.
#[derive(PartialEq)]
struct HeapItem(f64, Key);

impl Eq for HeapItem {}

impl Ord for HeapItem {
    fn cmp(&self, other: &Self) -> Ordering {
        // Reversed for a min-heap: smaller distance first, then smaller key.
        other.0.total_cmp(&self.0).then_with(|| other.1.cmp(&self.1))
    }
}

impl PartialOrd for HeapItem {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Graph {
    fn new(ways: Vec<(Vec<Pt>, bool)>, honour: bool, p: Params) -> Graph {
        let mut seen: HashSet<Key> = HashSet::new();
        let mut junctions: HashSet<Key> = HashSet::new();
        for (coords, _) in &ways {
            if coords.len() < 2 {
                continue;
            }
            junctions.insert(vkey(coords[0]));
            junctions.insert(vkey(*coords.last().unwrap()));
            for c in coords {
                let k = vkey(*c);
                if !seen.insert(k) {
                    junctions.insert(k);
                }
            }
        }
        let mut edges = Vec::new();
        let mut adj: HashMap<Key, Vec<(usize, bool)>> = HashMap::new();
        let mut adj_free: HashMap<Key, Vec<(usize, bool)>> = HashMap::new();
        for (coords, oneway) in ways {
            let n = coords.len();
            if n < 2 {
                continue;
            }
            let cuts: Vec<usize> = (0..n)
                .filter(|&i| i == 0 || i == n - 1 || junctions.contains(&vkey(coords[i])))
                .collect();
            for w in cuts.windows(2) {
                let edge = Edge::new(coords[w[0]..=w[1]].to_vec(), oneway);
                let idx = edges.len();
                adj.entry(edge.u).or_default().push((idx, true));
                if !(oneway && honour) {
                    adj.entry(edge.v).or_default().push((idx, false));
                }
                adj_free.entry(edge.u).or_default().push((idx, true));
                adj_free.entry(edge.v).or_default().push((idx, false));
                edges.push(edge);
            }
        }
        let mut g = Graph { edges, honour, adj, adj_free, index: HashMap::new(), p };
        g.build_index();
        g
    }

    fn build_index(&mut self) {
        let c = self.p.cell_deg;
        for (e_i, e) in self.edges.iter().enumerate() {
            for s in 0..e.coords.len() - 1 {
                let (a, b) = (e.coords[s], e.coords[s + 1]);
                let x0 = py_floordiv(a.0.min(b.0), c) as i64;
                let x1 = py_floordiv(a.0.max(b.0), c) as i64;
                let y0 = py_floordiv(a.1.min(b.1), c) as i64;
                let y1 = py_floordiv(a.1.max(b.1), c) as i64;
                for x in x0..=x1 {
                    for y in y0..=y1 {
                        self.index.entry((x, y)).or_default().push((e_i, s));
                    }
                }
            }
        }
    }

    fn oneway(&self, e: usize, honour: bool) -> bool {
        honour && self.honour && self.edges[e].oneway
    }

    /// Nearest point of each edge within radius, closest first: (d, (edge, offset), q).
    fn candidates(&self, pt: Pt, radius_m: f64, k: usize) -> Vec<(f64, (usize, f64), Pt)> {
        let c = self.p.cell_deg;
        let reach_y = py_floordiv(radius_m / 111320.0, c) as i64 + 1;
        let lat_scale = pt.1.to_radians().cos().max(0.2);
        let reach_x = py_floordiv(radius_m / (111320.0 * lat_scale), c) as i64 + 1;
        let cx = py_floordiv(pt.0, c) as i64;
        let cy = py_floordiv(pt.1, c) as i64;
        let mut order: Vec<(f64, (usize, f64), Pt)> = Vec::new();
        let mut slot: HashMap<usize, usize> = HashMap::new();
        for x in (cx - reach_x)..=(cx + reach_x) {
            for y in (cy - reach_y)..=(cy + reach_y) {
                if let Some(list) = self.index.get(&(x, y)) {
                    for &(e_i, s) in list {
                        let e = &self.edges[e_i];
                        let (_t, q, d) = project(pt, e.coords[s], e.coords[s + 1]);
                        if d <= radius_m {
                            let better = match slot.get(&e_i) {
                                None => true,
                                Some(&j) => d < order[j].0,
                            };
                            if better {
                                let a = e.coords[s];
                                let off = e.cum[s] + haversine_m(a.0, a.1, q.0, q.1);
                                let item = (d, (e_i, off), q);
                                match slot.get(&e_i) {
                                    None => {
                                        slot.insert(e_i, order.len());
                                        order.push(item);
                                    }
                                    Some(&j) => order[j] = item,
                                }
                            }
                        }
                    }
                }
            }
        }
        // Stable, like Python's sorted(): equal distances keep first-seen order.
        order.sort_by(|a, b| a.0.total_cmp(&b.0));
        order.truncate(k);
        order
    }

    /// Shortest road path from `pa` to each target within `limit_m`: {ti: (len, coords)}.
    fn routes_from(&self, pa: (usize, f64), targets: &[(usize, f64)], limit_m: f64, honour: bool)
        -> HashMap<usize, (f64, Vec<Pt>)> {
        let (ea, oa) = pa;
        let a = &self.edges[ea];
        let a_one = self.oneway(ea, honour);
        let mut out: HashMap<usize, (f64, Vec<Pt>)> = HashMap::new();
        let mut ends: HashMap<Key, Vec<(usize, f64, bool)>> = HashMap::new();
        let mut pending: Vec<usize> = Vec::new();
        for (ti, &(eb, ob)) in targets.iter().enumerate() {
            let b = &self.edges[eb];
            if eb == ea {
                let back = oa - ob;
                if back <= 0.0 || !a_one || back <= self.p.oneway_wobble_m {
                    out.insert(ti, (back.abs(), a.slice(oa, ob)));
                    if a.u != a.v {
                        continue;
                    }
                }
            }
            ends.entry(b.u).or_default().push((ti, ob, true));
            pending.push(ti);
            if !self.oneway(eb, honour) {
                ends.entry(b.v).or_default().push((ti, b.length - ob, false));
            }
        }
        if ends.is_empty() {
            return out;
        }

        let adj = if honour { &self.adj } else { &self.adj_free };
        let mut dist: HashMap<Key, f64> = HashMap::new();
        // node -> (parent, (edge, forward)) ; parent None marks a start node,
        // whose second field is (usize::MAX, first_forward).
        let mut prev: HashMap<Key, (Option<Key>, (usize, bool))> = HashMap::new();
        let mut heap = BinaryHeap::new();
        for &(d, node, fwd) in &[(a.length - oa, a.v, true), (oa, a.u, false)] {
            if !fwd && a_one {
                continue;
            }
            if d <= limit_m && d < *dist.get(&node).unwrap_or(&f64::INFINITY) {
                dist.insert(node, d);
                prev.insert(node, (None, (usize::MAX, fwd)));
                heap.push(HeapItem(d, node));
            }
        }
        let mut found: Vec<(usize, f64, Key, bool)> = Vec::new();   // insertion-ordered
        let mut found_at: HashMap<usize, usize> = HashMap::new();
        while let Some(HeapItem(d, node)) = heap.pop() {
            if d > *dist.get(&node).unwrap_or(&f64::INFINITY) {
                continue;
            }
            if !pending.is_empty()
                && pending.iter().all(|ti| found_at.get(ti).is_some_and(|&j| found[j].1 <= d))
            {
                break;
            }
            if let Some(list) = ends.get(&node) {
                for &(ti, tail, fwd) in list {
                    let tot = d + tail;
                    if tot <= limit_m {
                        match found_at.get(&ti) {
                            None => {
                                found_at.insert(ti, found.len());
                                found.push((ti, tot, node, fwd));
                            }
                            Some(&j) => {
                                if tot < found[j].1 {
                                    found[j] = (ti, tot, node, fwd);
                                }
                            }
                        }
                    }
                }
            }
            if let Some(list) = adj.get(&node) {
                for &(e_i, fwd) in list {
                    let e = &self.edges[e_i];
                    let nd = d + e.length;
                    if nd > limit_m {
                        continue;
                    }
                    let nxt = if fwd { e.v } else { e.u };
                    if nd < *dist.get(&nxt).unwrap_or(&f64::INFINITY) {
                        dist.insert(nxt, nd);
                        prev.insert(nxt, (Some(node), (e_i, fwd)));
                        heap.push(HeapItem(nd, nxt));
                    }
                }
            }
        }

        for &(ti, tot, node, fwd_b) in &found {
            if let Some(existing) = out.get(&ti) {
                if existing.0 <= tot {
                    continue;
                }
            }
            let mut legs: Vec<(usize, bool)> = Vec::new();
            let mut n = node;
            loop {
                let (parent, how) = prev[&n];
                match parent {
                    None => break,
                    Some(p) => {
                        legs.push(how);
                        n = p;
                    }
                }
            }
            legs.reverse();
            let first_fwd = prev[&n].1 .1;
            let mut coords = if first_fwd { a.slice(oa, a.length) } else { a.slice(oa, 0.0) };
            for (e_i, f) in legs {
                let e = &self.edges[e_i];
                if f {
                    for c in &e.coords {
                        append(&mut coords, *c);
                    }
                } else {
                    for c in e.coords.iter().rev() {
                        append(&mut coords, *c);
                    }
                }
            }
            let (eb, ob) = targets[ti];
            let b = &self.edges[eb];
            let tail = if fwd_b { b.slice(0.0, ob) } else { b.slice(b.length, ob) };
            for c in tail {
                append(&mut coords, c);
            }
            out.insert(ti, (tot, coords));
        }
        out
    }
}

type Cand = (f64, (usize, f64), Pt);
type Leg = (usize, usize, Vec<Pt>);
type MatchResult = (Vec<Option<Pt>>, Vec<Leg>);
type Link = Option<(usize, Vec<Pt>)>;

struct Step {
    i: usize,
    cands: Vec<Cand>,
    scores: Vec<f64>,
    back: Vec<Link>,
}

fn sigma_of(p: &Params, acc: Option<f64>) -> f64 {
    let a = match acc {
        Some(v) if v != 0.0 => v,
        _ => 10.0,
    };
    p.sigma_max_m.min(p.sigma_min_m.max(a))
}

fn close_chain(chain: &mut Vec<Step>, positions: &mut [Option<Pt>], legs: &mut Vec<(usize, usize, Vec<Pt>)>) {
    if chain.is_empty() {
        return;
    }
    let last = chain.last().unwrap();
    // First maximum, like Python's max() over range().
    let mut c = 0usize;
    for x in 1..last.scores.len() {
        if last.scores[x] > last.scores[c] {
            c = x;
        }
    }
    let mut step = chain.len();
    while step > 0 {
        step -= 1;
        let s = &chain[step];
        positions[s.i] = Some(s.cands[c].2);
        match &s.back[c] {
            None => break,
            Some((pc, coords)) => {
                legs.push((chain[step - 1].i, s.i, coords.clone()));
                c = *pc;
            }
        }
    }
    chain.clear();
}

fn run_match(g: &Graph, pts: &[(f64, f64, Option<f64>)], eligible: Option<&[bool]>, use_free: bool)
    -> MatchResult {
    let p = g.p;
    let n = pts.len();
    let mut positions: Vec<Option<Pt>> = vec![None; n];
    let mut legs: Vec<(usize, usize, Vec<Pt>)> = Vec::new();
    let mut chain: Vec<Step> = Vec::new();

    for (i, &(lng, lat, acc)) in pts.iter().enumerate() {
        if let Some(el) = eligible {
            if !el[i] {
                close_chain(&mut chain, &mut positions, &mut legs);
                continue;
            }
        }
        let sigma = sigma_of(&p, acc);
        let radius = p.radius_max_m.min(p.radius_min_m.max(3.0 * sigma));
        let cands = g.candidates((lng, lat), radius, p.max_candidates);
        if cands.is_empty() {
            continue;
        }
        let emis: Vec<f64> = cands.iter().map(|c| { let z = c.0 / sigma; -0.5 * (z * z) }).collect();
        if chain.is_empty() {
            let k = cands.len();
            chain.push(Step { i, cands, scores: emis, back: vec![None; k] });
            continue;
        }

        let (pi, pcands, pscores) = {
            let last = chain.last().unwrap();
            (last.i, last.cands.clone(), last.scores.clone())
        };
        let (plng, plat, _) = pts[pi];
        let gc = haversine_m(plng, plat, lng, lat);
        let limit = gc * p.max_detour + p.detour_slack_m + 2.0 * radius;
        let targets: Vec<(usize, f64)> = cands.iter().map(|c| c.1).collect();
        let mut best: Vec<Option<(f64, usize, Vec<Pt>)>> = vec![None; cands.len()];
        let passes: &[bool] = if use_free { &[true, false] } else { &[true] };
        for &honour in passes {
            for (pc, pcand) in pcands.iter().enumerate() {
                let routes = g.routes_from(pcand.1, &targets, limit, honour);
                // Python iterates the routes dict in insertion order; each target
                // appears once per call, so only the per-target comparison matters.
                let mut keys: Vec<&usize> = routes.keys().collect();
                keys.sort();
                for ti in keys {
                    let (length, coords) = &routes[ti];
                    let s = pscores[pc] + emis[*ti] - (length - gc).abs() / p.beta_m;
                    let replace = match &best[*ti] {
                        None => true,
                        Some(b) => s > b.0,
                    };
                    if replace {
                        best[*ti] = Some((s, pc, coords.clone()));
                    }
                }
            }
            if best.iter().any(|b| b.is_some()) {
                break;
            }
        }
        if best.iter().all(|b| b.is_none()) {
            close_chain(&mut chain, &mut positions, &mut legs);
            let k = cands.len();
            chain.push(Step { i, cands, scores: emis, back: vec![None; k] });
            continue;
        }
        let mut kc = Vec::new();
        let mut ks = Vec::new();
        let mut kb = Vec::new();
        for (ti, b) in best.into_iter().enumerate() {
            if let Some((s, pc, coords)) = b {
                kc.push(cands[ti]);
                ks.push(s);
                kb.push(Some((pc, coords)));
            }
        }
        chain.push(Step { i, cands: kc, scores: ks, back: kb });
    }
    close_chain(&mut chain, &mut positions, &mut legs);
    legs.sort_by_key(|l| l.0);
    (positions, legs)
}

/// match_track(ways, pts, eligible, honour_oneway, params) -> (positions, legs)
///
/// `ways`: [(coords, oneway)] in the same order Python would iterate them.
/// `pts`: [(lng, lat, accuracy or None)]. `eligible`: [bool] or None.
/// `params`: (max_detour, detour_slack_m, oneway_wobble_m, sigma_min_m,
/// sigma_max_m, radius_min_m, radius_max_m, beta_m, max_candidates, cell_deg).
#[pyfunction]
#[pyo3(signature = (ways, pts, eligible, honour_oneway, params))]
#[allow(clippy::type_complexity)]
fn match_track(
    py: Python<'_>,
    ways: Vec<(Vec<Pt>, bool)>,
    pts: Vec<(f64, f64, Option<f64>)>,
    eligible: Option<Vec<bool>>,
    honour_oneway: bool,
    params: (f64, f64, f64, f64, f64, f64, f64, f64, usize, f64),
) -> PyResult<(Vec<Option<Pt>>, Vec<(usize, usize, Vec<Pt>)>)> {
    let p = Params {
        max_detour: params.0,
        detour_slack_m: params.1,
        oneway_wobble_m: params.2,
        sigma_min_m: params.3,
        sigma_max_m: params.4,
        radius_min_m: params.5,
        radius_max_m: params.6,
        beta_m: params.7,
        max_candidates: params.8,
        cell_deg: params.9,
    };
    if let Some(el) = &eligible {
        if el.len() != pts.len() {
            return Err(pyo3::exceptions::PyValueError::new_err("eligible must match pts"));
        }
    }
    // The heavy part runs without the GIL, so gunicorn's other threads keep serving.
    Ok(py.detach(move || {
        let g = Graph::new(ways, honour_oneway, p);
        run_match(&g, &pts, eligible.as_deref(), honour_oneway)
    }))
}

#[pymodule]
fn roamly_roadmatch(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(match_track, m)?)?;
    m.add("VERSION", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
