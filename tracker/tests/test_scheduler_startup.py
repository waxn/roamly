"""Schedulers start only in the process that serves the app."""
import pytest

from tracker.apps import _is_server_process


@pytest.mark.parametrize('argv, server', [
    (['/usr/local/bin/gunicorn', 'roamly.wsgi:application'], True),
    (['manage.py', 'runserver'], True),
    (['manage.py', 'migrate', '--noinput'], False),
    (['/usr/lib/python3/site-packages/django/__main__.py', 'collectstatic'], False),
])
def test_schedulers_start_only_in_a_server_process(argv, server):
    assert _is_server_process(argv, {}) is server


@pytest.mark.django_db(transaction=True)
def test_idle_sleep_releases_the_db_connection(monkeypatch):
    """A scheduler sleeping for hours must not hold a Postgres backend."""
    from django.db import connection
    from tracker import scheduler_utils
    slept = []
    monkeypatch.setattr(scheduler_utils.time, 'sleep', slept.append)
    connection.ensure_connection()
    assert connection.connection is not None
    scheduler_utils.idle_sleep(900)
    assert connection.connection is None and slept == [900]
