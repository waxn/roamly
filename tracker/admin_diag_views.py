"""Admin panel diagnostics: Bots, Traffic, Uploads, Security and Performance.

One JSON endpoint per tab, all admin-only and cached for a minute like
``admin_overview_api``, all over the same ``?range=24h|7d|30d|all`` windows.
They read the columns RequestLoggingMiddleware fills from client_classify
(migration 0134) and the UploadBatch rows (0135). Requests logged before 0134
have a blank ``client_kind``; they are counted as "unclassified", never as
humans or bots.

Raw rows only go back as far as the access-log retention (30 days by
default). The daily series for 30d / all fill older days from
DailyLogRollup's bot and upload columns where the rollup has them.
"""

import statistics
from datetime import timezone as dt_timezone

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Max, Q, Sum
from django.db.models.functions import TruncDate, TruncHour
from django.http import JsonResponse
from django.utils import timezone

from . import client_classify as cc
from . import geoip_utils

_TTL = 60
_UTC = dt_timezone.utc


def _admin_guard(request):
    from .views import _require_admin
    return _require_admin(request)


def _window(request):
    """(range, since, granularity) for ?range=, as the Monitoring tab reads it."""
    from .views import _ADMIN_RANGES
    rng = request.GET.get('range', '24h')
    if rng not in _ADMIN_RANGES:
        rng = '24h'
    delta, gran = _ADMIN_RANGES[rng]
    return rng, (timezone.now() - delta) if delta else None, gran


def _cached_view(name, build):
    """Wrap ``build(request, rng, since, gran) -> dict`` as an admin endpoint."""
    @login_required
    def view(request):
        err = _admin_guard(request)
        if err:
            return err
        rng, since, gran = _window(request)
        key = f'admin_diag:{name}:{rng}'
        payload = cache.get(key)
        if payload is None:
            payload = build(request, rng, since, gran)
            payload['range'] = rng
            payload['granularity'] = gran
            cache.set(key, payload, _TTL)
        return JsonResponse(payload, encoder=DjangoJSONEncoder)
    view.__name__ = f'admin_{name}_api'
    return view


def _access(since):
    from .models import AccessLog
    qs = AccessLog.objects.all()
    return qs.filter(timestamp__gte=since) if since else qs


def _uploads(since):
    from .models import UploadBatch
    qs = UploadBatch.objects.all()
    return qs.filter(timestamp__gte=since) if since else qs


def _series(qs, gran, **aggregates):
    """[{t, <name>: value, ...}] bucketed by UTC hour or day."""
    trunc = TruncHour if gran == 'hour' else TruncDate
    rows = (qs.annotate(t=trunc('timestamp', tzinfo=_UTC)).values('t')
            .annotate(**aggregates).order_by('t'))
    return [{'t': r['t'].isoformat(), **{k: r[k] or 0 for k in aggregates}} for r in rows]


def _with_rollups(series, gran, since, fields):
    """Put DailyLogRollup days that predate the raw rows in front of a daily
    series. ``fields`` maps series keys to rollup columns."""
    if gran != 'day':
        return series
    from .models import DailyLogRollup
    first = series[0]['t'] if series else None
    qs = DailyLogRollup.objects.all()
    if since:
        qs = qs.filter(date__gte=since.astimezone(_UTC).date())
    if first:
        qs = qs.filter(date__lt=first)
    older = [
        {'t': r.date.isoformat(), **{k: getattr(r, col) for k, col in fields.items()}}
        for r in qs.order_by('date')
    ]
    # Days that rolled up before the column existed are all zero: drop them.
    older = [d for d in older if any(d[k] for k in fields)]
    return older + series


def _iso(dt):
    return dt.isoformat() if dt else None


# ── Bots ─────────────────────────────────────────────────────────────────────

