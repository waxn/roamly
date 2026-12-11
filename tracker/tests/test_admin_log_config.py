"""Admin log retention answers a bad number with a 400, not a 500."""
import json

import pytest
from django.contrib.auth.models import User

from tracker.models import SiteConfig, UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(client):
    user = User.objects.create_user('logadmin', password='pw-admin-1')
    UserProfile.objects.update_or_create(user=user, defaults={'is_admin': True})
    client.force_login(user)
    return client


def post(client, body):
    return client.post('/api/admin/log-config/', json.dumps(body), content_type='application/json')


@pytest.mark.parametrize('value', ['abc', 1e12, -1, [3]])
def test_bad_retention_is_400(client, value):
    assert post(client, {'access_log_retention_days': value}).status_code == 400


def test_good_retention_saves(client):
    r = post(client, {'access_log_retention_days': 30, 'event_log_retention_days': None})
    assert r.status_code == 200
    cfg = SiteConfig.load()
    assert (cfg.access_log_retention_days, cfg.event_log_retention_days) == (30, 0)


def test_non_object_body_is_400(client):
    assert post(client, [1, 2]).status_code == 400
