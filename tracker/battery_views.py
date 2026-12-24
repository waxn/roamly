"""Battery logging: the app's opt-in battery snapshots, and the Diagnostics →
Battery tab that reads them.

``POST /api/battery/push/``    the phone uploads a batch of samples
``GET  /api/battery/``         the tab's data (``battery_analysis.analyse``)
``GET  /api/battery/versions/`` battery use per app version, over the last 90 days
``GET  /api/battery/export/``  every sample in the window, as CSV or JSON

Nothing here touches location capture or upload: samples arrive on their own
endpoint and live in their own table.
"""
import csv
import json
import logging
from collections import Counter
from datetime import datetime, timedelta

from django.contrib.auth.decorators import login_required
from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import battery_analysis
from .models import BatterySample, Device
from .tz_utils import aware_local
from .views import (_checked_range, _hours_param, _parse_timestamp, _require_api_intent,
                    _require_json)

logger = logging.getLogger(__name__)

MAX_PUSH = 500             # samples per upload
MAX_ROWS = 20000           # samples one page load reads (~70 days at one per 5 min)
MAX_EXPORT = 200000
MAX_CHART_POINTS = 2000
VERSION_DAYS = 90          # how far back versions are compared
MAX_JSON_BYTES = {'app': 24000, 'settings': 6000, 'device': 3000}
MAX_APPS = 150             # packages kept per sample, the most used first
MAX_USE_MS = 8 * 86400 * 1000
MAX_NET_BYTES = 10**13

STATUSES = {'charging', 'discharging', 'full', 'not_charging', 'unknown', ''}
PLUGS = {'ac', 'usb', 'wireless', 'dock', ''}


