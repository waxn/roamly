"""HMAC signing for the node-to-node HA API.

Every /api/ha/ request carries ``X-Roamly-HA-Ts`` (epoch seconds) and
``X-Roamly-HA-Sig`` = HMAC-SHA256(HA_SYNC_SECRET, ts \\n METHOD \\n full path
\\n sha256(body)). A signature older or newer than five minutes is refused, so a
captured request can't be replayed later, and one already accepted is refused
again inside that window, so it can't be replayed sooner either (a captured
``control`` drain/resume could otherwise be resent at will for ten minutes).

Two genuine requests can be identical (the admin page and the HA tick both
pinging the peer in one second), so the sender adds a random ``ha_n`` query
parameter. It is part of the signed path, which also keeps the signature
compatible with a peer still running the previous release: that one verifies
the full path as before and its views ignore the extra parameter.
"""

import hashlib
import hmac
import logging
import secrets
import time

from django.core.cache import cache

from .config import sync_secret

logger = logging.getLogger(__name__)

MAX_SKEW_S = 300
# Long enough to cover the whole window a timestamp is accepted in (±MAX_SKEW_S).
_SEEN_TTL_S = 2 * MAX_SKEW_S + 60


def _digest(secret, ts, method, path, body):
    msg = f"{ts}\n{method.upper()}\n{path}\n{hashlib.sha256(body or b'').hexdigest()}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def with_nonce(path):
    """``path`` with a random ``ha_n`` parameter, so no two signed requests match."""
    return f"{path}{'&' if '?' in path else '?'}ha_n={secrets.token_hex(8)}"


def sign_headers(method, path, body=b'', ts=None):
    secret = sync_secret()
    if not secret:
        raise RuntimeError('HA_SYNC_SECRET is not set')
    ts = ts or str(int(time.time()))
    return {'X-Roamly-HA-Ts': ts, 'X-Roamly-HA-Sig': _digest(secret, ts, method, path, body)}


def request_context(ts, method, path):
    """What a request body's encryption is bound to (crypto.py): its own
    timestamp, method and signed path."""
    return f"req|{ts}|{method.upper()}|{path}"


def response_context(sig):
    """What a response's encryption is bound to: the signature of the request
    it answers, so an old response can't stand in for a new one."""
    return f"resp|{sig}"


def verify_reason(request):
    """'' when ``request`` carries a valid, fresh, first-seen signature;
    otherwise why not: 'no-secret', 'skew' (the clocks differ by more than the
    window, or the timestamp is malformed), 'bad' (wrong signature: a forgery
    or a different secret) or 'replay'."""
    secret = sync_secret()
    if not secret:
        return 'no-secret'
    ts = request.headers.get('X-Roamly-HA-Ts') or ''
    sig = request.headers.get('X-Roamly-HA-Sig') or ''
    if not ts.isdigit():
        return 'bad'
    want = _digest(secret, ts, request.method, request.get_full_path(), request.body)
    if not hmac.compare_digest(want, sig):
        return 'bad'
    if abs(time.time() - int(ts)) > MAX_SKEW_S:
        return 'skew'
    try:
        fresh = cache.add(f'ha_sig_seen:{sig}', 1, _SEEN_TTL_S)
    except Exception:
        # A broken cache must not take the node-to-node API (and so failover)
        # down with it; the timestamp window still applies.
        logger.warning('HA replay check skipped: cache unavailable', exc_info=True)
        return ''
    if not fresh:
        logger.warning('HA: refused a replayed signed request to %s', request.path)
        return 'replay'
    return ''


def verify(request):
    return verify_reason(request) == ''