def _build_bots(request, rng, since, gran):
    acc = _access(since)
    bots = acc.filter(client_kind='bot')
    kinds = dict(acc.values('client_kind').annotate(n=Count('id')).values_list('client_kind', 'n'))
    classified = sum(n for k, n in kinds.items() if k)
    bot_total = kinds.get('bot', 0)

    series = _series(
        acc.exclude(client_kind=''), gran,
        bots=Count('id', filter=Q(client_kind='bot')),
        people=Count('id', filter=Q(client_kind='browser')),
        other=Count('id', filter=Q(client_kind__in=['app', 'script'])),
    )
    series = _with_rollups(series, gran, since, {'bots': 'bot_requests'})
    for s in series:
        s.setdefault('people', 0)
        s.setdefault('other', 0)

    top = list(
        bots.values('client_name', 'bot_category')
        .annotate(count=Count('id'), ips=Count('ip_address', distinct=True),
                  last_seen=Max('timestamp'), errors=Count('id', filter=Q(status_code__gte=400)))
        .order_by('-count')[:30]
    )
    for row in top[:15]:
        paths = (bots.filter(client_name=row['client_name']).values('path')
                 .annotate(n=Count('id')).order_by('-n')[:3])
        row['top_paths'] = [{'path': p['path'], 'count': p['n']} for p in paths]

    robots = list(
        acc.filter(path__in=['/robots.txt', '/sitemap.xml']).order_by('-timestamp')[:25]
        .values('timestamp', 'path', 'client_name', 'client_kind', 'ip_address', 'user_agent')
    )
    recent = list(
        bots.order_by('-timestamp')[:40]
        .values('timestamp', 'client_name', 'bot_category', 'path', 'status_code', 'ip_address')
    )
    scripts = list(
        acc.filter(client_kind='script').values('client_name')
        .annotate(count=Count('id'), ips=Count('ip_address', distinct=True), last_seen=Max('timestamp'))
        .order_by('-count')[:15]
    )
    return {
        'bot_requests': bot_total,
        'bot_share': round(100 * bot_total / classified, 1) if classified else None,
        'distinct_bots': bots.values('client_name').distinct().count(),
        'ai_requests': bots.filter(bot_category='ai').count(),
        'robots_fetches': acc.filter(path='/robots.txt').count(),
        'unclassified': kinds.get('', 0),
        'kinds': {k or 'unclassified': n for k, n in kinds.items()},
        'categories': list(bots.values('bot_category').annotate(count=Count('id')).order_by('-count')),
        'series': series,
        'top_bots': top,
        'scripts': scripts,
        'robots': robots,
        'recent': recent,
    }


# ── Traffic sources ──────────────────────────────────────────────────────────

def _page_views(since):
    """Pages a person loaded: GET, a browser, not the API, not an error."""
    return (_access(since).filter(client_kind='browser', method='GET', status_code__lt=400)
            .exclude(path__startswith='/api/'))


def _build_traffic(request, rng, since, gran):
    views = _page_views(since)
    external = views.exclude(referrer_domain='')
    total = views.count()
    ext_total = external.count()

    series = _series(views, gran, views=Count('id'),
                     external=Count('id', filter=~Q(referrer_domain='')))

    domains = list(external.values('referrer_domain').annotate(count=Count('id'))
                   .order_by('-count')[:500])
    categories = {'direct': total - ext_total}
    for d in domains:
        cat = cc.referrer_category(d['referrer_domain'])
        categories[cat] = categories.get(cat, 0) + d['count']
    top_referrers = [
        {'domain': d['referrer_domain'], 'category': cc.referrer_category(d['referrer_domain']),
         'count': d['count']}
        for d in domains[:25]
    ]
    arrivals = views.filter(~Q(referrer_domain='') | ~Q(utm_source=''))
    return {
        'page_views': total,
        'visitors': views.exclude(ip_address__isnull=True).values('ip_address').distinct().count(),
        'external_visits': ext_total,
        'external_share': round(100 * ext_total / total, 1) if total else None,
        'referring_sites': external.values('referrer_domain').distinct().count(),
        'series': series,
        'categories': sorted(({'category': k, 'count': v} for k, v in categories.items() if v),
                             key=lambda c: -c['count']),
        'top_referrers': top_referrers,
        'utm_sources': list(views.exclude(utm_source='').values('utm_source')
                            .annotate(count=Count('id')).order_by('-count')[:15]),
        'landing_pages': list(arrivals.values('path').annotate(count=Count('id'))
                              .order_by('-count')[:15]),
        'top_pages': list(views.values('path').annotate(count=Count('id')).order_by('-count')[:15]),
        'recent': list(external.order_by('-timestamp')[:30]
                       .values('timestamp', 'referrer_domain', 'utm_source', 'path', 'ip_address')),
    }


# ── Uploads ──────────────────────────────────────────────────────────────────

_LAG = ExpressionWrapper(F('timestamp') - F('newest_point'), output_field=DurationField())


def _seconds(td):
    return round(td.total_seconds()) if td is not None else None


