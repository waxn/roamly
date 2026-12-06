"""Answer the container's own health check before anything can refuse it.

The image's HEALTHCHECK requests http://127.0.0.1:8000/healthz/ from inside the
container. Through the normal middleware stack that request failed on any
properly configured instance: CommonMiddleware rejects its Host (127.0.0.1)
with a 400 once ALLOWED_HOSTS names only the real domain, and SecurityMiddleware
answers 301 with SSL_REDIRECT on. Docker then reported a healthy server as
unhealthy.

This middleware sits first in MIDDLEWARE and hands GET /healthz/ straight to
views.healthz, but only for a request whose socket peer (REMOTE_ADDR, never a
forwarded header) is loopback, i.e. from inside the container. Everyone else,
including an external monitor, goes through the full stack as before; the
HTTPS redirect exempts /healthz/ for them through SECURE_REDIRECT_EXEMPT.
"""
import ipaddress

_PATH = '/healthz/'


def _is_loopback(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


class HealthzMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (request.path_info == _PATH and request.method == 'GET'
                and _is_loopback(request.META.get('REMOTE_ADDR', ''))):
            # Imported here: views is large, and only this path needs it.
            from tracker.views import healthz
            return healthz(request)
        return self.get_response(request)
