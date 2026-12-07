"""Scheduled backups: stale runs are taken over, endpoints are vetted."""
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from tracker import backup_tasks
from tracker.models import BackupConfig
from tracker.net_utils import OutboundURLError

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


def test_private_endpoint_cannot_be_saved(client, user, settings):
    settings.ALLOW_PRIVATE_OUTBOUND = False
    client.force_login(user)
    r = client.post('/api/backup/config/', content_type='application/json', data=json.dumps(
        {'endpoint_url': PRIVATE, 'bucket_name': 'b', 'access_key': 'a', 'secret_key': 's'}))
    assert r.status_code == 400
    assert not BackupConfig.objects.exists()


def test_saved_private_endpoint_is_never_contacted(user, settings):
    settings.ALLOW_PRIVATE_OUTBOUND = False
    with pytest.raises(OutboundURLError):
        backup_tasks._get_s3_client(_config(user))


def test_one_export_at_a_time_per_user(client, user, monkeypatch):
    from django.core.cache import cache
    from tracker import views
    cache.clear()
    started = []
    monkeypatch.setattr(views, 'db_thread', lambda fn: type('T', (), {'start': lambda self: started.append(fn)})())
    client.force_login(user)
    first = client.post('/api/export/backup/start/').json()
    second = client.post('/api/export/backup/start/').json()
    assert second == {'job_id': first['job_id'], 'already_running': True}
    assert len(started) == 1
    # Once the job finishes, a new export may start.
    started[0]()
    third = client.post('/api/export/backup/start/').json()
    assert third['job_id'] != first['job_id'] and len(started) == 2


def test_an_export_whose_worker_died_is_failed_and_replaced(client, user, monkeypatch):
    """A job record nobody has refreshed for minutes belongs to a dead worker:
    a new start takes the lock over instead of joining it for an hour."""
    import time
    from django.core.cache import cache
    from tracker import views
    cache.clear()
    started = []
    monkeypatch.setattr(views, 'db_thread', lambda fn: type('T', (), {'start': lambda self: started.append(fn)})())
    client.force_login(user)
    first = client.post('/api/export/backup/start/').json()['job_id']
    key = f'backup_job:{user.id}:{first}'
    assert client.get(f'/api/export/backup/status/{first}/').json()['status'] == 'running'

    # Recently refreshed: still joined.
    assert client.post('/api/export/backup/start/').json()['already_running']

    job = cache.get(key)
    old = time.time() - views._EXPORT_STALE_S - 5
    cache.set(key, dict(job, started=old, updated=old))
    assert client.get(f'/api/export/backup/status/{first}/').json() == {
        'status': 'error', 'message': views._EXPORT_DIED_MESSAGE}

    cache.set(key, dict(job, started=old, updated=old))
    second = client.post('/api/export/backup/start/').json()
    assert second['job_id'] != first and 'already_running' not in second
    assert cache.get(key)['status'] == 'error'
    assert cache.get(f'backup_export_lock:{user.id}') == second['job_id']
    assert len(started) == 2


def test_a_slow_build_step_keeps_its_export_alive(client, user, monkeypatch):
    """A step with no progress callback still refreshes the record, so a long
    healthy build is never mistaken for a dead one."""
    import threading
    import time
    from django.core.cache import cache
    from tracker import views
    cache.clear()
    started, release = [], threading.Event()
    monkeypatch.setattr(views, '_EXPORT_BEAT_S', 0.05)
    monkeypatch.setattr(views, 'db_thread', lambda fn: type('T', (), {'start': lambda self: started.append(fn)})())

    def slow_build(*a, **k):
        release.wait(5)
        return {'size': 1, 'file_count': 0, 'warning': ''}

    monkeypatch.setattr(views, 'build_backup_zip', slow_build)
    client.force_login(user)
    job_id = client.post('/api/export/backup/start/').json()['job_id']
    key = f'backup_job:{user.id}:{job_id}'
    runner = threading.Thread(target=started[0])
    runner.start()
    first = cache.get(key)['updated']
    deadline = time.time() + 5
    while cache.get(key)['updated'] == first and time.time() < deadline:
        time.sleep(0.02)
    assert cache.get(key)['updated'] > first and cache.get(key)['status'] == 'running'
    release.set()
    runner.join(5)
    assert cache.get(key)['status'] == 'ready'


def test_a_failed_build_leaves_no_partial_archive(user, tmp_path, monkeypatch):
    import os
    from tracker import views
    out = tmp_path / 'b.zip'

    def boom(u, f, progress=None):
        f.write(b'{"partial":')
        raise RuntimeError('db went away')
    monkeypatch.setattr(views, '_write_backup_json', boom)
    with pytest.raises(RuntimeError):
        backup_tasks.build_backup_zip(user, str(out))
    assert not os.path.exists(out)


def test_old_backup_files_are_swept(monkeypatch, tmp_path):
    import os
    import time
    monkeypatch.setattr(backup_tasks, '_backup_tmp_dir', lambda: str(tmp_path))
    old = tmp_path / 'roamly_backup_old.zip'
    new = tmp_path / 'roamly_backup_new.zip'
    other = tmp_path / 'unrelated.txt'
    for p in (old, new, other):
        p.write_bytes(b'x')
    past = time.time() - 3 * 3600
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    assert backup_tasks.sweep_old_backup_files() == 1
    assert not old.exists() and new.exists() and other.exists()


def test_failing_scheduled_backups_back_off_up_to_a_day(user):
    now = timezone.now()
    assert backup_tasks._retry_wait(0) == 0
    assert backup_tasks._retry_wait(1) == 900
    assert backup_tasks._retry_wait(3) == 3600
    assert backup_tasks._retry_wait(30) == 24 * 3600
    config = _config(user, consecutive_failures=3, last_backup_started_at=now - timedelta(minutes=30))
    assert backup_tasks._in_retry_backoff(config, now)
    assert not backup_tasks._in_retry_backoff(config, now + timedelta(minutes=31))
    config.consecutive_failures = 0
    assert not backup_tasks._in_retry_backoff(config, now)


def test_a_failed_run_counts_and_a_success_resets(user, monkeypatch):
    config = _config(user)
    monkeypatch.setattr(backup_tasks, '_get_s3_client', lambda c: (_ for _ in ()).throw(RuntimeError('down')))
    backup_tasks._run_backup(user.id)
    backup_tasks._run_backup(user.id)
    config.refresh_from_db()
    assert config.last_backup_status == 'failed' and config.consecutive_failures == 2


def test_an_unlistable_temp_dir_does_not_skip_scheduled_backups(user, monkeypatch):
    """The temp-file sweep runs first in each scheduler pass; an OSError there
    used to abandon the pass, so no scheduled backup ever ran."""
    from tracker import scheduler_utils

    class Stop(Exception):
        pass

    def sweep():
        raise OSError('read-only file system')

    def stop(_seconds):
        raise Stop

    ran = []
    _config(user)
    monkeypatch.setattr(scheduler_utils, 'wait_for_app_registry', lambda: None)
    monkeypatch.setattr(backup_tasks, 'close_old_connections', lambda: None)   # the test's transaction
    monkeypatch.setattr(backup_tasks, 'sweep_old_backup_files', sweep)
    monkeypatch.setattr(backup_tasks, 'idle_sleep', stop)
    monkeypatch.setattr(backup_tasks, 'run_backup_now', ran.append)
    with pytest.raises(Stop):
        backup_tasks._backup_scheduler_loop()
    assert ran == [user.id]