def _build_uploads(request, rng, since, gran):
    ups = _uploads(since)
    ok = ups.filter(status_code__lt=400)
    totals = ups.aggregate(
        batches=Count('id'), failed=Count('id', filter=Q(status_code__gte=400)),
        sum_submitted=Sum('submitted'), sum_stored=Sum('stored'), sum_dupes=Sum('duplicates'),
        sum_rejected=Sum('rejected'), avg_ms=Avg('response_ms'), avg_size=Avg('submitted'),
        sum_bytes=Sum('bytes'),
    )
    # Median lag from the newest few thousand: exact enough, and bounded.
    lags = [
        (ts - newest).total_seconds()
        for ts, newest in ok.exclude(newest_point__isnull=True).order_by('-timestamp')
        .values_list('timestamp', 'newest_point')[:5000]
    ]
    series = _series(ups, gran, batches=Count('id'), points=Sum('stored'),
                     failed=Count('id', filter=Q(status_code__gte=400)))
    series = _with_rollups(series, gran, since, {'batches': 'upload_batches', 'points': 'upload_points'})
    for s in series:
        s.setdefault('failed', 0)

    devices = list(
        ups.values('user__username', 'devices', 'endpoint')
        .annotate(batches=Count('id'), points=Sum('stored'), dupes=Sum('duplicates'),
                  rejects=Sum('rejected'), failed=Count('id', filter=Q(status_code__gte=400)),
                  avg_size=Avg('submitted'), last_upload=Max('timestamp'),
                  last_ok=Max('timestamp', filter=Q(status_code__lt=400)),
                  max_lag=Max(_LAG), version=Max('app_version'), client=Max('client_name'))
        .order_by('-last_upload')[:100]
    )
    for d in devices:
        d['max_lag_s'] = _seconds(d.pop('max_lag'))
        d['avg_size'] = round(d['avg_size'] or 0, 1)
        d['username'] = d.pop('user__username')

    return {
        'batches': totals['batches'] or 0,
        'failed': totals['failed'] or 0,
        'submitted': totals['sum_submitted'] or 0,
        'stored': totals['sum_stored'] or 0,
        'duplicates': totals['sum_dupes'] or 0,
        'rejected': totals['sum_rejected'] or 0,
        'bytes': totals['sum_bytes'] or 0,
        'devices_seen': ups.exclude(devices='').values('devices').distinct().count(),
        'avg_ms': round(totals['avg_ms']) if totals['avg_ms'] is not None else None,
        'avg_size': round(totals['avg_size'], 1) if totals['avg_size'] is not None else None,
        'median_lag_s': round(statistics.median(lags)) if lags else None,
        'series': series,
        'by_endpoint': list(ups.values('endpoint').annotate(batches=Count('id'), points=Sum('stored'))
                            .order_by('-batches')),
        'statuses': {str(k): v for k, v in ups.values('status_code').annotate(n=Count('id'))
                     .values_list('status_code', 'n')},
        'app_versions': list(ups.exclude(app_version='').values('app_version')
                             .annotate(batches=Count('id'), users=Count('user', distinct=True))
                             .order_by('-batches')[:15]),
        'devices': devices,
    }


@login_required
def admin_upload_batches_api(request):
    """Paginated upload rows: ?page, ?user, ?device, ?endpoint, ?failed=1."""
    err = _admin_guard(request)
    if err:
        return err
    from .models import UploadBatch
    from .views import _int_param
    page = _int_param(request.GET.get('page'), 1, 1, 10 ** 6)
    per_page = _int_param(request.GET.get('per_page'), 50, 1, 200)
    qs = UploadBatch.objects.select_related('user').order_by('-timestamp')
    user = request.GET.get('user', '').strip()
    device = request.GET.get('device', '').strip()
    endpoint = request.GET.get('endpoint', '').strip()
    if user:
        qs = qs.filter(user__username__icontains=user)
    if device:
        qs = qs.filter(devices__icontains=device)
    if endpoint:
        qs = qs.filter(endpoint=endpoint)
    if request.GET.get('failed') in ('1', 'true'):
        qs = qs.filter(Q(status_code__gte=400) | Q(rejected__gt=0))
    total = qs.count()
    offset = (page - 1) * per_page
    rows = []
    for u in qs[offset:offset + per_page]:
        rows.append({
            'id': u.id, 'timestamp': _iso(u.timestamp), 'user': u.user.username if u.user else None,
            'endpoint': u.endpoint, 'devices': u.devices, 'submitted': u.submitted,
            'stored': u.stored, 'duplicates': u.duplicates, 'rejected': u.rejected,
            'oldest': _iso(u.oldest_point), 'newest': _iso(u.newest_point),
            'lag_s': _seconds(u.timestamp - u.newest_point) if u.newest_point else None,
            'status': u.status_code, 'ms': u.response_ms, 'bytes': u.bytes, 'gzip': u.gzip,
            'client': u.client_name, 'app_version': u.app_version, 'ip': u.ip_address,
        })
    return JsonResponse({'total': total, 'page': page, 'per_page': per_page, 'rows': rows},
                        encoder=DjangoJSONEncoder)


