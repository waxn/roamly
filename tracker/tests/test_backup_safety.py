"""Scheduled backups: stale runs are taken over."""
from datetime import timedelta

import pytest
from django.utils import timezone

from tracker import backup_tasks
from tracker.models import BackupConfig

pytestmark = pytest.mark.django_db

PRIVATE = 'http://169.254.169.254'


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user('keeper', password='pw-123456')


def _config(user, **over):
    return BackupConfig.objects.create(user=user, endpoint_url=PRIVATE, bucket_name='b',
                                       access_key='a', secret_key='s', interval='daily', **over)


@pytest.mark.parametrize('beat_age, claimed', [(None, True), (3600, True), (5, False)])
def test_running_row_blocks_only_while_its_heartbeat_is_fresh(user, beat_age, claimed):
    now = timezone.now()
    beat = None if beat_age is None else now - timedelta(seconds=beat_age)
    config = _config(user, last_backup_status='running', last_backup_heartbeat_at=beat)
    assert backup_tasks._claim_scheduled_backup(config.pk, now) is claimed


def test_only_one_claim_wins(user):
    config = _config(user)
    now = timezone.now()
    assert backup_tasks._claim_scheduled_backup(config.pk, now)
    assert not backup_tasks._claim_scheduled_backup(config.pk, now)
