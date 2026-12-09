"""Calorie estimates for the Health page, activity pages and the AI.

Pure functions, no Django and no I/O, so every formula is unit-tested on its own
(``tests/test_health_calc.py``) and the views only gather inputs.

What is *measured* (Health Connect / Zepp records, a workout's own totals) is
always preferred and always reported as recorded. Everything here is the
fallback and the sum, and the sum is always labelled an estimate because its
largest part, the resting burn, can only be estimated.

Resting burn (BMR): Mifflin-St Jeor, the usual equation for healthy adults.

    BMR = 10 * weight_kg + 6.25 * height_cm - 5 * age_years + s
    s = +5 for men, -161 for women, and -78 (their midpoint) when the sex is
    unknown, so an unknown profile does not lean either way.

A body measurement that is missing or implausible is replaced by a default (70 kg,
170 cm, 35 years). ``basis`` says how much of the figure came from the profile:
``'profile'`` when all four were usable, ``'mixed'`` when some were, ``'default'``
when none were.

Active burn is energy *above rest* (the resting part is already in the BMR):

  * a recorded activity: ``(MET - 1) * weight_kg * hours``, MET from the
    Compendium of Physical Activities, picked by average speed for walking,
    running and cycling and fixed for hiking, rowing and anything else;
  * steps: ``steps * 0.0005 * weight_kg`` kcal, about 35 kcal per thousand steps
    at 70 kg, i.e. the net cost of walking at 0.5 kcal per kg per km on a 0.76 m
    stride rounded up a little for the arm swing and standing about of an ordinary
    day.

A day's active burn is the first that applies of: the recorded ``calories_active``
total; otherwise the larger of the workouts' calories and the steps estimate (a
walk is in both, so they are not added). The resting part of a day that is still
under way is pro-rated by the fraction that has elapsed.

A recorded ``calories_total`` (Health Connect's TotalCaloriesBurned already
includes the resting burn) is never added to anything: when the phone recorded
one it *is* the total, ``total_source`` is ``'recorded'`` and ``estimated`` is
false, so the page never shows a measured total beside a contradicting estimate.
"""

DEFAULT_WEIGHT_KG = 70.0
DEFAULT_HEIGHT_CM = 170.0
DEFAULT_AGE_YEARS = 35

_SEX_OFFSET = {'male': 5.0, 'female': -161.0}
_SEX_OFFSET_UNKNOWN = -78.0

KCAL_PER_STEP_PER_KG = 0.0005

_INF = float('inf')

# (upper bound km/h exclusive, MET), ascending. Compendium of Physical Activities.
_MET_BY_SPEED = {
    'walk': ((3.2, 2.8), (4.8, 3.5), (5.6, 4.3), (6.4, 5.0), (7.2, 6.0), (_INF, 8.3)),
    'run': ((8.0, 8.3), (9.7, 9.8), (11.3, 11.0), (12.9, 12.3), (14.5, 14.0), (_INF, 16.0)),
    'ride': ((16.1, 4.0), (19.3, 6.8), (22.5, 8.0), (25.7, 10.0), (_INF, 12.0)),
}
# Used when the speed is unknown, and for kinds that are not graded by speed.
_MET_DEFAULT = {'walk': 3.5, 'run': 9.8, 'ride': 6.8, 'hike': 6.0, 'row': 7.0, 'other': 4.0}


def _clean(value, lo, hi):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


def clean_weight(weight_kg):
    return _clean(weight_kg, 20, 400)


def estimate_bmr(weight_kg=None, height_cm=None, age_years=None, sex=None):
    """Resting kcal per day. Returns ``{'kcal', 'basis', 'weight_kg'}``.

    ``weight_kg`` in the result is the weight the figure used (the default when
    none was given), because the activity and step estimates need the same one.
    """
    w = clean_weight(weight_kg)
    h = _clean(height_cm, 100, 250)
    a = _clean(age_years, 5, 110)
    s = str(sex or '').strip().lower()
    s = {'m': 'male', 'man': 'male', 'f': 'female', 'woman': 'female'}.get(s, s)
    s_known = s in _SEX_OFFSET
    given = sum(x is not None for x in (w, h, a)) + (1 if s_known else 0)
    basis = 'profile' if given == 4 else 'mixed' if given else 'default'
    w = w if w is not None else DEFAULT_WEIGHT_KG
    h = h if h is not None else DEFAULT_HEIGHT_CM
    a = a if a is not None else DEFAULT_AGE_YEARS
    offset = _SEX_OFFSET[s] if s_known else _SEX_OFFSET_UNKNOWN
    kcal = 10.0 * w + 6.25 * h - 5.0 * a + offset
    return {'kcal': round(max(kcal, 800.0), 1), 'basis': basis, 'weight_kg': w}


