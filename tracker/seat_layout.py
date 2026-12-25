"""Guess window / middle / aisle from a seat number and the aircraft type.

There is no free source of each airline's seat map, so this works from the
*typical* economy cabin of each aircraft type: the letters, split into the
blocks between the aisles. That is reliable for the seat's position because
airlines letter seats by position — `A` is always a window, and a letter
missing from a layout (no `B` on an A220) means the layout doesn't fit, which
answers '' rather than a guess.

Premium cabins vary far more between airlines, so there only the ends are
trusted: `A`, or a letter at or past the economy cabin's last window letter,
is a window. In business and first everything else is an aisle (those cabins
have no middle seats); in premium economy it is left unknown.
"""
import re

# Economy layouts, letters per block between aisles. Matched against the
# aircraft model in order, so the more specific patterns come first.
_LAYOUTS = [
    (r'\ba220|\bcs ?[13]00|c ?series|\bbcs[13]', ('AC', 'DEF')),
    (r'\bmd-?[89]\d|\bdc-?9|\b717|\bb712', ('AC', 'DEF')),
    (r'\be-?1[79][05]|\bembraer 1[79][05]|\berj[- ]?1[79]\d|\be[79][05](?!\d)|\bcrj|\bcanadair|'
     r'\batr\b|\bdash ?8|\bq400|\bdh8', ('AC', 'DF')),
    (r'\ba3(18|19|20|21)(?!\d)|\ba2[01]n\b|\b737(?!\d)|\bb73\d|\bb3[89]m|\b757(?!\d)|\bb75\d',
     ('ABC', 'DEF')),
    (r'\b787(?!\d)|\bb78\d|dreamliner', ('ABC', 'DEF', 'GHJ')),
    (r'\ba350(?!\d)|\ba35k|\ba359', ('ABC', 'DEF', 'GHK')),
    (r'\ba3[34]\d(?!\d)', ('AC', 'DEFG', 'HK')),
    (r'\b777(?!\d)|\bb77[\dlw]|\b747(?!\d)|\bb74\d|\ba380(?!\d)|\ba388', ('ABC', 'DEFG', 'HJK')),
]

_SEAT_RE = re.compile(r'^\s*(\d{1,3})\s*([A-Z])\s*$')


def layout_for(aircraft_model):
    """The economy layout for an aircraft model string, or None."""
    m = (aircraft_model or '').lower()
    if not m:
        return None
    for pattern, layout in _LAYOUTS:
        if re.search(pattern, m):
            return layout
    return None


def seat_type(seat, aircraft_model, seat_class=''):
    """'window', 'middle', 'aisle', or '' when it can't be told."""
    sm = _SEAT_RE.match((seat or '').upper())
    layout = layout_for(aircraft_model)
    if not sm or not layout:
        return ''
    letter = sm.group(2)
    last_window = layout[-1][-1]

    if seat_class in ('business', 'first', 'premium'):
        if letter == 'A' or letter >= last_window:
            return 'window'
        return 'aisle' if seat_class != 'premium' else ''
    if seat_class not in ('', 'economy'):
        return ''

    for i, block in enumerate(layout):
        if letter not in block:
            continue
        pos = block.index(letter)
        if (i == 0 and pos == 0) or (i == len(layout) - 1 and pos == len(block) - 1):
            return 'window'
        # A seat at either end of a block sits on an aisle (the outer ends
        # are windows, handled above).
        if pos == 0 or pos == len(block) - 1:
            return 'aisle'
        return 'middle'
    return ''
