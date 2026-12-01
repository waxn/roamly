"""Provenance of points that came from a flight, not from the user's own movement.

A Flightradar24 KML/CSV that is attached to a logged flight is stored as ordinary
`Location` rows under one device (`FLIGHT_KML_DEVICE`, "Imported flight tracks").
Those rows are somebody's flight path, not the user being on the ground at each
of them, so ground-visit aggregates (Visits, overview counts, the visited-cell
fog, the Achievements town/county credit) must never read them: a single imported
fix mid-route used to register its county as a visit.

Kept in its own tiny module so `views`, `stats_*` and `achievement_tasks` can
share one definition without importing each other.
"""

FLIGHT_KML_DEVICE = 'flight-kml'


def exclude_flight_import(qs, device_path='device'):
    """`qs` without points stored under the imported-flight-tracks device.

    `device_path` is the lookup from the queryset's model to its Device
    (`'device'` for Location, `'location__device'` etc. for related rows)."""
    return qs.exclude(**{f'{device_path}__device_id': FLIGHT_KML_DEVICE})


def logged_flight_windows(user):
    """Times a logged flight says the user was aloft, merged: ``(starts, ends)``
    as epoch seconds, or None. Unpadded (the takeoff and the landing are the
    flight's own times), unlike `_flight_windows`, which suits a speed record.
    A recorded track's own span counts too. Date-only flights have no times and
    add nothing here."""
    from .models import Flight
    spans = []
    for f in Flight.objects.filter(user=user):
        for a, b in ((f.actual_dep, f.actual_arr), (f.sched_dep, f.sched_arr), (f.track_start, f.track_end)):
            if a and b and b > a:
                spans.append((a.timestamp(), b.timestamp()))
                break
    if not spans:
        return None
    spans.sort()
    merged = [list(spans[0])]
    for a, b in spans[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [m[0] for m in merged], [m[1] for m in merged]


def make_logged_at(windows):
    """`windows` as `logged_flight_windows` returns it, as a ``f(epoch) -> bool``."""
    if not windows:
        return None
    from bisect import bisect_right
    starts, ends = windows

    def logged_at(ep):
        i = bisect_right(starts, ep) - 1
        return i >= 0 and ep <= ends[i]
    return logged_at
