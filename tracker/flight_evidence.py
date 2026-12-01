"""Was this stretch of a track flown? Evidence from a point's neighbours.

A single fix, or a speed alone, cannot say. A small plane cruises at 50-70 m/s,
which is a fast car; a high-speed train runs 80-100 m/s, which is a slow
airliner; a phone in the air logs a fix every few minutes, or none, and
re-logs its last position at speed 0 in between. So this works on runs of
fixes and asks what the whole run says, using roughly ten neighbours either
side of each fix to smooth the speed.

The rule that matters is **what counts as proof**. Speed and being away from
roads are *not* proof — every train is both fast and off the road network — so
a run is called flown only when something a road or a railway cannot produce is
present:

strong (enough alone)
    the track is a Flightradar24 import (decided by the caller), the fixes sit
    inside a logged flight's own times, Doppler and displacement both read
    cruise speed (130 m/s: nothing on the ground gets there), or the fix is
    above 6,000 m and moving.

medium (needs the roads to agree)
    a hump in altitude — up 400 m or more above both ends — together with
    climbing and descending at a rate no road grade makes, or both ends at an
    airport (any size) with at least one of those two. Where road data covers
    the area and most of the run's fixes are on a road it is a car in the
    mountains, not a plane.

Everything here is plain Python over tuples so it can be tested without a
database; the caller supplies the two things that need one (`road_check`,
`airport_check`) and they are only asked about a run that already has medium
evidence.

A fix is ``(epoch_s, lat, lon, altitude_m, accuracy_m, speed_mps)``; any of the
last three may be None.
"""
import math

FAST_MPS = 35.0         # smoothed speed that makes a fix a candidate for flight
RAMP_MPS = 12.0         # takeoff roll / landing rollout: still part of the flight
RAMP_GAP_S = 90.0       # ... as long as the fixes stay this close together
CRUISE_MPS = 130.0      # nothing on the ground sustains this (a maglev peaks near 120)
HIGH_ALT_M = 6000.0     # above any road or railway on Earth
HIGH_ALT_MIN_MPS = 40.0
GAP_S = 900.0           # a hole this long ends a run of fixes
BRIDGE_S = 1800.0       # ... unless the two sides are a flight apart (below)
BRIDGE_MPS = 25.0       # speed the hop across a hole must imply to bridge it
NEIGHBOURS = 5          # fixes either side whose speeds are medianed
NEIGHBOUR_SPAN_S = 600.0
MAX_HOP_MPS = 340.0     # faster than this between two fixes is a glitch
MAX_ACC_M = 100.0

HUMP_M = 400.0          # altitude above both ends
VERT_MPS = 2.0          # sustained climb or descent no road grade makes at speed
VERT_MIN_S = 45.0
VERT_MAX_S = 240.0
VERT_MIN_GROUND_MPS = 35.0
PROFILE_MIN_MPS = 40.0  # an altitude profile alone needs a speed no road sustains
ROAD_VETO = 0.6         # share of fixes on a road that says "car"
AIRPORT_KM = 5.0


def _hav_m(lat1, lon1, lat2, lon2):
    r = math.radians
    a = (math.sin(r(lat2 - lat1) / 2) ** 2
         + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lon2 - lon1) / 2) ** 2)
    return 12742000.0 * math.asin(min(1.0, math.sqrt(a)))


def _median(vals):
    s = sorted(vals)
    n = len(s)
    if not n:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _pct(vals, q):
    s = sorted(vals)
    return s[min(len(s) - 1, int(len(s) * q))] if s else 0.0


