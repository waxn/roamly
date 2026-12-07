"""Deleting a range of history busts the caches the single-point delete does."""
import json
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker.models import Device, Location


@pytest.fixture
def user(django_user_model, client):
    u = django_user_model.objects.create_user('dd_user', password='pw')
    client.force_login(u)
    return u


@pytest.mark.django_db
def test_bulk_delete_bumps_both_cache_generations_and_recomputes_stats(client, user, monkeypatch):
    cache.clear()
    device = Device.objects.create(user=user, device_id='dd1')
    now = timezone.now()
    Location.objects.create(device=device, latitude=1, longitude=1, timestamp=now - timedelta(hours=1))
    Location.objects.create(device=device, latitude=1, longitude=1, timestamp=now - timedelta(days=30))
    # A recent push already used this window's slow bump.
    cache.set(f'cache_gen_slow_lock:{user.id}', 1, 600)
    gen = cache.get(f'cache_gen:{user.id}', 0)
    slow = cache.get(f'cache_gen_slow:{user.id}', 0)
    started = []
    import tracker.stats_tasks as st
    monkeypatch.setattr(st, 'start_stats_compute', started.append)

    r = client.post('/api/account/delete-data/', json.dumps(
        {'range': '7', 'confirm_text': 'DELETE MY DATA', 'password': 'pw'}),
        content_type='application/json')

    assert r.status_code == 200 and r.json()['deleted'] == 1, r.content
    assert cache.get(f'cache_gen:{user.id}', 0) > gen
    assert cache.get(f'cache_gen_slow:{user.id}', 0) > slow
    assert started == [user.id]
    assert Location.objects.count() == 1
