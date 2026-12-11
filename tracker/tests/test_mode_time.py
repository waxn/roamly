"""Time in a travel mode never bridges a lost track.

Achievements showed 82% of all recorded time as walking: two walks hours apart
with the phone off between them were one same-mode run, and every interval in
it counted. A gap longer than the classifier's journey-splitting limit now
counts nothing, except in a plane, whose fixes are hours apart by nature.
"""
from tracker.transport_tasks import _MAX_BRIDGE_S, mode_interval_seconds


def test_short_gaps_count_in_full():
    assert mode_interval_seconds('walk', 30) == 30
    assert mode_interval_seconds('walk', _MAX_BRIDGE_S) == _MAX_BRIDGE_S


def test_a_lost_track_counts_nothing():
    assert mode_interval_seconds('walk', 9 * 3600) == 0
    assert mode_interval_seconds('vehicle', _MAX_BRIDGE_S + 1) == 0


def test_a_flight_bridges_the_hours_without_gps():
    assert mode_interval_seconds('plane', 6 * 3600) == 6 * 3600
    assert mode_interval_seconds('plane', 3 * 86400) == 0


def test_non_positive_gaps_count_nothing():
    assert mode_interval_seconds('walk', 0) == 0
    assert mode_interval_seconds('walk', -5) == 0
