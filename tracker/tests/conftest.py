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
