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
