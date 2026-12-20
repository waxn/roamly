"""The node-to-node API end to end: a signed request from peer_request,
answered by the real view, encrypted both ways (tracker/ha/crypto.py)."""
import io
import json

import pytest
from django.core.cache import cache
from django.test import RequestFactory

from tracker.ha import sync, views

pytestmark = pytest.mark.django_db


class _FakeRaw(io.BytesIO):
    pass


class _FakeResponse:
    def __init__(self, django_resp):
        self.status_code = django_resp.status_code
        self.headers = {k: v for k, v in django_resp.items()}
        if getattr(django_resp, 'streaming', False):
            data = b''.join(django_resp.streaming_content)
        else:
            data = django_resp.content
        self.raw = _FakeRaw(data)
        self._data = data

    def json(self):
        return json.loads(self._data)

    def close(self):
        pass


@pytest.fixture
def wire(monkeypatch):
    """Route peer_request straight into the views, recording what crossed the wire."""
    monkeypatch.setenv('HA_SYNC_SECRET', 'x' * 64)
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'standby')
    cache.clear()
    seen = []
    rf = RequestFactory()
    routes = {'/api/ha/ping/': views.ping, '/api/ha/control/': views.control}

    def fake_request(method, url, data=None, headers=None, **kw):
        path = url.split('http://peer', 1)[1]
        extra = {f'HTTP_{k.upper().replace("-", "_")}': v for k, v in headers.items()
                 if k not in ('Content-Type',)}
        if method == 'POST':
            req = rf.post(path, data or b'', content_type='application/octet-stream', **extra)
        else:
            req = rf.get(path, **extra)
        resp = _FakeResponse(routes[path.split('?')[0]](req))
        seen.append((data, resp._data))
        return resp

    monkeypatch.setattr(sync.requests, 'request', fake_request)
    return seen


def test_ping_round_trip_is_encrypted(wire):
    info = sync.peer_request('GET', '/api/ha/ping/', base='http://peer').json()
    assert info['role'] == 'standby' and info['ok'] is True
    _, answer = wire[-1]
    assert b'standby' not in answer and answer.startswith(b'RHA1')


def test_request_body_is_encrypted_and_reaches_the_view(wire, monkeypatch):
    got = {}
    monkeypatch.setattr(views.health, 'control', lambda action: got.setdefault('action', action) and {'ok': True})
    out = sync.peer_request('POST', '/api/ha/control/', base='http://peer', json_body={'action': 'drain'}).json()
    assert out == {'ok': True} and got['action'] == 'drain'
    body, _ = wire[-1]
    assert b'drain' not in body


def test_an_answer_for_another_request_is_refused(wire, monkeypatch):
    # Record one genuine answer, then serve it back to a later request.
    sync.peer_request('GET', '/api/ha/ping/', base='http://peer').json()
    _, recorded = wire[-1]

    class Replay(_FakeResponse):
        def __init__(self):
            self.status_code = 200
            self.headers = {'X-Roamly-HA-Enc': '1', 'X-Roamly-HA-Gzip': '1'}
            self.raw = _FakeRaw(recorded)
            self._data = recorded

    monkeypatch.setattr(sync.requests, 'request', lambda *a, **k: Replay())
    with pytest.raises(sync.SyncError):
        sync.peer_request('GET', '/api/ha/ping/', base='http://peer').json()


def test_an_unencrypted_answer_is_refused(monkeypatch):
    monkeypatch.setenv('HA_SYNC_SECRET', 'x' * 64)

    class Old:
        status_code = 200
        headers = {}

        def json(self):
            return {'ok': True, 'role': 'primary'}

        def close(self):
            pass

    monkeypatch.setattr(sync.requests, 'request', lambda *a, **k: Old())
    with pytest.raises(sync.SyncError, match='older Roamly'):
        sync.peer_request('GET', '/api/ha/ping/', base='http://peer')
