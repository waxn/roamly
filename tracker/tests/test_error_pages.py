"""Error pages: the CSRF failure view and the shared _error.html."""
import pytest
from django.contrib.auth.models import User
from django.test import Client

pytestmark = pytest.mark.django_db


def test_csrf_failure_renders_the_styled_error_page():
    # The default test Client skips CSRF checks; enforce them to hit the view.
    c = Client(enforce_csrf_checks=True)
    r = c.post('/login/', {'username': 'x', 'password': 'y'})
    assert r.status_code == 403
    body = r.content.decode()
    assert 'error 403' in body
    assert 'This page has expired' in body
    assert 'CSRF verification failed' not in body   # not Django's bare page
    assert 'href="/"' in body                        # anonymous: back home


def test_csrf_failure_links_signed_in_users_to_the_map():
    User.objects.create_user('csrfu', password='pw-123456789')
    c = Client(enforce_csrf_checks=True)
    c.login(username='csrfu', password='pw-123456789')
    r = c.post('/settings/', {})
    assert r.status_code == 403
    assert 'href="/map/"' in r.content.decode()


def test_csrf_failure_answers_json_to_api_calls():
    User.objects.create_user('csrfj', password='pw-123456789')
    c = Client(enforce_csrf_checks=True)
    c.login(username='csrfj', password='pw-123456789')
    r = c.post('/api/profile/appearance/', data='{}', content_type='application/json')
    assert r.status_code == 403
    assert r['Content-Type'].startswith('application/json')
    assert 'Reload the page' in r.json()['error']


def test_error_page_scrolls_and_keeps_button_contrast(client):
    body = client.get('/no-such-page-xyz/').content.decode()
    assert 'error 404' in body
    # A clipped body hid the button on short screens.
    assert 'overflow: hidden' not in body
    assert 'color: var(--on-primary)' in body
    # Titles from views.py are lower-case; the page shows them in sentence case.
    assert 'Nothing here' in body
