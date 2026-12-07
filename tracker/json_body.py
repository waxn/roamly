"""Type checks for JSON request bodies, so a wrong type is a 400, not a 500.

Views read ``data['subtitle'][:400]`` or ``float(data['latitude'])`` straight
off ``json.loads``. A body that is a list, a number where a string belongs, or a
string that is not a number raised inside the view and came back as a 500, and
``float()`` happily accepts ``"nan"``/``"inf"`` (and ``json.loads`` the bare
``NaN`` literal), which then sat in a FloatField and broke every map and
distance computed from it. Each helper raises ``BadBody`` with the message the
400 should carry; the view catches it once.
"""
import json
import math

from django.http import JsonResponse


class BadBody(ValueError):
    """A request body, or one field of it, of the wrong type or range."""

    def response(self):
        return JsonResponse({'error': str(self)}, status=400)


def object_body(request):
    """The request body parsed as a JSON object."""
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise BadBody('Invalid JSON')
    if not isinstance(data, dict):
        raise BadBody('Expected a JSON object')
    return data


def text(data, key, max_len=None, strip=False):
    """``data[key]`` as a string; a missing or null value is ''."""
    value = data.get(key)
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise BadBody(f'{key} must be a string')
    if strip:
        value = value.strip()
    return value[:max_len] if max_len is not None else value


def finite_float(value, key, lo=None, hi=None):
    """A finite number within [lo, hi], or None for null/''. Accepts numeric
    strings, since form posts send numbers as text."""
    if value is None or value == '':
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise BadBody(f'{key} must be a number')
    try:
        number = float(value)
    except ValueError:
        raise BadBody(f'{key} must be a number')
    if not math.isfinite(number) or (lo is not None and number < lo) \
            or (hi is not None and number > hi):
        raise BadBody(f'{key} is out of range')
    return number
