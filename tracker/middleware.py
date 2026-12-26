import time
from django.utils import timezone

# Paths we never want to log (static assets, tile API, health checks).
# /robots.txt and /sitemap.xml are logged: crawlers fetch them first, and the
# admin panel's Bots tab is how an admin sees who is crawling.
_LOG_SKIP_PREFIXES = (
    '/static/', '/media/', '/favicon', '/sw.js',
    # Polled every 30s by the container healthcheck — pure noise in the
    # access log, and it would dominate the admin panel's top-paths.
    '/healthz/',
    '/api/tiles/',
)


def _get_client_ip(request):
    # The trusted-proxy rule every rate limit uses. The first X-Forwarded-For
    # entry is whatever the client sent, so access and error logs recorded a
    # forgeable address.
    from .net_utils import client_ip
    return client_ip(request)


class RequestLoggingMiddleware:
    """Log every non-static HTTP request to AccessLog for the admin panel.

    The row is handed to a shared batched background writer (single reused
    connection) so the request is never blocked on the DB write. Must sit AFTER
    ApiKeyAuthMiddleware so request.user is resolved (session or Bearer key).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        if any(path.startswith(p) for p in _LOG_SKIP_PREFIXES):
            return self.get_response(request)

        # Size as sent: GzipRequestMiddleware (earlier in the chain) has already
        # inflated a gzip body and rewritten CONTENT_LENGTH, so it leaves the
        # wire size behind for us.
        wire = getattr(request, '_gzip_wire_bytes', None)
        body_meta = (wire, 'gzip') if wire is not None else (request.META.get('CONTENT_LENGTH'), '')
        t0 = time.monotonic()
        response = self.get_response(request)
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        now = timezone.now()
        endpoint = _UPLOAD_ENDPOINTS.get(path)
        if endpoint:
            try:
                _log_upload(request, endpoint, response.status_code, elapsed_ms, now, body_meta)
            except Exception:
                pass
        try:
            from .log_writer import enqueue_access
            enqueue_access(
                ip_address=_get_client_ip(request),
                user_id=request.user.id if request.user.is_authenticated else None,
                path=path[:500],
                method=request.method,
                user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
                status_code=response.status_code,
                response_ms=elapsed_ms,
                timestamp=now,
                **_safe_classify(request, path),
            )
        except Exception:
            pass
        return response


# Point upload endpoints, each logged as an UploadBatch as well.
_UPLOAD_ENDPOINTS = {
    '/api/push/': 'push',
    '/api/push/batch/': 'batch',
    '/api/hw/upload/': 'hw',
    '/api/cells/push/': 'cells',
}


def _log_upload(request, endpoint, status, elapsed_ms, now, body_meta):
    """Queue the UploadBatch row for one upload request.

    The view leaves its counts on ``request._upload_stats`` (views._note_upload);
    an early exit (bad key, bad JSON, a 503) leaves none, and is logged with the
    status alone so failed uploads show up next to the good ones.
    """
    from . import client_classify as cc
    from .log_writer import enqueue_upload
    stats = dict(getattr(request, '_upload_stats', None) or {})
    if not stats and endpoint == 'push' and status == 400:
        stats = {'submitted': 1, 'rejected': 1}   # the one point could never be stored
    user_id = stats.pop('user_id', None)
    if user_id is None and request.user.is_authenticated:
        user_id = request.user.id
    length, encoding = body_meta
    try:
        size = int(length) if length else None
    except (TypeError, ValueError):
        size = None
    meta = request.META
    _, name, _ = cc.classify_client(meta.get('HTTP_USER_AGENT', ''), meta.get('HTTP_X_ROAMLY_CLIENT', ''),
                                    request.path_info)
    enqueue_upload(
        user_id=user_id,
        endpoint=endpoint,
        devices=(stats.get('devices') or '')[:200],
        submitted=stats.get('submitted') or 0,
        stored=stats.get('stored'),
        duplicates=stats.get('duplicates'),
        rejected=stats.get('rejected') or 0,
        oldest_point=stats.get('oldest'),
        newest_point=stats.get('newest'),
        status_code=status,
        response_ms=elapsed_ms,
        bytes=size if size is not None and 0 <= size < 2 ** 31 else None,
        gzip='gzip' in (encoding or '').lower(),
        client_name=(name or 'Browser')[:60],
        app_version=meta.get('HTTP_X_ROAMLY_VERSION', '').strip()[:20],
        ip_address=_get_client_ip(request),
        timestamp=now,
    )


def _safe_classify(request, path):
    # A classification bug must cost the extra columns, not the whole row.
    try:
        return _classify(request, path)
    except Exception:
        return {}


def _classify(request, path):
    """The AccessLog columns client_classify fills in for one request."""
    from . import client_classify as cc
    meta = request.META
    ua = meta.get('HTTP_USER_AGENT', '')
    kind, name, bot_category = cc.classify_client(ua, meta.get('HTTP_X_ROAMLY_CLIENT', ''), path)
    match = getattr(request, 'resolver_match', None)
    utm = ''
    # Only utm_source is read from the query string, never the rest of it:
    # /api/push/ takes the API key as a query parameter.
    if 'utm_source' in request.GET:
        utm = request.GET.get('utm_source', '').strip()[:100]
    return {
        'client_kind': kind,
        'client_name': name[:60],
        'bot_category': bot_category,
        'referrer_domain': cc.referrer_domain(meta.get('HTTP_REFERER', ''), meta.get('HTTP_HOST', '')),
        'utm_source': utm,
        'route': ((match.route or '') if match else '')[:200],
        'app_version': meta.get('HTTP_X_ROAMLY_VERSION', '').strip()[:20],
        'probe': cc.is_probe(path),
    }


class ApiKeyAuthMiddleware:
    """
    Authenticate requests using a Bearer API key when no session is present.
    This allows the mobile app to use its stored API key even after the
    Django session has expired, without requiring re-login.
    Must be placed AFTER AuthenticationMiddleware in settings.MIDDLEWARE.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer '):
                key = auth_header[7:].strip()
                if key:
                    try:
                        from .models import APIKey
                        # user__is_active: deactivating an account in the
                        # Admin panel must also stop its phone and trackers;
                        # login checks is_active, a Bearer key used not to.
                        api_key = APIKey.objects.select_related('user').get(
                            key=key, is_active=True, user__is_active=True
                        )
                        # Stamp last_used at most once every 5 minutes.
                        #
                        # This ran on EVERY Bearer request: a phone pushing GPS
                        # every 30 seconds is ~2,900 UPDATEs a day per key,
                        # each a WAL write and a row lock on one hot row, plus
                        # the autovacuum churn that follows. last_used is a
                        # "when did we last see this key" display field — it
                        # does not need second precision.
                        from django.core.cache import cache
                        if cache.add(f'apikey_seen:{api_key.id}', 1, 300):
                            APIKey.objects.filter(pk=api_key.id).update(
                                last_used=timezone.now()
                            )
                        request.user = api_key.user
                        # Which key, for state that must outlive this request's
                        # throwaway session (journal_lock keys its unlock on it).
                        request.api_key_auth_id = api_key.id
                    except Exception:
                        pass

        return self.get_response(request)


