"""HTTP side of active-passive HA.

``/api/ha/*`` is the node-to-node API: HMAC-signed with HA_SYNC_SECRET (see
auth.py), CSRF-exempt, and let through the read-only middleware. It is meant to
be reached over the private network (Tailscale); the one public use is the
standby's second health-check path, ``primary.<domain>/api/ha/ping/``.

``/api/site/ha/*`` is the admin panel's HA tab: status, settings, actions.
"""

import json
import logging

from django.contrib.auth.decorators import login_required
from django.http import FileResponse, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import cloudflare, config, health, sync
from .auth import verify

logger = logging.getLogger(__name__)


def _signed(view):
    def wrapped(request, *args, **kwargs):
        if not config.enabled():
            return JsonResponse({'error': 'HA is not enabled on this node'}, status=404)
        if not verify(request):
            return JsonResponse({'error': 'bad signature'}, status=403)
        try:
            return view(request, *args, **kwargs)
        except sync.SyncError as e:
            return JsonResponse({'error': str(e)}, status=409)
    wrapped.__name__ = view.__name__
    wrapped.__doc__ = view.__doc__
    return csrf_exempt(wrapped)


def _int(request, name, default=0):
    try:
        return int(request.GET.get(name, default))
    except (TypeError, ValueError):
        return default


def _gzip_file_response(f, name):
    resp = FileResponse(f, content_type='application/gzip', filename=name)
    # Already gzipped: no Content-Encoding, so neither GZipMiddleware nor the
    # client's HTTP stack touches it.
    return resp


# ── node-to-node ──────────────────────────────────────────────────────────────

@require_GET
@_signed
def ping(request):
    from roamly import __version__
    return JsonResponse({'ok': True, 'role': config.role(), 'state': config.current_state(),
                         'version': __version__})


@require_GET
@_signed
def manifest(request):
    if request.GET.get('tables') == '0':
        from ..map_precompute import _cutoff_id
        return JsonResponse({'schema': sync.schema_version(), 'location_cutoff': _cutoff_id()})
    return JsonResponse(sync.manifest())


@require_GET
@_signed
def table(request, name):
    return _gzip_file_response(sync.dump_table(name), f'{name}.copy.gz')


@require_GET
@_signed
def locations(request):
    f = sync.dump_locations(_int(request, 'after'), _int(request, 'upto'),
                            min(_int(request, 'limit', sync.LOCATION_BATCH), sync.BUCKET_IDS))
    return _gzip_file_response(f, 'locations.copy.gz')


@require_GET
@_signed
def location_buckets(request):
    return JsonResponse({'buckets': sync.location_buckets(_int(request, 'upto'))})


@require_POST
@_signed
def control(request):
    if config.role() != config.STANDBY:
        return JsonResponse({'error': 'not a standby'}, status=409)
    try:
        body = json.loads(request.body or b'{}')
        action = body.get('action') if isinstance(body, dict) else None
    except ValueError:
        action = None
    return JsonResponse(health.control(action))


@require_GET
@_signed
def outage(request):
    if config.role() != config.STANDBY:
        return JsonResponse({'error': 'not a standby'}, status=409)
    return JsonResponse({'points': sync.export_outage(_int(request, 'after'))})


# ── admin panel ───────────────────────────────────────────────────────────────

_CONFIG_FIELDS = ('peer_url', 'primary_check_url', 'primary_tunnel_target', 'standby_tunnel_target',
                  'auto_failover', 'auto_failback', 'failover_checks')


def _admin_guard(request):
    from ..views import _require_admin
    return _require_admin(request)


def _iso(dt):
    return dt.isoformat() if dt else None


def status_payload():
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    return {
        'role': config.role(),
        'state': cfg.state,
        'read_only': config.read_only_reason(),
        'schedulers_enabled': config.schedulers_enabled(),
        'secrets': config.secrets_present(),
        'cloudflare_configured': cloudflare.configured(),
        'config': {f: getattr(cfg, f) for f in _CONFIG_FIELDS},
        'health': cfg.last_health,
        'consecutive_failures': cfg.consecutive_failures,
        'last_health_at': _iso(cfg.last_health_at),
        'last_sync_at': _iso(cfg.last_sync_at),
        'last_tables_sync_at': _iso(cfg.last_tables_sync_at),
        'last_bucket_check_at': _iso(cfg.last_bucket_check_at),
        'last_bootstrap_at': _iso(cfg.last_bootstrap_at),
        'last_location_id': cfg.last_location_id,
        'promoted_at': _iso(cfg.promoted_at),
        'last_dns_check_at': _iso(cfg.last_dns_check_at),
        'last_dns_target': cfg.last_dns_target,
        'last_failback_at': _iso(cfg.last_failback_at),
        'last_error': cfg.last_error,
        'last_error_at': _iso(cfg.last_error_at),
        'events': (cfg.events or [])[:20],
    }


