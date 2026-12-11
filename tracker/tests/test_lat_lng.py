"""Coordinates posted to a place or editor endpoint must be on the globe.

``float()`` accepts "nan", "inf" and 1e9; such a value sat in a FloatField
and broke the radius queries and maps built on the point.
"""
import pytest

from tracker.views import _lat_lng


def test_lat_lng_accepts_numbers_and_numeric_strings():
    assert _lat_lng(51.5, '-0.12') == (51.5, -0.12)
    assert _lat_lng(-90, 180) == (-90.0, 180.0)


@pytest.mark.parametrize('lat,lng', [
    ('nan', 0), (0, 'inf'), (91, 0), (0, -180.5), (1e9, 1e9), ('x', 0),
])
def test_lat_lng_refuses_off_globe(lat, lng):
    with pytest.raises(ValueError):
        _lat_lng(lat, lng)


def test_lat_lng_refuses_missing():
    with pytest.raises(TypeError):
        _lat_lng(None, 0)
