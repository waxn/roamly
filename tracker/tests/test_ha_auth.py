"""Signed HA requests: a captured one can't be replayed inside the skew window."""
import pytest
from django.core.cache import cache
from django.test import RequestFactory

from tracker.ha import auth


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv('HA_SYNC_SECRET', 's3cret')
    cache.clear()


def _request(method, path, body=b'', headers=None):
    rf = RequestFactory()
    extra = {f'HTTP_{k.upper().replace("-", "_")}': v for k, v in (headers or {}).items()}
    if method == 'POST':
        return rf.post(path, body, content_type='application/json', **extra)
    return rf.get(path, **extra)


def test_a_signed_request_is_accepted_once():
    path = auth.with_nonce('/api/ha/control/')
    body = b'{"action": "drain"}'
    headers = auth.sign_headers('POST', path, body)
    assert auth.verify(_request('POST', path, body, headers)) is True
    # The same captured request, resent within the window.
    assert auth.verify(_request('POST', path, body, headers)) is False


def test_two_genuine_identical_requests_get_different_signatures():
    a = auth.with_nonce('/api/ha/ping/')
    b = auth.with_nonce('/api/ha/ping/')
    assert a != b and a.startswith('/api/ha/ping/?ha_n=')
    assert auth.with_nonce('/api/ha/manifest/?tables=0').startswith('/api/ha/manifest/?tables=0&ha_n=')
    for path in (a, b):
        assert auth.verify(_request('GET', path, headers=auth.sign_headers('GET', path))) is True


def test_a_tampered_signature_does_not_burn_the_real_one():
    path = auth.with_nonce('/api/ha/ping/')
    headers = auth.sign_headers('GET', path)
    forged = dict(headers, **{'X-Roamly-HA-Sig': '0' * 64})
    assert auth.verify(_request('GET', path, headers=forged)) is False
    assert auth.verify(_request('GET', path, headers=headers)) is True


def test_a_broken_cache_does_not_block_the_ha_api(monkeypatch):
    def boom(*a, **k):
        raise ConnectionError('redis down')
    monkeypatch.setattr(auth.cache, 'add', boom)
    path = auth.with_nonce('/api/ha/ping/')
    assert auth.verify(_request('GET', path, headers=auth.sign_headers('GET', path))) is True
