"""Error pages: the shared _error.html."""
import pytest

pytestmark = pytest.mark.django_db


def test_error_page_scrolls_and_keeps_button_contrast(client):
    body = client.get('/no-such-page-xyz/').content.decode()
    assert 'error 404' in body
    # A clipped body hid the button on short screens.
    assert 'overflow: hidden' not in body
    assert 'color: var(--on-primary)' in body
    # Titles from views.py are lower-case; the page shows them in sentence case.
    assert 'Nothing here' in body
