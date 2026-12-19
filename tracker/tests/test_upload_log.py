"""Every point upload leaves an UploadBatch row with honest counts."""
import json
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker.models import APIKey, UploadBatch

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    cache.clear()
    monkeypatch.setattr('tracker.views.ensure_auto_geocode', lambda *a, **k: None)
    monkeypatch.setattr('tracker.views.ensure_family_geofence_check', lambda *a, **k: None)
    yield
    cache.clear()


@pytest.fixture
def uploads(monkeypatch):
    rows = []
    monkeypatch.setattr('tracker.log_writer.enqueue_upload', lambda **kw: rows.append(kw))
    monkeypatch.setattr('tracker.log_writer.enqueue_access', lambda **kw: None)
    return rows


@pytest.fixture
def auth(django_user_model):
    user = django_user_model.objects.create_user('uploader', password='pw-123456')
    key = APIKey.objects.create(user=user, name='phone', key='u' * 40)
    return {'HTTP_AUTHORIZATION': f'Bearer {key.key}', 'HTTP_X_ROAMLY_CLIENT': 'app',
            'HTTP_X_ROAMLY_VERSION': '1.53.0', 'user': user}


def _post(client, url, body, auth):
    headers = {k: v for k, v in auth.items() if k != 'user'}
    return client.post(url, data=json.dumps(body), content_type='application/json', **headers)


def _pt(minute, **over):
    return {'device_id': 'p1', 'latitude': 51.5 + minute / 1000, 'longitude': -0.1,
            'timestamp': f'2026-11-20T10:{minute:02d}:00Z', **over}


def test_a_resent_batch_counts_as_duplicates(client, auth, uploads):
    batch = [_pt(1), _pt(2), _pt(3), {'device_id': 'p1', 'latitude': 999, 'longitude': 0}]
    assert _post(client, '/api/push/batch/', batch, auth).status_code == 200
    assert _post(client, '/api/push/batch/', batch, auth).status_code == 200

    first, second = uploads
    assert first['endpoint'] == 'batch' and first['status_code'] == 200
    assert (first['submitted'], first['stored'], first['duplicates'], first['rejected']) == (4, 3, 0, 1)
    assert (second['submitted'], second['stored'], second['duplicates'], second['rejected']) == (4, 0, 3, 1)
    assert first['user_id'] == auth['user'].id
    assert first['devices'] == 'p1'
    assert first['oldest_point'].minute == 1 and first['newest_point'].minute == 3
    assert first['client_name'] == 'Roamly app' and first['app_version'] == '1.53.0'
    assert first['response_ms'] is not None and first['bytes'] > 0 and first['gzip'] is False


def test_single_push_and_its_duplicate(client, auth, uploads):
    _post(client, '/api/push/', _pt(5), auth)
    _post(client, '/api/push/', _pt(5), auth)
    assert [(u['stored'], u['duplicates']) for u in uploads] == [(1, 0), (0, 1)]


def test_failed_uploads_are_logged_too(client, auth, uploads):
    r = client.post('/api/push/batch/', data='[]', content_type='application/json',
                    HTTP_AUTHORIZATION='Bearer wrong')
    assert r.status_code == 401
    _post(client, '/api/push/', _pt(1, latitude=123), auth)

    bad_key, bad_point = uploads
    assert (bad_key['status_code'], bad_key['user_id'], bad_key['submitted']) == (401, None, 0)
    assert (bad_point['status_code'], bad_point['submitted'], bad_point['rejected']) == (400, 1, 1)


def test_cleanup_prunes_old_upload_rows_and_rolls_them_up(auth):
    from tracker.log_cleanup_tasks import _do_sweep
    from tracker.models import DailyLogRollup, SiteConfig
    now = timezone.now()
    user = auth['user']
    old = UploadBatch.objects.create(user=user, endpoint='batch', submitted=5, stored=5,
                                     timestamp=now - timedelta(days=40))
    recent = UploadBatch.objects.create(user=user, endpoint='batch', submitted=7, stored=6,
                                        timestamp=now - timedelta(days=2))
    cfg = SiteConfig.load()
    cfg.access_log_retention_days = 30
    cfg.save()

    _do_sweep()

    assert not UploadBatch.objects.filter(pk=old.pk).exists()
    assert UploadBatch.objects.filter(pk=recent.pk).exists()
    day = timezone.localtime(recent.timestamp).date()
    assert DailyLogRollup.objects.get(date=day).upload_points == 6
