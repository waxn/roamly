"""?hours= is parsed safely everywhere.

The map, stats and distance endpoints read it with a bare int() and handed it to
timedelta: hours=abc was a ValueError and a huge or negative number an
OverflowError, both a 500.
"""
from tracker.views import _MAX_HOURS, _hours_param


def test_a_normal_value_passes_through():
    assert _hours_param('168') == 168


def test_junk_falls_back_to_the_default():
    assert _hours_param('abc') == 24
    assert _hours_param(None) == 24
    assert _hours_param('1e5', default=720) == 720


def test_out_of_range_values_are_clamped():
    assert _hours_param('99999999999') == _MAX_HOURS
    assert _hours_param('-99999999999') == 1
    assert _hours_param('0') == 1


def test_int_param_falls_back_and_clamps():
    from tracker.views import _int_param
    assert _int_param('abc', 5000, 1, 50000) == 5000
    assert _int_param(None, 0, 0, 10) == 0
    assert _int_param('-3', 0, 0, 10) == 0
    assert _int_param('999999', 5000, 1, 50000) == 50000
    assert _int_param('25', 50, 1, 200) == 25


def test_an_unparseable_range_is_dropped_not_widened():
    # A bad pair used to skip the filter and scan the whole history.
    from tracker.views import _checked_range
    assert _checked_range('2026-01-01', '2026-01-31') == ('2026-01-01', '2026-01-31')
    assert _checked_range('2026-01-01T00:00:00-05:00', '2026-01-01T23:59:59-05:00')[0]
    assert _checked_range('abc', 'abc') == (None, None)
    assert _checked_range('2026-01-01', 'abc') == (None, None)
    assert _checked_range('99999-01-01', '99999-12-31') == (None, None)
    assert _checked_range('0001-01-01', '2026-01-01') == (None, None)
    assert _checked_range('2026-01-01', None) == ('2026-01-01', None)


def test_plural():
    from tracker.views import _plural
    assert _plural(1, 'point') == '1 point'
    assert _plural(0, 'point') == '0 points'
    assert _plural(1204, 'recorded point') == '1,204 recorded points'
    assert _plural(2, 'city', 'cities') == '2 cities'


def test_summary_durations_use_the_shared_format():
    from tracker.summary_email_tasks import _human_duration
    assert _human_duration(3583 * 3600 + 20 * 60) == '4mo 27d'
    assert _human_duration(26 * 3600 + 30 * 60) == '1d 2h'
    assert _human_duration(3 * 3600 + 20 * 60) == '3h 20m'
