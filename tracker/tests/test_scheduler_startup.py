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
