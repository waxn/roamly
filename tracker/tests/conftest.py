"""Shared fixtures for the whole suite."""
import pytest
from django.utils import timezone


@pytest.fixture(autouse=True)
def _reset_active_timezone():
    """Put Django's active timezone back to the default after every test.

    It is thread-local, and a test-client request leaves whatever zone
    ``UserTimezoneMiddleware`` activated for that user in place. In production
    the next request resets it; in the suite the next *test* inherited it, so a
    test whose user lived in Maine made ``timezone.localtime()`` run on New York
    time in every test after it (the nightly journal-title test then saw a
    different "today" from the job's and failed only in a full run).
    """
    yield
    timezone.deactivate()


@pytest.fixture(autouse=True)
def _no_background_log_writes(monkeypatch):
    """Drop the request logger's queued rows instead of writing them.

    The real writer inserts AccessLog / ActionLog / UploadBatch rows from its
    own thread and connection, outside the test's transaction, so a request
    from one test could commit a row into a later test's tables whenever the
    queue happened to flush (test_bots_tab_counts_bots_and_robots saw two
    strangers). A test that wants those rows patches ``enqueue_access`` and
    friends itself, which still works: they are replaced whole.
    """
    monkeypatch.setattr('tracker.log_writer._enqueue', lambda kind, kwargs: None)
