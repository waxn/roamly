"""Legal pages: the hosted and self-hosted editions, and the hosted signup gate.

The two editions say different things on purpose (who the operator is, what is
promised about the data), so these tests pin the sentences that carry legal
weight. If one fails because the wording moved, update the test and re-read the
page; if it fails because the sentence is gone, the page has become less honest.
"""
from unittest import mock

import pytest
from django.core.cache import cache

from tracker.models import SiteConfig

pytestmark = pytest.mark.django_db

GOOD_PW = 'Zx9-kq-testpass-77'


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def hosted(settings):
    settings.ROAMLY_HOSTED = True
    settings.LEGAL_OPERATOR_NAME = 'Test Operator'
    settings.LEGAL_GOVERNING_LAW = 'Maine, USA'
    return settings


def _page(client, url):
    r = client.get(url)
    assert r.status_code == 200
    # Collapse whitespace: the HTML wraps mid-sentence, the assertions shouldn't care.
    return ' '.join(r.content.decode().lower().split())


# ── which edition is served ─────────────────────────────────────────────────

def test_default_is_the_self_hosted_edition(client):
    privacy = _page(client, '/privacy/')
    terms = _page(client, '/terms/')
    assert 'not by the roamly project' in privacy
    assert 'not a party to these terms' in terms
    # The hosted promises must not leak onto someone else's instance.
    assert 'adults only' not in privacy
    assert 'at least 18' not in terms


def test_hosted_edition_is_served_when_enabled(client, hosted):
    privacy = _page(client, '/privacy/')
    terms = _page(client, '/terms/')
    assert 'test operator' in privacy and 'test operator' in terms
    assert 'maine, usa' in terms
    assert 'at least 18' in terms


def test_hosted_privacy_does_not_overstate_security(client, hosted):
    privacy = _page(client, '/privacy/')
    assert 'not encrypted at rest' in privacy
    assert 'operator can read everything' in privacy
    assert 'shared' in privacy
    assert 'cloudflare' in privacy


def test_self_hosted_privacy_does_not_claim_encryption(client):
    assert 'does not encrypt the database' in _page(client, '/privacy/')


def test_hosted_pages_fall_back_when_operator_unset(client, settings):
    settings.ROAMLY_HOSTED = True
    settings.LEGAL_OPERATOR_NAME = ''
    settings.LEGAL_GOVERNING_LAW = ''
    assert 'the operator of this service' in _page(client, '/terms/')
    assert 'where the operator resides' in _page(client, '/terms/')


def test_notices_page_names_the_license_and_data_credits(client):
    notices = _page(client, '/notices/')
    assert 'gnu affero general public license' in notices
    assert 'geonames' in notices and 'openstreetmap' in notices


# ── retention on the page is the retention in force ─────────────────────────

def test_privacy_states_the_configured_log_retention(client):
    cfg = SiteConfig.load()
    cfg.access_log_retention_days = 7
    cfg.event_log_retention_days = 0
    cfg.save()
    privacy = _page(client, '/privacy/')
    assert '7 days' in privacy
    assert 'no automatic deletion is set' in privacy


# ── hosted signup: the age and terms gate ───────────────────────────────────

def _signup(client, accept=None, **extra):
    data = {'username': 'newbie', 'password1': GOOD_PW, 'password2': GOOD_PW}
    if accept:
        data['accept_terms'] = '1'
    data.update(extra)
    return client.post('/signup/', data)


def test_hosted_signup_shows_the_checkbox(client, hosted):
    assert 'name="accept_terms"' in client.get('/signup/').content.decode()


def test_self_hosted_signup_has_no_checkbox(client):
    assert 'name="accept_terms"' not in client.get('/signup/').content.decode()


def test_hosted_signup_refused_without_the_box(client, hosted, django_user_model):
    r = _signup(client, accept=False)
    assert r.status_code == 200
    assert not django_user_model.objects.filter(username='newbie').exists()
    assert '18 or older' in r.content.decode()


def test_hosted_signup_records_the_accepted_version(client, hosted, django_user_model):
    with mock.patch('tracker.views._log_action') as log:
        r = _signup(client, accept=True)
    assert r.status_code == 302
    assert django_user_model.objects.filter(username='newbie').exists()
    signup_calls = [c for c in log.call_args_list if c.args[1] == 'signup']
    assert signup_calls, 'signup was not logged'
    assert f'terms={hosted.LEGAL_VERSION}' in signup_calls[0].kwargs['description']


def test_hosted_signup_acceptance_survives_email_verification(client, hosted, django_user_model):
    hosted.EMAIL_ENABLED = True
    with mock.patch('tracker.views.send_code_email'):
        r = _signup(client, accept=True, email='n@example.com')
    assert r.status_code == 302
    pending = client.session['pending_verify']
    assert pending['terms'].startswith('terms=')


def test_self_hosted_signup_needs_no_checkbox(client, django_user_model):
    r = _signup(client, accept=False)
    assert r.status_code == 302
    assert django_user_model.objects.filter(username='newbie').exists()


# ── the outbound-request schedule names what the code actually calls ────────

@pytest.mark.parametrize('edition', ['selfhosted', 'hosted'])
def test_privacy_schedule_names_every_outbound_service(client, settings, edition):
    settings.ROAMLY_HOSTED = edition == 'hosted'
    privacy = _page(client, '/privacy/')
    # Road snapping sends coordinates to Mapbox/OSRM, boundary import calls
    # geoBoundaries, and map styles fetch label fonts from MapLibre's server.
    # Each was missing from the policy once; keep them listed.
    for needle in ('road-snapping', 'geoboundaries', 'demotiles.maplibre.org',
                   'open-meteo', 'overpass', 'firebase', 'searxng', 'brave search', 'tavily'):
        assert needle in privacy, needle


@pytest.mark.parametrize('edition', ['selfhosted', 'hosted'])
def test_privacy_is_numbered_in_legal_form(client, settings, edition):
    settings.ROAMLY_HOSTED = edition == 'hosted'
    page = client.get('/privacy/').content.decode()
    assert 'class="legal-doc"' in page
    assert '<span class="cn">1.1</span>' in page
    assert 'Schedule 1' in page and 'Schedule 2' in page


@pytest.mark.parametrize('use_hosted', [False, True])
def test_privacy_describes_referrers_and_the_upload_log(client, settings, use_hosted):
    settings.ROAMLY_HOSTED = use_hosted
    privacy = _page(client, '/privacy/')
    assert 'never its address or search terms' in privacy or 'never the page address or search terms' in privacy
    assert 'upload log' in privacy
    assert 'utm_source' in privacy


@pytest.mark.parametrize('use_hosted', [False, True])
def test_privacy_describes_battery_logging(client, settings, use_hosted):
    settings.ROAMLY_HOSTED = use_hosted
    privacy = _page(client, '/privacy/')
    assert 'log battery use' in privacy and 'battery snapshots' in privacy
    assert 'include other apps' in privacy and 'usage access' in privacy and 'inside an app' in privacy