# ── Security ─────────────────────────────────────────────────────────────────

_API_401 = Q(status_code=401, path__startswith='/api/')


def _build_security(request, rng, since, gran):
    from .models import ActionLog
    acc = _access(since)
    act = ActionLog.objects.filter(action='login_fail')
    if since:
        act = act.filter(timestamp__gte=since)

    totals = acc.aggregate(
        probes=Count('id', filter=Q(probe=True)),
        bad_keys=Count('id', filter=_API_401),
        forbidden=Count('id', filter=Q(status_code=403)),
        rate_limited=Count('id', filter=Q(status_code=429)),
        not_found=Count('id', filter=Q(status_code=404)),
        scanners=Count('id', filter=Q(bot_category='scanner')),
    )
    login_fails = act.count()

    series = _series(
        acc.filter(Q(probe=True) | Q(status_code__in=[401, 429])), gran,
        probes=Count('id', filter=Q(probe=True)),
        bad_keys=Count('id', filter=_API_401),
        rate_limited=Count('id', filter=Q(status_code=429)),
    )
    fail_buckets = {r['t']: r['n'] for r in _series(act, gran, n=Count('id'))}
    for s in series:
        s['login_fails'] = fail_buckets.pop(s['t'], 0)
    for t, n in fail_buckets.items():
        series.append({'t': t, 'probes': 0, 'bad_keys': 0, 'rate_limited': 0, 'login_fails': n})
    series.sort(key=lambda s: s['t'])

    suspicious = Q(probe=True) | Q(status_code__in=[401, 403, 429]) | Q(bot_category='scanner')
    by_ip = {
        r['ip_address']: r for r in
        acc.filter(suspicious).exclude(ip_address__isnull=True).values('ip_address')
        .annotate(probes=Count('id', filter=Q(probe=True)), bad_keys=Count('id', filter=_API_401),
                  forbidden=Count('id', filter=Q(status_code=403)),
                  rate_limited=Count('id', filter=Q(status_code=429)),
                  last_seen=Max('timestamp'), ua=Max('user_agent'), name=Max('client_name'))
        .order_by('-probes')[:300]
    }
    for ip, n, last in (act.exclude(ip_address__isnull=True).values('ip_address')
                        .annotate(n=Count('id'), last=Max('timestamp'))
                        .values_list('ip_address', 'n', 'last')[:300]):
        row = by_ip.setdefault(ip, {'ip_address': ip, 'probes': 0, 'bad_keys': 0, 'forbidden': 0,
                                    'rate_limited': 0, 'last_seen': last, 'ua': '', 'name': ''})
        row['login_fails'] = n
        if last and (not row['last_seen'] or last > row['last_seen']):
            row['last_seen'] = last
    offenders = []
    for row in by_ip.values():
        row.setdefault('login_fails', 0)
        row['score'] = (3 * row['probes'] + 3 * row['login_fails'] + 2 * row['rate_limited']
                        + row['bad_keys'] + row['forbidden'])
        offenders.append(row)
    offenders.sort(key=lambda r: -r['score'])
    offenders = offenders[:30]
    for row in offenders:
        code, name = geoip_utils.country_for_ip(row['ip_address'])
        row['country'] = code or ''
        row['country_name'] = name or ''
        row['ip'] = row.pop('ip_address')

    return {
        **totals,
        'login_fails': login_fails,
        'offender_ips': len(by_ip),
        'series': series,
        'offenders': offenders,
        'probed_paths': list(acc.filter(probe=True).values('path').annotate(count=Count('id'))
                             .order_by('-count')[:20]),
        'recent_probes': list(acc.filter(probe=True).order_by('-timestamp')[:25]
                              .values('timestamp', 'ip_address', 'path', 'status_code', 'client_name')),
        'recent_login_fails': list(act.order_by('-timestamp')[:25]
                                   .values('timestamp', 'ip_address', 'description')),
    }


# ── Performance ──────────────────────────────────────────────────────────────

