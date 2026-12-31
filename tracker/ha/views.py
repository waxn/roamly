"""HTTP side of active-passive HA.

``/api/ha/*`` is the node-to-node API: HMAC-signed with HA_SYNC_SECRET (see
auth.py), CSRF-exempt, and let through the read-only middleware. Every body in
both directions is end-to-end encrypted (crypto.py), so it may cross a
Cloudflare tunnel hostname or any other path without exposing anything.

``/api/site/ha/*`` is the admin panel's HA tab: status, settings, actions.
"""

import json
import logging
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import alerts, cloudflare, config, health, sync
from .auth import request_context, response_context, verify_reason

logger = logging.getLogger(__name__)


class _Plain:
    """What a node-to-node view returns: the plaintext the wrapper encrypts.
    ``gz`` tells the receiver to gunzip it after decrypting."""

    def __init__(self, source, gz):
        self.source = source
        self.gz = gz


def _json(obj):
    return _Plain(sync.gzip_bytes(obj), gz=True)


def _stream(fileobj):
    return _Plain(fileobj, gz=False)


def _encrypted(plain, sig):
    from .config import sync_secret
    from .crypto import encrypt_iter

    src = plain.source

    def body():
        try:
            yield from encrypt_iter(sync_secret(), response_context(sig), src)
        finally:
            if hasattr(src, 'close'):
                src.close()

    resp = StreamingHttpResponse(body(), content_type='application/octet-stream')
    resp['X-Roamly-HA-Enc'] = '1'
    resp['X-Roamly-HA-Gzip'] = '1' if plain.gz else '0'
    resp['Cache-Control'] = 'no-store'
    return resp


def _signed(view):
    """Signature check, then the request body decrypted into ``request.ha_body``
    and the view's answer encrypted (crypto.py). Errors go back as plain JSON
    with no data in them."""
    def wrapped(request, *args, **kwargs):
        from .config import sync_secret
        from .crypto import DecryptError, decrypt_bytes
        if not config.enabled():
            return JsonResponse({'error': 'HA is not enabled on this node'}, status=404)
        reason = verify_reason(request)
        if reason:
            _note_refused(request, reason)
            return JsonResponse({'error': 'bad signature' if reason != 'skew' else 'clock skew'}, status=403)
        _note_peer_seen()
        ts = request.headers.get('X-Roamly-HA-Ts') or ''
        sig = request.headers.get('X-Roamly-HA-Sig') or ''
        request.ha_body = b''
        if request.body:
            try:
                request.ha_body = decrypt_bytes(
                    sync_secret(), request_context(ts, request.method, request.get_full_path()), request.body)
            except DecryptError:
                return JsonResponse({'error': 'body could not be decrypted'}, status=400)
        try:
            out = view(request, *args, **kwargs)
        except sync.SyncError as e:
            return JsonResponse({'error': str(e)}, status=409)
        if isinstance(out, _Plain):
            return _encrypted(out, sig)
        return out
    wrapped.__name__ = view.__name__
    wrapped.__doc__ = view.__doc__
    return csrf_exempt(wrapped)


_BAD_SIG_WINDOW_S = 600
_BAD_SIG_ALERT_AT = 10


def _note_refused(request, reason):
    """Count refused node-to-node requests; alert when they look like an attack
    or like two clocks that drifted apart. Never raises."""
    from django.core.cache import cache
    from . import alerts
    try:
        if reason == 'skew':
            alerts.event(
                "The other node's clock is off",
                "A correctly signed request from the other node was refused because the two servers' "
                "clocks differ by more than five minutes. Sync and failover stop working until they "
                "agree. Make sure both servers keep time automatically (timedatectl set-ntp true).",
                key='clock', cooldown=timedelta(hours=6))
            return
        if reason != 'bad':
            return
        if not (request.headers.get('X-Roamly-HA-Sig') and request.headers.get('X-Roamly-HA-Ts')):
            return   # no signature at all: a scanner, not someone trying to forge one
        key = 'ha_bad_sig_count'
        cache.add(key, 0, _BAD_SIG_WINDOW_S)
        n = cache.incr(key)
        if n == _BAD_SIG_ALERT_AT:
            ip = request.META.get('REMOTE_ADDR', '?')
            alerts.event(
                'Forged requests to the backup-server API',
                f"{n} requests with an invalid signature reached /api/ha/ in the last ten minutes "
                f"(latest {request.method} {request.path} from {ip}; behind a proxy that is the proxy). "
                "They were all refused and nothing was read or changed. If you did not just change "
                "HA_SYNC_SECRET on one server, someone is probing this server.",
                key='badsig', cooldown=timedelta(hours=6))
    except Exception:
        logger.exception('HA: could not record a refused request')


