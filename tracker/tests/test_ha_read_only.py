"""The HA read-only middleware refuses writes on a node that must not take them."""
import json

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker.ha import config
from tracker.models import HANodeConfig, JournalEntry

SAVE = '/api/journals/2025-01-01/save/'


@pytest.fixture
def user(django_user_model, client):
    u = django_user_model.objects.create_user('ha_user', password='pw')
    client.force_login(u)
    return u


def _node(monkeypatch, role, state, bootstrapped=True):
    monkeypatch.setenv('ROAMLY_HA_ROLE', role)
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(
        state=state, last_bootstrap_at=timezone.now() if bootstrapped else None)
    cache.delete(config._STATE_CACHE_KEY)


def _save(client):
    return client.post(SAVE, json.dumps({'title': 'x'}), content_type='application/json',
                       HTTP_X_ROAMLY_CLIENT='app')


@pytest.mark.django_db
def test_a_following_standby_refuses_writes_but_serves_reads(client, user, monkeypatch):
    _node(monkeypatch, config.STANDBY, config.NORMAL)
    r = _save(client)
    assert r.status_code == 503 and r.json()['read_only'] == 'standby'
    assert r['Retry-After'] == '120'
    assert not JournalEntry.objects.exists()
    assert client.get('/api/journals/2025-01-01/').status_code != 503
    # Push is refused too, for every method (OwnTracks-style GET pushes write).
    assert client.get('/api/push/?lat=1&lon=1').status_code == 503
    # Signing in is always allowed: sessions are local to each node.
    assert client.post('/login/', {'username': 'ha_user', 'password': 'nope'}).status_code != 503


@pytest.mark.django_db
def test_an_active_standby_takes_only_point_uploads(client, user, monkeypatch):
    _node(monkeypatch, config.STANDBY, config.ACTIVE)
    assert _save(client).json()['read_only'] == 'active'
    assert client.post('/api/push/', '{}', content_type='application/json').status_code != 503


@pytest.mark.django_db
def test_a_fenced_primary_is_read_only(client, user, monkeypatch):
    _node(monkeypatch, config.PRIMARY, config.FENCED)
    assert _save(client).status_code == 503
    assert client.post('/api/push/', '{}', content_type='application/json').status_code == 503


@pytest.mark.django_db
def test_an_unbootstrapped_standby_and_a_normal_primary_take_writes(client, user, monkeypatch):
    _node(monkeypatch, config.STANDBY, config.NORMAL, bootstrapped=False)
    assert _save(client).status_code == 200
    _node(monkeypatch, config.PRIMARY, config.NORMAL)
    assert _save(client).status_code == 200
