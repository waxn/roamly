"""Schedulers run in the one process holding the leader advisory lock."""
import logging

import pytest

from tracker import apps, scheduler_leader


@pytest.fixture(autouse=True)
def _release():
    scheduler_leader.release()
    yield
    scheduler_leader.release()


@pytest.mark.django_db
def test_only_one_process_holds_the_leader_lock():
    assert scheduler_leader.try_acquire() is True
    first = scheduler_leader._lock_conn
    # A second worker's attempt (its own connection) is refused while held.
    scheduler_leader._lock_conn = None
    assert scheduler_leader.try_acquire() is False
    assert scheduler_leader._lock_conn is None
    # Once the holder's connection goes (worker exit), the next attempt wins.
    first.close()
    assert scheduler_leader.try_acquire() is True
    assert scheduler_leader.still_held() is True


@pytest.mark.django_db
def test_a_dead_lock_connection_is_not_still_held():
    assert scheduler_leader.try_acquire() is True
    scheduler_leader._lock_conn.close()
    assert scheduler_leader.still_held() is False


def test_without_postgres_the_schedulers_just_run(monkeypatch):
    monkeypatch.setattr(scheduler_leader, '_uses_postgres', lambda: False)
    calls = []
    scheduler_leader.run_schedulers_once(lambda: calls.append(1))
    assert calls == [1]


def test_a_scheduler_that_fails_to_start_is_logged_and_the_rest_start(monkeypatch, caplog):
    started = []

    def boom():
        raise RuntimeError('broken scheduler')

    import tracker.backup_tasks as bt
    import tracker.stats_tasks as st
    monkeypatch.setattr(apps, 'SCHEDULERS', [
        ('backup_tasks', 'start_backup_scheduler'),
        ('stats_tasks', 'start_stats_scheduler'),
    ])
    monkeypatch.setattr(bt, 'start_backup_scheduler', boom)
    monkeypatch.setattr(st, 'start_stats_scheduler', lambda: started.append('stats'))
    with caplog.at_level(logging.ERROR, logger='tracker.apps'):
        apps.start_schedulers()
    assert started == ['stats']
    assert any('start_backup_scheduler' in r.getMessage() and r.exc_info for r in caplog.records)


def test_every_listed_scheduler_exists():
    import importlib
    for module, starter in apps.SCHEDULERS:
        assert callable(getattr(importlib.import_module(f'tracker.{module}'), starter))