def _note_peer_seen():
    """(Primary.) Remember when the backup last made a signed request here: the
    watchdog alerts when it goes quiet (scheduler.watchdogs)."""
    from django.core.cache import cache
    from django.utils import timezone
    if config.role() != config.PRIMARY:
        return
    try:
        if cache.add('ha_peer_seen_throttle', 1, 60):
            from ..models import HANodeConfig
            HANodeConfig.objects.filter(pk=1).update(last_peer_seen_at=timezone.now())
    except Exception:
        logger.exception('HA: could not record the peer as seen')


def _int(request, name, default=0):
    try:
        return int(request.GET.get(name, default))
    except (TypeError, ValueError):
        return default


# ── node-to-node ──────────────────────────────────────────────────────────────

@require_GET
@_signed
def ping(request):
    from roamly import __version__
    return _json(health.ping_payload(__version__))


@require_GET
@_signed
def manifest(request):
    if request.GET.get('tables') == '0':
        from ..map_precompute import _cutoff_id
        return _json({'schema': sync.schema_version(), 'location_cutoff': _cutoff_id()})
    return _json(sync.manifest())


@require_GET
@_signed
def table(request, name):
    return _stream(sync.dump_table(name))


@require_GET
@_signed
def locations(request):
    f = sync.dump_locations(_int(request, 'after'), _int(request, 'upto'),
                            min(_int(request, 'limit', sync.LOCATION_BATCH), sync.BUCKET_IDS))
    return _stream(f)


@require_GET
@_signed
def location_buckets(request):
    return _json({'buckets': sync.location_buckets(_int(request, 'upto'))})


@require_POST
@_signed
def control(request):
    if config.role() != config.STANDBY:
        return JsonResponse({'error': 'not a standby'}, status=409)
    try:
        body = json.loads(request.ha_body or b'{}')
        action = body.get('action') if isinstance(body, dict) else None
    except ValueError:
        action = None
    return _json(health.control(action))


@require_GET
@_signed
def media_manifest(request):
    from . import media
    if config.role() != config.PRIMARY:
        return JsonResponse({'error': 'not the primary'}, status=409)
    return _json({'files': media.scan()})


@require_POST
@_signed
def media_file(request):
    from . import media
    if config.role() != config.PRIMARY:
        return JsonResponse({'error': 'not the primary'}, status=409)
    try:
        body = json.loads(request.ha_body or b'{}')
        rel = body.get('p') if isinstance(body, dict) else None
    except ValueError:
        rel = None
    if not isinstance(rel, str):
        return JsonResponse({'error': 'no path'}, status=400)
    try:
        return _stream(media.open_for_peer(rel))
    except media.MediaError as e:
        return JsonResponse({'error': str(e)}, status=404)


@require_GET
@_signed
def outage(request):
    if config.role() != config.STANDBY:
        return JsonResponse({'error': 'not a standby'}, status=409)
    return _json({'points': sync.export_outage(_int(request, 'after'))})


# ── pairing (public, one-time) ────────────────────────────────────────────────

_PAIR_LIMIT = 10          # wrong attempts per address per hour


