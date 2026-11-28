"""Compact human durations: years, months, days, hours, minutes.

The one Python definition of the format; ``static/tracker/duration.js`` is its
browser twin and ``tests/test_duration_fmt.py`` runs both over the same vectors,
so a figure never reads differently depending on which side drew it.

Rule: break the span into y / mo / d / h / m, drop the units that are zero, and
keep the **two largest** that remain, so ``2y 3mo``, ``5d 4h``, ``3h 20m``, ``45m``.
The last kept unit is floored, never rounded up, so a figure is never longer than
the time it describes. A year is 365.25 days and a month a twelfth of that (so a
remainder under a year never reaches 12 months). Under a minute reads ``<1m``;
zero, negative or unusable input reads ``0m``.
"""
import math

_MIN = 60
_HOUR = 3600
_DAY = 86400
_YEAR = 31557600           # 365.25 days
_MONTH = 2629800           # a twelfth of a year

_UNITS = (('y', _YEAR), ('mo', _MONTH), ('d', _DAY), ('h', _HOUR), ('m', _MIN))


def format_duration_short(seconds):
    """``seconds`` as at most two units, e.g. ``'2y 3mo'``, ``'5d 4h'``, ``'3h 20m'``."""
    try:
        s = int(math.floor(float(seconds)))
    except (TypeError, ValueError, OverflowError):
        return '0m'
    if s <= 0:
        return '0m'
    if s < _MIN:
        return '<1m'
    parts = []
    for label, size in _UNITS:
        n, s = divmod(s, size)
        if n:
            parts.append(f'{n}{label}')
            if len(parts) == 2:
                break
    return ' '.join(parts)
