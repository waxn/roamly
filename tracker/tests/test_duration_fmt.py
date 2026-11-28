"""The compact duration format (y / mo / d / h / m, two largest non-zero units)
agrees between its Python and JavaScript implementations."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tracker.duration_fmt import format_duration_short

MIN, HOUR, DAY = 60, 3600, 86400
YEAR = 31557600
MONTH = 2629800

VECTORS = [
    (0, '0m'),
    (-5, '0m'),
    (None, '0m'),
    ('nonsense', '0m'),
    (float('nan'), '0m'),
    (1, '<1m'),
    (59, '<1m'),
    (60, '1m'),
    (45 * MIN, '45m'),
    (59 * MIN + 59, '59m'),
    (HOUR, '1h'),
    (3 * HOUR + 20 * MIN, '3h 20m'),
    (3 * HOUR + 20 * MIN + 59, '3h 20m'),          # floored, not rounded
    (DAY, '1d'),
    (5 * DAY + 4 * HOUR, '5d 4h'),
    (5 * DAY + 4 * HOUR + 30 * MIN, '5d 4h'),      # third unit dropped
    (5 * DAY + 20 * MIN, '5d 20m'),                # zero hours skipped
    (MONTH, '1mo'),
    (3 * MONTH + 2 * DAY, '3mo 2d'),
    (YEAR, '1y'),
    (2 * YEAR + 3 * MONTH, '2y 3mo'),
    (2 * YEAR + 5 * DAY, '2y 5d'),                 # zero months skipped
    (YEAR - 1, '11mo 30d'),                        # never reaches 12 months
    (30 * YEAR + 11 * MONTH, '30y 11mo'),
    (90.9, '1m'),
]


@pytest.mark.parametrize('seconds,expected', VECTORS)
def test_python_format(seconds, expected):
    assert format_duration_short(seconds) == expected


def test_js_twin_matches_python():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed')
    js = Path(__file__).resolve().parent.parent / 'static' / 'tracker' / 'duration.js'
    numeric = [None if (v is None or isinstance(v, str) or v != v) else v for v, _ in VECTORS]
    # A deterministic sweep across every magnitude, on top of the fixed vectors.
    sweep = [n * f for f in (1, 7, 61, 3601, 90001, 2700001, 31557601) for n in range(0, 40)]
    inputs = numeric + sweep
    script = (
        "const d=require(process.argv[1]);"
        "const xs=JSON.parse(process.argv[2]);"
        "process.stdout.write(JSON.stringify(xs.map(x=>d.format(x===null?NaN:x))));"
    )
    out = subprocess.run([node, '-e', script, str(js), json.dumps(inputs)],
                         capture_output=True, text=True, check=True, timeout=30).stdout
    got = json.loads(out)
    want = [format_duration_short(float('nan') if x is None else x) for x in inputs]
    assert got == want