class _Track:
    """Per-fix speeds for one device's time-ordered fixes."""

    def __init__(self, fixes):
        n = len(fixes)
        self.fixes = fixes
        self.ep = [f[0] for f in fixes]
        self.alt = [f[3] for f in fixes]
        self.acc = [f[4] for f in fixes]
        # A phone with no fix re-logs its last position, at speed 0. In the air
        # that says nothing about having landed, so such a repeat is not "live":
        # it is neither a stop nor a speed.
        self.live = [True] * n
        self.dop = [None] * n        # Doppler, when sane
        self.hop = [None] * n        # displacement speed from the previous live fix
        self.v = [None] * n          # Doppler, else the hop
        prev = None
        for i, (ep, lat, lon, _alt, acc, spd) in enumerate(fixes):
            if prev is not None and (lat, lon) == (fixes[prev][1], fixes[prev][2]):
                self.live[i] = False
                continue
            if spd is not None and 0 <= spd < MAX_HOP_MPS and (acc is None or acc <= MAX_ACC_M):
                self.dop[i] = spd
            if prev is not None and ep > self.ep[prev]:
                dt = ep - self.ep[prev]
                h = _hav_m(fixes[prev][1], fixes[prev][2], lat, lon) / dt
                if h < MAX_HOP_MPS:
                    self.hop[i] = h
                    if self.dop[i] is None and dt <= GAP_S:
                        self.v[i] = h
            if self.dop[i] is not None:
                self.v[i] = self.dop[i]
            prev = i
        self.idx = [i for i in range(n) if self.live[i]]
        # Smoothed speed per live fix: the median over ~10 neighbours.
        self.s = {}
        for k, i in enumerate(self.idx):
            vals = []
            for j in self.idx[max(0, k - NEIGHBOURS):k + NEIGHBOURS + 1]:
                if self.v[j] is not None and abs(self.ep[j] - self.ep[i]) <= NEIGHBOUR_SPAN_S:
                    vals.append(self.v[j])
            self.s[i] = _median(vals)

    def _runs(self):
        """Candidate runs as lists of live indices, holes bridged only when the
        two sides are a flight apart."""
        runs, cur = [], []
        for i in self.idx:
            if self.s[i] is None or self.s[i] < FAST_MPS:
                continue
            if cur and self.ep[i] - self.ep[cur[-1]] > GAP_S:
                runs.append(cur)
                cur = []
            cur.append(i)
        if cur:
            runs.append(cur)
        merged = [runs[0]] if runs else []
        for r in runs[1:]:
            a, b = merged[-1][-1], r[0]
            dt = self.ep[b] - self.ep[a]
            far = _hav_m(self.fixes[a][1], self.fixes[a][2], self.fixes[b][1], self.fixes[b][2])
            if 0 < dt <= BRIDGE_S and far / dt >= BRIDGE_MPS:
                merged[-1] = merged[-1] + [i for i in self.idx if a < i < b] + r
            else:
                merged.append(r)
        return merged

    def _ramp(self, run):
        """Takeoff roll and landing rollout either side of a flown run."""
        lo, hi = run[0], run[-1]
        pos = {i: k for k, i in enumerate(self.idx)}
        k = pos[lo]
        while k > 0:
            j = self.idx[k - 1]
            if self.ep[self.idx[k]] - self.ep[j] <= RAMP_GAP_S and (self.v[j] or 0) >= RAMP_MPS:
                lo, k = j, k - 1
            else:
                break
        k = pos[hi]
        while k < len(self.idx) - 1:
            j = self.idx[k + 1]
            if self.ep[j] - self.ep[self.idx[k]] <= RAMP_GAP_S and (self.v[j] or 0) >= RAMP_MPS:
                hi, k = j, k + 1
            else:
                break
        return lo, hi


def _vertical_windows(t, live):
    """How many separate stretches climb or descend faster than a road can at
    that ground speed (altitude medianed over three fixes, as GPS altitude is
    noisy; each window spans 45-240 s)."""
    pts = [i for i in live if t.alt[i] is not None and (t.acc[i] is None or t.acc[i] <= MAX_ACC_M)]
    sm = {}
    for k, i in enumerate(pts):
        sm[i] = _median([t.alt[j] for j in pts[max(0, k - 1):k + 2]])
    count, k = 0, 0
    while k < len(pts):
        a = pts[k]
        m = k + 1
        while m < len(pts) and t.ep[pts[m]] - t.ep[a] < VERT_MIN_S:
            m += 1
        if m >= len(pts):
            break
        b = pts[m]
        dt = t.ep[b] - t.ep[a]
        va, vb = t.s.get(a), t.s.get(b)
        if (dt <= VERT_MAX_S and va is not None and vb is not None
                and min(va, vb) >= VERT_MIN_GROUND_MPS
                and abs(sm[b] - sm[a]) / dt >= VERT_MPS):
            count += 1
            k = m
        else:
            k += 1
    return count, sm, pts