@login_required
def admin_status(request):
    """GET: the HA tab's status. POST: save its settings."""
    denied = _admin_guard(request)
    if denied:
        return denied
    if request.method == 'POST':
        from ..models import HANodeConfig
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
        update = {}
        for f in ('peer_url', 'primary_check_url'):
            if f in data:
                v = str(data[f] or '').strip().rstrip('/')
                if v and not v.startswith(('http://', 'https://')):
                    return JsonResponse({'error': f'{f.replace("_", " ")} must start with http:// or https://'},
                                        status=400)
                update[f] = v[:300]
        for f in ('primary_tunnel_target', 'standby_tunnel_target'):
            if f in data:
                update[f] = str(data[f] or '').strip().rstrip('.').lower()[:300]
        for f in ('auto_failover', 'auto_failback'):
            if f in data:
                update[f] = bool(data[f])
        if 'failover_checks' in data:
            try:
                update['failover_checks'] = max(2, min(30, int(data['failover_checks'])))
            except (TypeError, ValueError):
                return JsonResponse({'error': 'Failover checks must be a number'}, status=400)
        HANodeConfig.load()
        HANodeConfig.objects.filter(pk=1).update(**update)
        try:
            from ..views import _log_action
            _log_action(request, 'ha_config_save')
        except Exception:
            pass
    return JsonResponse(status_payload())


def _background(name, fn, *args):
    from ..scheduler_utils import db_thread

    def run():
        try:
            result = fn(*args)
            health.log_event(f"{name} finished" + (f": {result}" if result not in (None, True) else ''))
        except Exception as e:
            logger.exception("HA %s failed", name)
            health.log_event(f"{name} failed: {e}", error=True)
    db_thread(run).start()


@login_required
@require_POST
def admin_action(request):
    denied = _admin_guard(request)
    if denied:
        return denied
    try:
        body = json.loads(request.body or b'{}')
        action = body.get('action') if isinstance(body, dict) else None
    except ValueError:
        action = None
    r = config.role()
    if r == config.OFF:
        return JsonResponse({'error': 'HA is off on this node: set ROAMLY_HA_ROLE first.'}, status=409)
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()

    if action == 'test':
        result = {}
        if r == config.STANDBY:
            result['primary'] = health.check_primary(cfg)
        else:
            try:
                info = health.ping(cfg.peer_url) if cfg.peer_url else None
                result['standby'] = (f"ok ({info.get('role')}, {info.get('state')}, v{info.get('version')})"
                                     if info else 'not configured')
            except sync.SyncError as e:
                result['standby'] = str(e)
        try:
            result['dns'] = cloudflare.current_target() if cloudflare.configured() else 'not configured'
        except cloudflare.CloudflareError as e:
            result['dns'] = str(e)
        return JsonResponse({'ok': True, 'result': result})

    if r == config.STANDBY:
        if action == 'bootstrap':
            if cfg.state != config.NORMAL:
                return JsonResponse({'error': 'Only while following the primary.'}, status=409)
            _background('Bootstrap', sync.bootstrap)
            return JsonResponse({'ok': True, 'started': True})
        if action == 'sync':
            if cfg.state != config.NORMAL or not cfg.last_bootstrap_at:
                return JsonResponse({'error': 'Bootstrap first, and only while following.'}, status=409)
            _background('Sync', lambda: (sync.sync_tables(), sync.sync_locations()))
            return JsonResponse({'ok': True, 'started': True})
        if action == 'promote':
            ok = health.promote('manual', manual=True)
            return JsonResponse({'ok': ok, **({} if ok else {'error': cfg.last_error or 'Promotion failed'})},
                                status=200 if ok else 409)
    if r == config.PRIMARY:
        if action == 'check_dns':
            health.primary_tick(cfg)
            return JsonResponse({'ok': True})
        if action == 'failback':
            if cfg.state != config.FENCED:
                return JsonResponse({'error': 'This node is not fenced: nothing to fail back from.'},
                                    status=409)
            _background('Failback', health.failback, True)
            return JsonResponse({'ok': True, 'started': True})
    return JsonResponse({'error': f'Unknown action for a {r}: {action!r}'}, status=400)


def read_only_response(request, reason):
    """503 for a write this node won't take right now."""
    msg = {
        'standby': 'This is the read-only backup server.',
        'active': 'The backup server is live and only accepts location uploads right now.',
        'fenced': 'This server is read-only while the backup server is live.',
    }.get(reason, 'Read-only right now.')
    if request.path.startswith('/api/'):
        return JsonResponse({'error': msg, 'read_only': reason}, status=503,
                            headers={'Retry-After': '120'})
    return HttpResponse(f"<!DOCTYPE html><title>Read-only</title><p>{msg} Try again later.</p>",
                        status=503, headers={'Retry-After': '120'})
