"""Data for Chronicle's full-page calendar ("Jump to day").

``GET /api/layout/calendar/?from=YYYY-MM&months=N`` returns per-day aggregates for
``N`` calendar months (newest first) starting at month ``from`` and going back in
time, scoped strictly to the requesting user. Nothing is computed per point: one
grouped query per source over the whole range.

Query parameters
  from     YYYY-MM, the NEWEST month wanted (default: the current local month; a
           later month is clamped to it).
  months   1..6 (default 3).

Response
  {
    "today": "2026-11-27",           # the user's local today
    "earliest": "2024-02" | null,    # first month with any data (null: empty account)
    "months": {
      "2026-11": {                   # every requested month is present, maybe empty
        "2026-11-03": {"p": 812, "km": 12.4, "v": 3, "j": 1, "n": 1, "ph": 2, "f": 1, "a": 1}
      }
    }
  }
Day keys: ``p`` GPS points, ``km`` distance (only when Stats' daily snapshot has
it), ``v`` visits starting that day, ``j`` 1 when a journal entry with a title or
text exists, ``n`` 1 when it has a quick note, ``ph`` journal photos, ``f``
flights, ``a`` recorded activities and imported workouts. Keys with nothing are
omitted and days with nothing are absent.

Days are the user's LOCAL days (see docs/claude/local-time.md). Cached on the same
token as the timeline feed (location/health generations, journal and flight
edits), 2 minutes for a range that includes the current month, 10 minutes else.
"""
import logging
from datetime import date, timedelta

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import Count
from django.db.models.functions import Length, TruncDate
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .layout_timeline import _cache_token, _day_start, _earliest_day
from .models import Activity, Device, Flight, HealthWorkout, JournalEntry, Location, StatsSnapshot, Visit

logger = logging.getLogger(__name__)

DEFAULT_MONTHS = 3
MAX_MONTHS = 6


def _parse_month(value):
    try:
        y, m = str(value).split('-')
        if len(y) != 4 or len(m) != 2:
            return None
        return date(int(y), int(m), 1)
    except (TypeError, ValueError):
        return None


def _shift_month(d, delta):
    idx = d.year * 12 + (d.month - 1) + delta
    return date(idx // 12, idx % 12 + 1, 1)


def _put(out, day, key, value):
    if day is None or not value:
        return
    out.setdefault(day.isoformat(), {})[key] = value


def build_calendar(user, device_ids, newest, months, today):
    """{'YYYY-MM': {'YYYY-MM-DD': {...}}} for ``months`` months ending at ``newest``."""
    oldest = _shift_month(newest, -(months - 1))
    lo = oldest
    hi = min(_shift_month(newest, 1), today + timedelta(days=1))   # exclusive
    keys = [_shift_month(newest, -i).strftime('%Y-%m') for i in range(months)]
    days = {}
    if hi <= lo:
        return {k: {} for k in keys}
    start, end = _day_start(lo), _day_start(hi)
    tz = timezone.get_current_timezone()

    if device_ids:
        for d, n in (Location.objects.filter(device_id__in=device_ids, timestamp__gte=start, timestamp__lt=end)
                     .order_by().annotate(d=TruncDate('timestamp', tzinfo=tz))
                     .values('d').annotate(n=Count('id')).values_list('d', 'n')):
            _put(days, d, 'p', n)
    for d, n in (Visit.objects.filter(device__user=user, start_time__gte=start, start_time__lt=end)
                 .order_by().annotate(d=TruncDate('start_time', tzinfo=tz))
                 .values('d').annotate(n=Count('id')).values_list('d', 'n')):
        _put(days, d, 'v', n)
    for model in (Activity, HealthWorkout):
        for d, n in (model.objects.filter(user=user, start_time__gte=start, start_time__lt=end)
                     .order_by().annotate(d=TruncDate('start_time', tzinfo=tz))
                     .values('d').annotate(n=Count('id')).values_list('d', 'n')):
            if d:
                day = days.setdefault(d.isoformat(), {})
                day['a'] = day.get('a', 0) + n
    for e in (JournalEntry.objects.filter(user=user, date__gte=lo, date__lt=hi)
              .annotate(n_photos=Count('photos'), body_len=Length('body'))
              .values('date', 'title', 'quick_note', 'body_len', 'n_photos')):
        if e['title'] or (e['body_len'] or 0) > 0:
            _put(days, e['date'], 'j', 1)
        if (e['quick_note'] or '').strip():
            _put(days, e['date'], 'n', 1)
        _put(days, e['date'], 'ph', int(e['n_photos'] or 0))
    for d, n in (Flight.objects.filter(user=user, date__gte=lo, date__lt=hi)
                 .order_by().values('date').annotate(n=Count('id')).values_list('date', 'n')):
        _put(days, d, 'f', n)

    # Distance comes from Stats' daily snapshot (already gated); a day without
    # one just has no figure rather than costing a track scan.
    snap = StatsSnapshot.objects.filter(user=user, computed_at__isnull=False).only('stats_json').first()
    dist = ((snap.stats_json or {}).get('distance') or {}) if snap else {}
    s_days, s_km = dist.get('days') or [], dist.get('distances') or []
    if isinstance(s_days, list) and isinstance(s_km, list):
        lo_iso, hi_iso = lo.isoformat(), (hi - timedelta(days=1)).isoformat()
        for d, v in zip(s_days, s_km):
            if isinstance(d, str) and lo_iso <= d[:10] <= hi_iso:
                try:
                    km = round(float(v or 0), 1)
                except (TypeError, ValueError):
                    continue
                if km > 0:
                    days.setdefault(d[:10], {})['km'] = km

    out = {k: {} for k in keys}
    for iso, info in days.items():
        bucket = out.get(iso[:7])
        if bucket is not None and info:
            bucket[iso] = info
    return out


@login_required
@require_GET
def calendar_api(request):
    user = request.user
    today = timezone.localdate()
    current = today.replace(day=1)
    newest = current
    if request.GET.get('from'):
        newest = _parse_month(request.GET.get('from'))
        if newest is None:
            return JsonResponse({'error': 'from must be a month (YYYY-MM).'}, status=400)
        newest = min(newest, current)
    try:
        months = int(request.GET.get('months') or DEFAULT_MONTHS)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'months must be a whole number.'}, status=400)
    months = max(1, min(months, MAX_MONTHS))
    try:
        key = f'lx_cal:{user.id}:{_cache_token(user)}:{today.isoformat()}:{newest:%Y-%m}:{months}'
        payload = cache.get(key)
        if payload is None:
            device_ids = list(Device.objects.filter(user=user).values_list('id', flat=True))
            first = _earliest_day(user, device_ids)
            payload = {
                'today': today.isoformat(),
                'earliest': first.strftime('%Y-%m') if first else None,
                'months': build_calendar(user, device_ids, newest, months, today),
            }
            cache.set(key, payload, 120 if newest >= current else 600)
    except Exception:
        logger.exception('calendar_api failed for user %s', user.id)
        return JsonResponse({'error': 'The calendar could not be loaded.'}, status=500)
    return JsonResponse(payload)