def _hump(sm, pts):
    if len(pts) < 6:
        return False
    start = _median([sm[i] for i in pts[:3]])
    end = _median([sm[i] for i in pts[-3:]])
    top = max(sm[i] for i in pts)
    return top - start >= HUMP_M and top - end >= HUMP_M


def _evaluate(t, run, logged_at, road_check, airport_check):
    """Reasons this run was flown, empty when it was not."""
    live = [i for i in t.idx if run[0] <= i <= run[-1]]
    reasons = []

    if logged_at is not None:
        inside = sum(1 for i in live if logged_at(t.ep[i]))
        if inside * 2 >= len(live):
            reasons.append('logged')

    for i in live:
        d, h = t.dop[i], t.hop[i]
        if d is not None and d >= CRUISE_MPS and (h is None or h >= CRUISE_MPS):
            # Doppler and displacement must agree (or there is no displacement
            # to disagree, which is a lone fix: nothing on the ground reads this).
            reasons.append('cruise')
            break
    if 'cruise' not in reasons and len(live) == 1 and (t.dop[live[0]] or 0) >= CRUISE_MPS:
        reasons.append('cruise')
    if 'cruise' not in reasons:
        # Imported history has no Doppler: two fast hops in a row whose straight
        # line across both is also fast. A teleport out and back fails the second.
        for a, b, c in zip(live, live[1:], live[2:]):
            if (t.dop[b] is None and t.dop[c] is None and t.hop[b] and t.hop[c]
                    and t.hop[b] >= CRUISE_MPS and t.hop[c] >= CRUISE_MPS
                    and t.ep[c] > t.ep[a]
                    and _hav_m(t.fixes[a][1], t.fixes[a][2], t.fixes[c][1], t.fixes[c][2])
                    / (t.ep[c] - t.ep[a]) >= 0.8 * CRUISE_MPS):
                reasons.append('cruise')
                break
    if any(t.alt[i] is not None and t.alt[i] >= HIGH_ALT_M and (t.v[i] or 0) >= HIGH_ALT_MIN_MPS
           for i in live):
        reasons.append('high')
    if reasons:
        return reasons

    # Medium evidence: needs the roads to agree.
    windows, sm, pts = _vertical_windows(t, live)
    hump = _hump(sm, pts)
    p85 = _pct([t.s[i] for i in live if t.s[i] is not None], 0.85)
    medium = []
    if hump and windows >= 2 and p85 >= PROFILE_MIN_MPS:
        medium.append('profile')
    if airport_check is not None and p85 >= FAST_MPS and (hump or windows >= 1):
        a, b = run[0], run[-1]
        if (airport_check(t.fixes[a][1], t.fixes[a][2])
                and airport_check(t.fixes[b][1], t.fixes[b][2])):
            medium.append('airports')
    if not medium:
        return []
    if road_check is not None:
        inner = live[len(live) // 10: len(live) - len(live) // 10] or live
        step = max(1, len(inner) // 16)
        sample = [(t.fixes[i][1], t.fixes[i][2], t.acc[i]) for i in inner[::step]]
        frac = road_check(sample)
        if frac is not None and frac >= ROAD_VETO:
            return []
    return medium


def flown_mask(fixes, logged_at=None, road_check=None, airport_check=None):
    """Which of a device's time-ordered fixes were flown: ``(mask, reasons)``.

    ``logged_at(epoch)`` says whether a logged flight puts the user in the air at
    that time. ``road_check([(lat, lon, acc), ...])`` returns the share of those
    points on a road, or None where road data does not cover them.
    ``airport_check(lat, lon)`` says whether an airport is within a few km.
    Both are optional, and only consulted for a run with medium evidence.

    Repeated fixes (same coordinates) inside a flown span are flown too.
    """
    mask = [False] * len(fixes)
    reasons = {}
    if len(fixes) < 1:
        return mask, reasons
    t = _Track(fixes)
    for run in t._runs():
        why = _evaluate(t, run, logged_at, road_check, airport_check)
        if not why:
            continue
        lo, hi = t._ramp(run)
        for i in range(lo, hi + 1):
            mask[i] = True
        reasons[lo] = why
    return mask, reasons