@csrf_exempt
@require_POST
def pair(request):
    """The setup script collects the sealed settings bundle here, once, by the
    lookup id derived from its one-time code (pairing.py). Answers 404 for
    anything else, and 429 after too many wrong tries from one address."""
    from django.core.cache import cache
    from ..net_utils import client_ip
    from . import pairing
    if config.role() != config.PRIMARY:
        return JsonResponse({'error': 'not found'}, status=404)
    ip = client_ip(request)
    key = f'ha_pair_fail:{ip}'
    if (cache.get(key) or 0) >= _PAIR_LIMIT:
        return JsonResponse({'error': 'too many attempts'}, status=429)
    try:
        body = json.loads(request.body or b'{}')
        lookup = str(body.get('id') or '') if isinstance(body, dict) else ''
    except ValueError:
        lookup = ''
    blob = pairing.redeem(lookup, ip=ip) if lookup else None
    if blob is None:
        cache.add(key, 0, 3600)
        try:
            cache.incr(key)
        except ValueError:
            pass
        return JsonResponse({'error': 'not found'}, status=404)
    import base64
    return JsonResponse({'blob': base64.b64encode(blob).decode()}, headers={'Cache-Control': 'no-store'})


@require_GET
def setup_script(request):
    """The setup script, with this server's version and address filled in. Not
    secret: the one-time code is what unlocks anything."""
    from . import pairing
    if config.role() != config.PRIMARY:
        return HttpResponse('Not found', status=404, content_type='text/plain')
    main = request.build_absolute_uri('/').rstrip('/')
    try:
        text = pairing.setup_script(main)
    except OSError:
        return HttpResponse('Not found', status=404, content_type='text/plain')
    return HttpResponse(text, content_type='text/x-shellscript; charset=utf-8',
                        headers={'Cache-Control': 'no-store'})


# ── admin panel ───────────────────────────────────────────────────────────────

_CONFIG_FIELDS = ('peer_url', 'primary_check_url', 'primary_tunnel_target', 'standby_tunnel_target',
                  'auto_failover', 'auto_failback', 'failover_checks', 'failover_mode', 'media_sync')


def _admin_guard(request):
    from ..views import _require_admin
    return _require_admin(request)


def _iso(dt):
    return dt.isoformat() if dt else None


def _pairing_status(session):
    from . import pairing
    if config.role() not in (config.PRIMARY, config.OFF):
        return None
    env = pairing.env_check()
    return {
        'problem': pairing.secret_problem(),
        'env': env,
        # Only while it is needed: once a good secret arrived, showing another
        # one would invite replacing it.
        'suggested_secret': '' if env['secret'] == 'ok' else pairing.suggested_secret(session),
        'open': pairing.status(),
    }


def status_payload(session):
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
        'alerts': {
            'email_ready': alerts.email_ready(),
            'recipients': alerts.recipients(),
            'open': alerts.open_alerts(),
        },
        'peer_info': cfg.peer_info,
        'last_tick_at': _iso(cfg.last_tick_at),
        'last_peer_seen_at': _iso(cfg.last_peer_seen_at),
        'last_media_sync_at': _iso(cfg.last_media_sync_at),
        'media_stats': cfg.media_stats,
        'pairing': _pairing_status(session),
        'connector': {
            'alive': health.connector_alive(cfg),
            'seen_at': _iso(cfg.connector_seen_at),
            'state': cfg.connector_state,
            'test_until': _iso(cfg.connector_test_until),
        },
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
        if 'failover_mode' in data:
            mode = str(data['failover_mode'] or '')
            if mode not in (config.DNS, config.CONNECTOR):
                return JsonResponse({'error': 'Failover method must be "dns" or "connector".'}, status=400)
            update['failover_mode'] = mode
        for f in ('auto_failover', 'auto_failback', 'media_sync'):
            if f in data:
                update[f] = bool(data[f])
        cfg_before = HANodeConfig.load()
        if update.get('media_sync') and not cfg_before.media_sync:
            from . import media
            media.accept_mass_delete()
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
    return JsonResponse(status_payload(request.session))


