"""/healthz/ for the container's own health check.

The check runs inside the container against 127.0.0.1, so on a real instance
its Host is not in ALLOWED_HOSTS and SSL_REDIRECT may be on. Both used to turn
a healthy server into an "unhealthy" container (400 / 301).
"""
import pytest

pytestmark = pytest.mark.django_db

FOREIGN_HOST = 'roamly.example.com'   # not in the test ALLOWED_HOSTS


def test_loopback_check_passes_whatever_the_host(client):
    r = client.get('/healthz/', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR='127.0.0.1')
    assert r.status_code == 200
    assert r.json() == {'status': 'ok', 'checks': {'db': 'ok', 'cache': 'ok'}}
    assert r['Cache-Control'] == 'no-store'


def test_ipv6_loopback_counts_as_loopback(client):
    for addr in ('::1', '::ffff:127.0.0.1'):
        r = client.get('/healthz/', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR=addr)
        assert r.status_code == 200, addr


def test_the_bypass_is_loopback_only(client):
    # From anywhere else the Host check still applies, and a forwarded header
    # claiming loopback does not change that.
    r = client.get('/healthz/', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR='10.0.0.5',
                   HTTP_X_FORWARDED_FOR='127.0.0.1')
    assert r.status_code == 400


def test_only_get_on_the_exact_path_is_short_circuited(client):
    r = client.post('/healthz/', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR='127.0.0.1')
    assert r.status_code == 400
    r = client.get('/healthz/x', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR='127.0.0.1')
    assert r.status_code == 400


def test_loopback_check_is_not_redirected_to_https(client, settings):
    settings.SECURE_SSL_REDIRECT = True
    r = client.get('/healthz/', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR='127.0.0.1')
    assert r.status_code == 200


def test_external_monitor_is_exempt_from_the_https_redirect(client, settings):
    settings.SECURE_SSL_REDIRECT = True
    r = client.get('/healthz/', REMOTE_ADDR='10.0.0.5')
    assert r.status_code == 200
    # Everything else still redirects.
    assert client.get('/login/', REMOTE_ADDR='10.0.0.5').status_code == 301


def test_failure_is_still_reported_as_503(client, monkeypatch):
    from django.core.cache import cache

    def broken(*args, **kwargs):
        raise ConnectionError('cache down')
    monkeypatch.setattr(cache, 'set', broken)
    r = client.get('/healthz/', HTTP_HOST=FOREIGN_HOST, REMOTE_ADDR='127.0.0.1')
    assert r.status_code == 503
    assert r.json()['checks']['cache'] == 'error: ConnectionError'
