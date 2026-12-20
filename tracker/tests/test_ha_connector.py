"""Connector failover (tracker/ha/connector.py and its use in health.py)."""
import socket
import threading
from datetime import timedelta

import pytest
from django.utils import timezone

from tracker.ha import connector, health
from tracker.models import HANodeConfig

LOG = (r'2026-12-20T06:00:00Z INF Updated to new configuration config="{\"ingress\":[{\"hostname\":'
       r'\"example.com\", \"service\":\"http://localhost:8001\"}, {\"hostname\":\"primary.example.com\", '
       r'\"service\":\"http://web:8000\"}, {\"service\":\"http_status:404\"}],\"warp-routing\":'
       r'{\"enabled\":false}}" version=4')


def test_services_are_read_from_cloudflareds_config_line():
    assert connector.services_from_log(LOG) == ['http://localhost:8001', 'http://web:8000']


def test_a_localhost_route_on_another_port_is_forwarded_to_gunicorn(monkeypatch):
    # A fake "gunicorn" on a free port stands in for 127.0.0.1:8000.
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    monkeypatch.setattr(connector, 'GUNICORN', srv.getsockname())

    def answer():
        c, _ = srv.accept()
        c.sendall(b'pong')
        c.close()
    threading.Thread(target=answer, daemon=True).start()

    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()

    forwarders = {}
    result = connector.check_routes([f'http://localhost:{port}', 'https://localhost:9443'], forwarders)
    try:
        assert result[f'http://localhost:{port}'] == 'ok'
        assert 'not supported' in result['https://localhost:9443']
        with socket.create_connection(('127.0.0.1', port), timeout=5) as c:
            assert c.recv(4) == b'pong'
    finally:
        for f in forwarders.values():
            f.close()
        srv.close()


def test_an_unreachable_route_is_reported():
    result = connector.check_routes(['http://no-such-host.invalid:8001'], {})
    assert "can't be reached" in result['http://no-such-host.invalid:8001']


def test_the_runner_reports_a_missing_token(monkeypatch):
    monkeypatch.delenv(connector.TOKEN_ENV, raising=False)
    r = connector.Runner()
    assert 'not set' in r.step(True)
    assert r.proc is None


@pytest.mark.django_db
def test_the_connector_runs_only_when_active_or_testing(monkeypatch):
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'standby')
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(failover_mode='connector', state='normal')
    assert connector.desired() is False
    HANodeConfig.objects.filter(pk=1).update(connector_test_until=timezone.now() + timedelta(seconds=60))
    assert connector.desired() is True
    HANodeConfig.objects.filter(pk=1).update(connector_test_until=None, state='active')
    assert connector.desired() is True
    HANodeConfig.objects.filter(pk=1).update(failover_mode='dns')
    assert connector.desired() is False


@pytest.mark.django_db
def test_promotion_refuses_without_a_running_connector_container(monkeypatch):
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'standby')
    monkeypatch.setattr('tracker.ha.alerts._send', lambda *a, **k: True)
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(failover_mode='connector', connector_seen_at=None)
    assert health.promote('test') is False
    assert HANodeConfig.load().state == 'normal'
    assert 'failover_failed' in HANodeConfig.load().alerts


@pytest.mark.django_db
def test_promotion_goes_live_when_the_connector_registers(monkeypatch):
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'standby')
    monkeypatch.setattr('tracker.ha.alerts._send', lambda *a, **k: True)
    monkeypatch.setattr(health.time, 'sleep', lambda s: None)
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(
        failover_mode='connector', connector_seen_at=timezone.now(),
        connector_state={'token': True, 'running': True, 'connections': 4})
    assert health.promote('test') is True
    assert HANodeConfig.load().state == 'active'


@pytest.mark.django_db
def test_the_primary_takes_the_site_back_from_a_live_connector(monkeypatch):
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'primary')
    monkeypatch.setattr('tracker.ha.alerts._send', lambda *a, **k: True)
    called = []
    monkeypatch.setattr(health, 'ping', lambda base: {'state': 'active', 'role': 'standby'})
    monkeypatch.setattr(health, 'failback', lambda manual=False: called.append(True))
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(failover_mode='connector', peer_url='https://backup.example.com',
                                             auto_failback=True)
    health.primary_tick(HANodeConfig.load())
    assert called == [True]
    # Never fenced in connector mode.
    assert HANodeConfig.load().state == 'normal'