def _background(name, fn, *args, notify=False):
    from ..scheduler_utils import db_thread

    def run():
        try:
            result = fn(*args)
            health.log_event(f"{name} finished" + (f": {result}" if result not in (None, True) else ''))
            if notify:
                alerts.event(f"{name} finished", f"{name} on this server finished"
                             + (f" ({result})." if result not in (None, True) else '.'))
        except Exception as e:
            logger.exception("HA %s failed", name)
            health.log_event(f"{name} failed: {e}", error=True)
            if notify:
                alerts.event(f"{name} failed", f"{name} on this server failed: {e}")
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
    if r == config.PRIMARY and action in ('pair', 'pair_cancel'):
        return _pair_action(request, action, body if isinstance(body, dict) else {})
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()

    if action == 'test_alert':
        ok, message = alerts.send_test()
        return JsonResponse({'ok': ok, **({'result': {'email': message}} if ok else {'error': message})},
                            status=200 if ok else 409)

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
            _background('Bootstrap', sync.bootstrap, notify=True)
            return JsonResponse({'ok': True, 'started': True})
        if action == 'sync':
            if cfg.state != config.NORMAL or not cfg.last_bootstrap_at:
                return JsonResponse({'error': 'Bootstrap first, and only while following.'}, status=409)
            _background('Sync', lambda: (sync.sync_tables(), sync.sync_locations()))
            return JsonResponse({'ok': True, 'started': True})
        if action == 'test_connector':
            from datetime import timedelta as _td
            from django.utils import timezone
            if cfg.failover_mode != config.CONNECTOR:
                return JsonResponse({'error': 'Only for the tunnel-connector failover method.'}, status=409)
            if not health.connector_alive(cfg):
                return JsonResponse({'error': 'The ha-connector container is not running on this server.'},
                                    status=409)
            HANodeConfig.objects.filter(pk=1).update(connector_test_until=timezone.now() + _td(seconds=90))
            health.log_event('Connector test: running the main tunnel\'s connector here for 90 seconds')
            return JsonResponse({'ok': True, 'result': {
                'connector': 'Started for 90 seconds. Watch the status above for connections and routes.'}})
        if action == 'promote':
            ok = health.promote('manual', manual=True)
            return JsonResponse({'ok': ok, **({} if ok else {'error': cfg.last_error or 'Promotion failed'})},
                                status=200 if ok else 409)
    if r == config.PRIMARY:
        if action == 'check_dns':
            health.primary_tick(cfg)
            return JsonResponse({'ok': True})
        if action == 'failback' and cfg.failover_mode == config.CONNECTOR:
            try:
                peer_state = health.ping(cfg.peer_url).get('state') if cfg.peer_url else None
            except sync.SyncError as e:
                return JsonResponse({'error': f'Cannot reach the backup server: {e}'}, status=409)
            if peer_state not in (config.ACTIVE, config.DRAINING):
                return JsonResponse({'error': 'The backup server is not live: nothing to take back.'},
                                    status=409)
            _background('Failback', health.failback, True)
            return JsonResponse({'ok': True, 'started': True})
        if action == 'failback':
            if cfg.state != config.FENCED:
                return JsonResponse({'error': 'This node is not fenced: nothing to fail back from.'},
                                    status=409)
            _background('Failback', health.failback, True)
            return JsonResponse({'ok': True, 'started': True})
    return JsonResponse({'error': f'Unknown action for a {r}: {action!r}'}, status=400)


def _pair_action(request, action, body):
    from . import pairing
    if action == 'pair_cancel':
        pairing.cancel()
        health.log_event('Backup-server setup command cancelled')
        return JsonResponse({'ok': True})
    form = body.get('form') if isinstance(body.get('form'), dict) else {}
    try:
        code, warnings = pairing.create(form, by=request.user.username)
    except pairing.PairingError as e:
        return JsonResponse({'error': str(e)}, status=400)
    # The address the backup is to reach this server by (validated by create).
    main = pairing._origin(form.get('main_url'), 'main')
    try:
        from ..views import _log_action
        _log_action(request, 'ha_pair_create')
    except Exception:
        pass
    return JsonResponse({
        'ok': True,
        'command': f"curl -fsSL {main}/ha/setup.sh | sudo bash -s -- {main} {code}",
        'expires_minutes': int(pairing.TTL.total_seconds() // 60),
        'warnings': warnings,
    }, headers={'Cache-Control': 'no-store'})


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
