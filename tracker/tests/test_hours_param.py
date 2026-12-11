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