class UserTimezoneMiddleware:
    """Activate the request user's local timezone, derived from their latest fix.

    Roamly stores timestamps as aware UTC instants but the user thinks in local
    time, so every *boundary* drawn over those instants — a picked date range, a
    daily bucket — should be a local one. Django reads the active zone in
    ``timezone.make_aware`` / ``localtime`` / ``localdate`` and in ``TruncDate``
    / ``TruncHour``, so activating it here is what makes the date-range filters
    across the location, stats, distance, diagnostics and transport endpoints
    mean local midnight rather than UTC midnight, without touching any of them.

    Must sit AFTER ApiKeyAuthMiddleware so request.user is resolved (session or
    Bearer key) — a mobile client authenticating by key gets the same treatment
    as a browser session.

    The zone is set explicitly on every request, anonymous ones included: it is
    thread-local and gunicorn reuses threads, so leaving a previous request's
    zone in place would apply one user's timezone to the next request served by
    that worker.

    Deliberately NOT applied to the admin monitoring aggregation, which pins UTC
    itself — see ``_admin_daily_series``.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated:
                from .tz_utils import timezone_for_user
                timezone.activate(timezone_for_user(user))
            else:
                timezone.deactivate()
        except Exception:
            timezone.deactivate()
        return self.get_response(request)


class SecurityHeadersMiddleware:
    """Content-Security-Policy and Permissions-Policy on every response.

    Not a package — the policy is short, static and better read inline than
    configured through a dependency.

    The app injects admin-supplied HTML verbatim (``{{ CUSTOM_JS_SNIPPET|safe }}``)
    into every template including the public ones, so it needs 'unsafe-inline'
    for scripts and styles by design; base.html alone is a 47KB inline <style>.
    That is fine, because the clauses doing the real work here are the ones an
    injected script cannot talk its way around: ``connect-src`` bounds where data
    can be sent, ``object-src 'none'`` kills plugin-based escapes, ``base-uri``
    stops a rewritten <base> retargeting every relative URL, and
    ``frame-ancestors`` prevents clickjacking.

    Report-only unless ``CSP_ENFORCE``, so an instance can watch its console
    before switching the policy on for real.
    """

    # Third parties the app genuinely talks to. Anything else is a bug or an
    # attack. basemaps.cartocdn.com / arcgisonline / mapbox are basemap tiles,
    # challenges.cloudflare.com is Turnstile. Note there is no CDN entry: since
    # MapLibre was vendored, the app loads no third-party script at all.
    _TILE_HOSTS = (
        'https://basemaps.cartocdn.com',
        'https://*.basemaps.cartocdn.com',
        'https://server.arcgisonline.com',
        'https://api.mapbox.com',
        # Optional basemaps from tracker/basemaps.py (Admin panel → Basemaps).
        # A user's own custom XYZ URL is not covered — that host goes in
        # CSP_EXTRA_HOSTS once the policy is enforced.
        'https://api.maptiler.com',
        'https://tile.thunderforest.com',
        'https://tiles.stadiamaps.com',
        'https://tile.openstreetmap.org',
        'https://tile.opentopomap.org',
        'https://*.tile-cyclosm.openstreetmap.fr',
        'https://tiles.openfreemap.org',
        'https://s3.amazonaws.com',
        'https://demotiles.maplibre.org',
    )
    _TURNSTILE = 'https://challenges.cloudflare.com'

    def __init__(self, get_response):
        self.get_response = get_response
        from django.conf import settings
        extra = ' '.join(getattr(settings, 'CSP_EXTRA_HOSTS', []) or [])
        tiles = ' '.join(self._TILE_HOSTS)
        self.policy = '; '.join([
            "default-src 'self'",
            # 'unsafe-eval' is required by MapLibre GL, which compiles style
            # expressions at runtime.
            f"script-src 'self' 'unsafe-inline' 'unsafe-eval' {self._TURNSTILE} {extra}".strip(),
            "style-src 'self' 'unsafe-inline'",
            f"img-src 'self' data: blob: {tiles} {extra}".strip(),
            "font-src 'self'",
            # blob: is MapLibre's web workers; the tile hosts are the raster
            # basemaps; the AI Ask provider is called server-side, never here.
            f"connect-src 'self' blob: {tiles} {self._TURNSTILE} {extra}".strip(),
            "worker-src 'self' blob:",
            "media-src 'self' blob:",
            # 'self' for the Atlas layout's panels, which iframe our own pages.
            f"frame-src 'self' {self._TURNSTILE}",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ])
        self.enforce = bool(getattr(settings, 'CSP_ENFORCE', False))
        self.header = ('Content-Security-Policy' if self.enforce
                       else 'Content-Security-Policy-Report-Only')

    def __call__(self, request):
        response = self.get_response(request)
        embed = request.GET.get('embed') == '1'
        # Never override a policy a view set for itself, and leave the Django
        # admin alone — it is a separate app with its own inline assets.
        if 'Content-Security-Policy' not in response and not request.path.startswith('/admin/'):
            # An Atlas panel frames our own page with ?embed=1. Allow exactly
            # that: our own origin, and only for responses asked for as embeds.
            response[self.header] = (self.policy.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
                                     if embed else self.policy)
        if embed:
            response['X-Frame-Options'] = 'SAMEORIGIN'
        response.setdefault('Permissions-Policy',
                            'geolocation=(self), camera=(), microphone=(), payment=()')
        response.setdefault('X-Content-Type-Options', 'nosniff')
        return response


class HAReadOnlyMiddleware:
    """Refuse writes on an HA node that must not take them right now.

    * standby, following the primary: read-only (map and stats viewable)
    * standby, active after a failover: point uploads only (/api/push/*)
    * primary, fenced (the public record points at the standby): read-only

    /api/push/ is checked for every method: OwnTracks-style GET pushes write too,
    and a following node would accept the point and then lose it on the next sync.

    Always allowed: safe methods, the signed node-to-node API (/api/ha/), the
    admin HA tab's own API, and logging in or out (sessions are local to each
    node and are not replicated, so everyone has to sign in again after a
    switch). With HA off this is a single string compare per request.
    """

    ALWAYS = ('/api/ha/', '/api/site/ha/', '/login/', '/logout/', '/totp/', '/verify/totp/')
    PUSH = ('/api/push/',)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        writes = (request.method not in ('GET', 'HEAD', 'OPTIONS', 'TRACE')
                  or request.path.startswith(self.PUSH))
        if writes:
            from .ha.config import read_only_reason
            reason = read_only_reason()
            if reason:
                path = request.path
                allowed = path.startswith(self.ALWAYS) or (reason == 'active' and path.startswith(self.PUSH))
                if not allowed:
                    from .ha.views import read_only_response
                    return read_only_response(request, reason)
        return self.get_response(request)


class GzipRequestMiddleware:
    """Accept gzip-compressed request bodies (``Content-Encoding: gzip``).

    The Android app compresses its batch uploads (points and cell samples) so
    each upload keeps the phone's cellular radio busy for less time. Django
    never decodes a request body itself, so this inflates it before any view
    reads it and hands the view a plain body, as if it had arrived uncompressed.

    Every ``/api/`` response carries ``X-Roamly-Request-Encoding: gzip`` so the
    app knows this server takes compressed uploads. The app only compresses
    after seeing it, which keeps an older server (whose views would read the
    gzip bytes as broken JSON and answer 400) from ever receiving one.

    A body that is not valid gzip answers 415, not 400: the app treats an HTTP
    400 with a JSON error as the server rejecting the points themselves and
    sets them aside, whereas 415 is retried. The inflated size is capped at
    ``DATA_UPLOAD_MAX_MEMORY_SIZE``, the same cap Django puts on a plain body,
    so a small compressed body cannot expand into an unbounded one (413).

    Placed near the top of ``MIDDLEWARE``, before anything that can read the
    body (CSRF reads ``request.POST`` on non-exempt views).
    """

    ADVERTISE_HEADER = 'X-Roamly-Request-Encoding'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        encoding = request.META.get('HTTP_CONTENT_ENCODING', '').strip().lower()
        if encoding == 'gzip':
            refused = self._inflate(request)
            if refused is not None:
                return self._advertise(request, refused)
        return self._advertise(request, self.get_response(request))

    def _advertise(self, request, response):
        if request.path.startswith('/api/'):
            response[self.ADVERTISE_HEADER] = 'gzip'
        return response

    @staticmethod
    def _inflate(request):
        import io
        import zlib
        from django.conf import settings
        from django.http import JsonResponse

        limit = getattr(settings, 'DATA_UPLOAD_MAX_MEMORY_SIZE', None) or 10 * 1024 * 1024
        raw = request.body
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)  # gzip header and trailer
        try:
            data = inflater.decompress(raw, limit + 1)
        except zlib.error:
            return JsonResponse({'error': 'Request body is not valid gzip'}, status=415)
        if len(data) > limit or inflater.unconsumed_tail:
            return JsonResponse({'error': 'Request body is too large once decompressed'}, status=413)
        if not inflater.eof:
            return JsonResponse({'error': 'Request body is truncated gzip'}, status=415)
        request._body = data
        request._stream = io.BytesIO(data)
        # What came over the wire, for the upload log (UploadBatch.bytes/gzip).
        request._gzip_wire_bytes = len(raw)
        request.META['CONTENT_LENGTH'] = str(len(data))
        request.META.pop('HTTP_CONTENT_ENCODING', None)
        return None
