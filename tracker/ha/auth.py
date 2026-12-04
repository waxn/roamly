"""HMAC signing for the node-to-node HA API.

Every /api/ha/ request carries ``X-Roamly-HA-Ts`` (epoch seconds) and
``X-Roamly-HA-Sig`` = HMAC-SHA256(HA_SYNC_SECRET, ts \\n METHOD \\n full path
\\n sha256(body)). A signature older or newer than five minutes is refused, so a
captured request can't be replayed later.
"""

import hashlib
import hmac
import time

from .config import sync_secret

MAX_SKEW_S = 300


def _digest(secret, ts, method, path, body):
    msg = f"{ts}\n{method.upper()}\n{path}\n{hashlib.sha256(body or b'').hexdigest()}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def sign_headers(method, path, body=b''):
    secret = sync_secret()
    if not secret:
        raise RuntimeError('HA_SYNC_SECRET is not set')
    ts = str(int(time.time()))
    return {'X-Roamly-HA-Ts': ts, 'X-Roamly-HA-Sig': _digest(secret, ts, method, path, body)}


def verify(request):
    secret = sync_secret()
    if not secret:
        return False
    ts = request.headers.get('X-Roamly-HA-Ts') or ''
    sig = request.headers.get('X-Roamly-HA-Sig') or ''
    if not ts.isdigit() or abs(time.time() - int(ts)) > MAX_SKEW_S:
        return False
    want = _digest(secret, ts, request.method, request.get_full_path(), request.body)
    return hmac.compare_digest(want, sig)
