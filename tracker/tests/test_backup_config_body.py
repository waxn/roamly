"""The S3 backup form answers a bad field with a 400, not a 500.

A null text field hit ``None.strip()``, ``max_backups: "x"`` hit ``int()``,
and a bucket name past 200 characters was refused by Postgres on save.
"""
import json

import pytest
from django.contrib.auth.models import User

from tracker.models import BackupConfig

pytestmark = pytest.mark.django_db

GOOD = {'endpoint_url': 'https://s3.example.com', 'bucket_name': 'b',
        'access_key': 'k', 'secret_key': 's', 'interval': 'disabled', 'max_backups': 3}


@pytest.fixture
def client(client, monkeypatch):
    monkeypatch.setattr('tracker.views.validate_outbound_url', lambda *a, **k: None)
    client.force_login(User.objects.create_user('bk', password='pw-backup-1'))
    return client


def post(client, body):
    return client.post('/api/backup/config/', json.dumps(body), content_type='application/json')


@pytest.mark.parametrize('patch', [
    {'bucket_name': None}, {'bucket_name': 5}, {'max_backups': 'x'}, {'max_backups': -1},
])
def test_bad_fields_are_400(client, patch):
    assert post(client, {**GOOD, **patch}).status_code == 400
    assert not BackupConfig.objects.exists()


def test_long_fields_are_cut_to_the_column(client):
    assert post(client, {**GOOD, 'bucket_name': 'b' * 300}).status_code == 200
    assert len(BackupConfig.objects.get().bucket_name) == 200


def test_defaults_still_apply(client):
    assert post(client, GOOD).status_code == 200
    cfg = BackupConfig.objects.get()
    assert (cfg.prefix, cfg.region, cfg.max_backups) == ('roamly-backups/', 'auto', 3)