def _num(value, lo, hi, cast=float):
    if value is None or isinstance(value, bool):
        return None
    try:
        n = cast(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if n != n or n < lo or n > hi:   # NaN or out of range
        return None
    return n


def _bool(value):
    return value if isinstance(value, bool) else None


def _json_obj(value, name):
    """A dict small enough to keep, or {}; an oversized ``app`` keeps its
    scalar counters and loses the bulky health maps first."""
    if not isinstance(value, dict):
        return {}
    cap = MAX_JSON_BYTES[name]
    if len(json.dumps(value)) <= cap:
        return value
    if name == 'app':
        trimmed = {k: v for k, v in value.items() if k != 'health'}
        health = value.get('health')
        if isinstance(health, dict):
            trimmed['health'] = {k: health[k] for k in ('m', 't') if k in health}
        if len(json.dumps(trimmed)) <= cap:
            return trimmed
        return {k: v for k, v in value.items() if not isinstance(v, (dict, list))}
    return {}


def _pairs(value, hi):
    """{package: [a, b]} with only well-formed, non-zero entries, the largest first."""
    out = []
    for pkg, v in (value.items() if isinstance(value, dict) else ()):
        if not isinstance(v, list) or len(v) != 2:
            continue
        pair = [_num(n, 0, hi, int) for n in v]
        if pkg and None not in pair and any(pair):
            out.append((str(pkg)[:150], pair))
    out.sort(key=lambda e: -sum(e[1]))
    return dict(out[:MAX_APPS])


def _span(value):
    """(since, until) in epoch ms, or None unless it runs forwards."""
    since, until = (_num(value.get(k), 1, 10**14, int) for k in ('since', 'until'))
    return (since, until) if since and until and since < until else None


def _apps(value):
    """Other apps' use as sent by the phone, rebuilt field by field: it is
    another app's name and numbers, so nothing unexpected is stored."""
    if not isinstance(value, dict) or not isinstance(value.get('access'), bool):
        return {}
    out = {'access': value['access']}
    span = _span(value)
    if span:
        out.update(since=span[0], until=span[1], use=_pairs(value.get('use'), MAX_USE_MS))
    net = value.get('net')
    net_span = _span(net) if isinstance(net, dict) else None
    if net_span:
        out['net'] = {'since': net_span[0], 'until': net_span[1], 'by': _pairs(net.get('by'), MAX_NET_BYTES)}
    kept = set(out.get('use', ())) | set((out.get('net') or {}).get('by', ()))
    names = value.get('names')
    if isinstance(names, dict):
        out['names'] = {p: str(names[p])[:60] for p in sorted(kept) if names.get(p)}
    return out


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def battery_push(request):
    """Store a batch of battery samples from the app.

    Body: {"samples": [{client_id, device_id, timestamp, battery: {...},
    device: {...}, app: {...}, settings: {...}, apps: {...}}, ...]}. Auth as cell_samples_push:
    the Bearer key resolves request.user. Re-sent samples are ignored by
    (user, client_id); rows that do not parse are skipped and counted.
    """
    err = _require_api_intent(request) or _require_json(request)
    if err:
        return err
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    samples = data.get('samples') if isinstance(data, dict) else None
    if not isinstance(samples, list):
        return JsonResponse({'error': 'samples must be a list'}, status=400)
    if len(samples) > MAX_PUSH:
        return JsonResponse({'error': f'Batch too large (max {MAX_PUSH})'}, status=400)

    user = request.user
    header_version = (request.META.get('HTTP_X_ROAMLY_VERSION') or '')[:20]
    skips = Counter()
    rows = []
    for row in samples:
        if not isinstance(row, dict):
            skips['not-an-object'] += 1
            continue
        client_id = str(row.get('client_id') or '').strip()[:40]
        if not client_id:
            skips['no-client-id'] += 1
            continue
        ts = _parse_timestamp(row.get('timestamp'))
        if not ts:
            skips['bad-timestamp'] += 1
            continue
        bat = row.get('battery') if isinstance(row.get('battery'), dict) else {}
        dev = _json_obj(row.get('device'), 'device')
        status = str(bat.get('status') or '')[:16]
        plugged = str(bat.get('plugged') or '')[:10]
        rows.append(BatterySample(
            user=user,
            device_id=str(row.get('device_id') or '')[:100],
            client_id=client_id,
            timestamp=ts,
            level=_num(bat.get('level'), 0, 100),
            status=status if status in STATUSES else 'unknown',
            plugged=plugged if plugged in PLUGS else '',
            temperature_c=_num(bat.get('temperature_c'), -50, 150),
            voltage_mv=_num(bat.get('voltage_mv'), 0, 100000, int),
            current_now=_num(bat.get('current_now'), -10**9, 10**9, int),
            current_avg=_num(bat.get('current_avg'), -10**9, 10**9, int),
            charge_counter_uah=_num(bat.get('charge_counter_uah'), 0, 10**10, int),
            energy_nwh=_num(bat.get('energy_nwh'), 0, 10**15, int),
            screen_on=_bool(dev.get('screen_on')),
            power_save=_bool(dev.get('power_save')),
            device_idle=_bool(dev.get('device_idle')),
            app_version=str(row.get('app_version') or header_version)[:20],
            device=dev,
            app=_json_obj(row.get('app'), 'app'),
            settings=_json_obj(row.get('settings'), 'settings'),
            apps=_apps(row.get('apps')),
        ))

    accepted = 0
    if rows:
        before = BatterySample.objects.filter(user=user).count()
        try:
            BatterySample.objects.bulk_create(rows, ignore_conflicts=True)
        except Exception as e:
            logger.warning("Battery bulk_create failed, falling back per row: %s", e)
            for obj in rows:
                try:
                    obj.save()
                except Exception as row_err:
                    skips['save-failed'] += 1
                    logger.warning("Battery sample rejected: %s", row_err)
        accepted = max(0, BatterySample.objects.filter(user=user).count() - before)
    if skips:
        logger.warning("Battery push from %s: %d submitted, %d accepted, skipped %s",
                       user.username, len(samples), accepted, dict(skips))
    # Nothing stored out of a batch that parsed: a server fault, so the phone keeps
    # the batch and retries. (Re-sent duplicates count as stored by the phone's
    # reckoning: it only needs to know whether to keep them.)
    if rows and accepted == 0 and skips.get('save-failed', 0) >= len(rows):
        return JsonResponse({'error': 'Nothing stored', 'submitted': len(samples)}, status=500)
    return JsonResponse({'status': 'ok', 'submitted': len(samples), 'accepted': accepted,
                         'skipped': sum(skips.values())})


def _window(request):
    """(start, end) from the Diagnostics page's controls, as location_diagnostics_api reads them."""
    start_date, end_date = _checked_range(request.GET.get('start_date'), request.GET.get('end_date'))
    if start_date and end_date:
        try:
            start = aware_local(datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0))
            end = aware_local(datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59),
                              end_of_day=True)
            return start, end
        except (TypeError, ValueError):
            pass
    if request.GET.get('all'):
        return None, None
    return timezone.now() - timedelta(hours=_hours_param(request.GET.get('hours', 24))), None