def met_for(kind, avg_speed_kmh=None):
    """The MET value for an activity kind at an average moving speed."""
    kind = kind if kind in _MET_DEFAULT else 'other'
    table = _MET_BY_SPEED.get(kind)
    try:
        speed = float(avg_speed_kmh)
    except (TypeError, ValueError):
        speed = None
    if table and speed is not None and speed > 0:
        for upper, met in table:
            if speed < upper:
                return met
    return _MET_DEFAULT[kind]


def estimate_activity_kcal(kind, duration_s, weight_kg=None, avg_speed_kmh=None):
    """Active kcal (above rest) for one activity, or ``None`` with no duration."""
    try:
        hours = float(duration_s) / 3600.0
    except (TypeError, ValueError):
        return None
    if not hours > 0:
        return None
    w = clean_weight(weight_kg) or DEFAULT_WEIGHT_KG
    return round(max(met_for(kind, avg_speed_kmh) - 1.0, 0.0) * w * hours, 1)


def steps_to_active_kcal(steps, weight_kg=None):
    """Active kcal for a step count, or ``None`` when there are no steps."""
    try:
        n = float(steps)
    except (TypeError, ValueError):
        return None
    if not n > 0:
        return None
    w = clean_weight(weight_kg) or DEFAULT_WEIGHT_KG
    return round(n * KCAL_PER_STEP_PER_KG * w, 1)


def estimate_daily_burn(bmr_kcal, active_recorded_kcal=None, workouts_kcal=None,
                        steps=None, weight_kg=None, day_fraction=1.0, total_recorded_kcal=None):
    """A day's total burn: resting estimate plus active burn.

    ``day_fraction`` (0..1) is how much of the day has elapsed, so today's resting
    part is not counted for hours that have not happened. Returns::

        {'bmr_kcal', 'active_kcal', 'active_source', 'total_kcal',
         'total_source', 'estimated'}

    ``active_source`` is ``'recorded'`` (the phone's own active-calories total),
    ``'workouts'``, ``'steps'`` or ``'none'``. ``total_source`` is ``'estimated'``
    (resting estimate + active; ``estimated`` is true) or ``'recorded'`` (the phone
    recorded a total, which already includes resting burn and is used as it is;
    ``bmr_kcal`` is then the remainder after the active part).
    """
    try:
        frac = min(max(float(day_fraction), 0.0), 1.0)
    except (TypeError, ValueError):
        frac = 1.0
    bmr = max(float(bmr_kcal or 0), 0.0) * frac

    def pos(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    recorded = pos(active_recorded_kcal)
    workouts = pos(workouts_kcal)
    from_steps = steps_to_active_kcal(steps, weight_kg)
    if recorded is not None:
        active, source = recorded, 'recorded'
    elif workouts is not None or from_steps is not None:
        if (workouts or 0.0) >= (from_steps or 0.0):
            active, source = workouts, 'workouts'
        else:
            active, source = from_steps, 'steps'
    else:
        active, source = 0.0, 'none'
    total_recorded = pos(total_recorded_kcal)
    if total_recorded is not None:
        total_r = int(round(total_recorded))
        active_r = min(int(round(active)), total_r)
        return {'bmr_kcal': total_r - active_r, 'active_kcal': active_r, 'active_source': source,
                'total_kcal': total_r, 'total_source': 'recorded', 'estimated': False}
    bmr_r, active_r = int(round(bmr)), int(round(active))
    return {
        'bmr_kcal': bmr_r,
        'active_kcal': active_r,
        'active_source': source,
        'total_kcal': bmr_r + active_r,      # the parts as shown, so they always add up
        'total_source': 'estimated',
        'estimated': True,
    }


# Appended to the recap and summary prompts that are given a ``health`` block.
AI_PROMPT_RULE = (
    " If the JSON has a `health` block, mention at most one thing from it, and "
    "only when it stands out: a workout by name, or a step count that is "
    "clearly high. Otherwise leave health out entirely. Never mention "
    "calories, and never say that no workout was logged."
)

_NARRATIVE_DROP = ('active_calories_kcal', 'total_calories_recorded_kcal', 'estimated_total_burn_kcal',
                   'estimated_rest_kcal', 'estimated_active_kcal', 'active_kcal_basis',
                   'total_active_calories_kcal', 'average_estimated_total_burn_kcal',
                   'calories_kcal', 'calories_estimated_kcal', 'note')


def for_narrative(health):
    """A ``views._health_summary`` block cut down for a written recap.

    Calories (the estimated burn above all) are dropped rather than left to a
    prompt rule: a model handed a resting burn will recite it, and a recap that
    reads out "around 1,760 total" is a stats dump, not a recap. Steps and
    workouts stay. The Ask tool still gets the full block.
    """
    if not health:
        return health

    def strip(obj):
        if isinstance(obj, dict):
            return {k: strip(v) for k, v in obj.items() if k not in _NARRATIVE_DROP and v is not None}
        if isinstance(obj, list):
            return [strip(v) for v in obj]
        return obj
    return strip(health)