_SLOW_SQL = """
    SELECT route, method, COUNT(*) AS n, AVG(response_ms) AS avg_ms,
           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY response_ms) AS p50,
           PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY response_ms) AS p95,
           MAX(response_ms) AS max_ms,
           COUNT(*) FILTER (WHERE status_code >= 500) AS errors,
           COUNT(*) FILTER (WHERE status_code >= 400 AND status_code < 500) AS client_errors
    FROM tracker_accesslog
    WHERE route <> '' AND response_ms IS NOT NULL {since}
    GROUP BY route, method
    HAVING COUNT(*) >= %s
    ORDER BY p95 DESC
    LIMIT 200
"""


def _route_stats(since, min_count=5):
    """Per (route, method) latency and error counts, slowest p95 first."""
    if connection.vendor == 'postgresql':
        params = []
        where = ''
        if since:
            where = 'AND timestamp >= %s'
            params.append(since)
        params.append(min_count)
        with connection.cursor() as cur:
            cur.execute(_SLOW_SQL.format(since=where), params)
            cols = [c[0] for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    else:
        # No PERCENTILE_CONT outside PostgreSQL: work from the newest rows.
        groups = {}
        for route, method, ms, status in (_access(since).exclude(route='').exclude(response_ms=None)
                                          .order_by('-timestamp')
                                          .values_list('route', 'method', 'response_ms', 'status_code')[:50000]):
            groups.setdefault((route, method), []).append((ms, status or 0))
        rows = []
        for (route, method), vals in groups.items():
            if len(vals) < min_count:
                continue
            ms = sorted(v[0] for v in vals)
            rows.append({'route': route, 'method': method, 'n': len(ms), 'avg_ms': sum(ms) / len(ms),
                         'p50': ms[len(ms) // 2], 'p95': ms[min(len(ms) - 1, int(len(ms) * 0.95))],
                         'max_ms': ms[-1], 'errors': sum(1 for v in vals if v[1] >= 500),
                         'client_errors': sum(1 for v in vals if 400 <= v[1] < 500)})
        rows.sort(key=lambda r: -r['p95'])
    for r in rows:
        for k in ('avg_ms', 'p50', 'p95'):
            r[k] = round(float(r[k] or 0))
        r['error_rate'] = round(100 * r['errors'] / r['n'], 1) if r['n'] else 0
    return rows


def _build_performance(request, rng, since, gran):
    acc = _access(since)
    routes = _route_stats(since)
    series = _series(acc.exclude(response_ms=None), gran, avg_ms=Avg('response_ms'),
                     errors=Count('id', filter=Q(status_code__gte=500)))
    for s in series:
        s['avg_ms'] = round(s['avg_ms'] or 0)

    browsers, oses = {}, {}
    for ua, n in (acc.filter(client_kind='browser').values('user_agent').annotate(n=Count('id'))
                  .order_by('-n').values_list('user_agent', 'n')[:2000]):
        b, o = cc.browser_family(ua), cc.os_family(ua)
        browsers[b] = browsers.get(b, 0) + n
        oses[o] = oses.get(o, 0) + n

    def ranked(d):
        return sorted(({'label': k, 'count': v} for k, v in d.items()), key=lambda x: -x['count'])

    return {
        'requests': acc.count(),
        'avg_ms': round(acc.aggregate(a=Avg('response_ms'))['a'] or 0),
        'server_errors': acc.filter(status_code__gte=500).count(),
        'series': series,
        'slow_routes': routes[:20],
        'error_routes': sorted((r for r in routes if r['errors']), key=lambda r: -r['errors'])[:15],
        'slowest_requests': list(acc.exclude(response_ms=None).order_by('-response_ms')[:15]
                                 .values('timestamp', 'method', 'path', 'status_code', 'response_ms',
                                         'client_name')),
        'clients': [{'label': k or 'unclassified', 'count': n} for k, n in
                    acc.values('client_kind').annotate(n=Count('id')).order_by('-n')
                    .values_list('client_kind', 'n')],
        'browsers': ranked(browsers),
        'oses': ranked(oses),
        'app_versions': list(acc.filter(client_kind='app').exclude(app_version='')
                             .values('app_version')
                             .annotate(requests=Count('id'), users=Count('user', distinct=True),
                                       last_seen=Max('timestamp'))
                             .order_by('-app_version')[:20]),
    }


admin_bots_api = _cached_view('bots', _build_bots)
admin_traffic_api = _cached_view('traffic', _build_traffic)
admin_uploads_api = _cached_view('uploads', _build_uploads)
admin_security_api = _cached_view('security', _build_security)
admin_performance_api = _cached_view('performance', _build_performance)