def _samples(request, limit):
    qs = BatterySample.objects.filter(user=request.user)
    device_id = request.GET.get('device_id') or ''
    if device_id:
        qs = qs.filter(device_id=device_id)
    start, end = _window(request)
    if start:
        qs = qs.filter(timestamp__gte=start)
    if end:
        qs = qs.filter(timestamp__lte=end)
    fields = ['device_id', 'client_id', 'timestamp', 'level', 'status', 'plugged', 'temperature_c',
              'voltage_mv', 'current_now', 'current_avg', 'charge_counter_uah', 'energy_nwh',
              'screen_on', 'power_save', 'device_idle', 'app_version', 'device', 'app', 'settings', 'apps']
    rows = list(qs.order_by('-timestamp').values(*fields)[:limit])
    rows.reverse()
    return rows, len(rows) >= limit


def _thin(points, n):
    if len(points) <= n:
        return points
    step = len(points) / float(n)
    return [points[int(i * step)] for i in range(n)] + [points[-1]]


@login_required
def battery_api(request):
    """The Battery tab: samples, drain rates per settings combination, the
    settings changes, and the newest sample's raw values."""
    rows, truncated = _samples(request, MAX_ROWS)
    result = battery_analysis.analyse(rows)
    result['series'] = _thin(result['series'], MAX_CHART_POINTS)
    result['rates'] = _thin(result['rates'], MAX_CHART_POINTS)
    result['apps'] = battery_analysis.app_usage(rows)
    result['truncated'] = truncated
    result['latest'] = rows[-1] if rows else None
    names = dict(Device.objects.filter(user=request.user).values_list('device_id', 'name'))
    seen = (BatterySample.objects.filter(user=request.user).values_list('device_id', flat=True)
            .order_by().distinct())
    result['devices'] = [{'device_id': d, 'name': names.get(d) or d} for d in seen]
    return JsonResponse(result, encoder=DjangoJSONEncoder)


@login_required
def battery_versions(request):
    """Battery use per app version on one phone (?device_id=, else the one that
    reported last), at that phone's current everyday settings. Its own window,
    not the page's: a version comparison needs weeks, not the last day."""
    qs = BatterySample.objects.filter(user=request.user,
                                      timestamp__gte=timezone.now() - timedelta(days=VERSION_DAYS))
    device_id = request.GET.get('device_id') or ''
    if not device_id:
        device_id = qs.order_by('-timestamp').values_list('device_id', flat=True).first() or ''
    qs = qs.filter(device_id=device_id)
    # The newest everyday settings. Bounded: a phone paused or recording for its
    # last 1,000 samples (days) falls back to whatever it reported last.
    recent = list(qs.order_by('-timestamp').values_list('settings', flat=True)[:1000])
    reference = next((s for s in recent if battery_analysis.everyday_tracking(s)), recent[0] if recent else {})
    fields = ['timestamp', 'level', 'status', 'plugged', 'charge_counter_uah', 'screen_on',
              'app_version', 'app', 'settings']
    result = battery_analysis.compare_versions(
        qs.order_by('timestamp').values(*fields).iterator(chunk_size=500), reference)
    result['device_id'] = device_id
    result['device_name'] = (Device.objects.filter(user=request.user, device_id=device_id)
                             .values_list('name', flat=True).first()) or device_id
    result['days'] = VERSION_DAYS
    return JsonResponse(result, encoder=DjangoJSONEncoder)


@login_required
def battery_export(request):
    """Every sample in the window, raw: ?format=json (nested, as stored) or csv
    (flattened: settings.*, app.*, health.*, capture.* columns)."""
    rows, _ = _samples(request, MAX_EXPORT)
    stamp = timezone.now().strftime('%Y%m%d-%H%M')
    if request.GET.get('format') == 'json':
        resp = HttpResponse(json.dumps(rows, cls=DjangoJSONEncoder, indent=1),
                            content_type='application/json')
        resp['Content-Disposition'] = f'attachment; filename="roamly-battery-{stamp}.json"'
        return resp
    flat = [battery_analysis.flatten(r) for r in rows]
    columns, seen = [], set()
    for r in flat:
        for k in r:
            if k not in seen:
                seen.add(k)
                columns.append(k)
    resp = HttpResponse(content_type='text/csv')
    resp['Content-Disposition'] = f'attachment; filename="roamly-battery-{stamp}.csv"'
    writer = csv.DictWriter(resp, fieldnames=columns)
    writer.writeheader()
    for r in flat:
        writer.writerow(r)
    return resp
