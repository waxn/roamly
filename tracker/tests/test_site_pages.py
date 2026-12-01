"""Public site: the landing page and the quickstart/download page.

These pin what a visitor can act on: the sign-up and self-host calls to action,
the APK link, and above all the pasteable docker-compose.yml, which is the one
thing on the site that has to work when copied verbatim into an empty folder.
"""
import html
import re

import pytest
from django.core.cache import cache

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


def _compose_text(client):
    page = client.get('/get/').content.decode()
    m = re.search(r'<code id="compose">(.*?)</code>', page, re.S)
    assert m, 'compose panel missing from /get/'
    return html.unescape(re.sub(r'<[^>]+>', '', m.group(1)))


# ── landing ─────────────────────────────────────────────────────────────────

def test_landing_offers_signup_and_selfhost_to_visitors(client):
    r = client.get('/')
    body = r.content.decode()
    assert r.status_code == 200
    assert 'href="/signup/"' in body
    assert 'href="/get/"' in body
    assert 'Create an account' in body
    # Anonymous responses stay cacheable and never share a logged-in variant.
    assert 'public' in r['Cache-Control']
    assert 'Cookie' in r['Vary']


def test_landing_for_a_signed_in_user_opens_the_map(client, django_user_model):
    django_user_model.objects.create_user('walker', password='x')
    client.login(username='walker', password='x')
    r = client.get('/')
    assert 'Open your map' in r.content.decode()
    assert 'Cache-Control' not in r or 'public' not in r['Cache-Control']


def test_landing_data_section_follows_the_edition(client, settings):
    settings.ROAMLY_HOSTED = False
    assert 'the server you run' in client.get('/').content.decode()
    cache.clear()
    settings.ROAMLY_HOSTED = True
    page = client.get('/').content.decode()
    assert 'the operator can read everything' in page.lower()
    assert 'the server you run' not in page


def test_landing_states_no_analytics_on_a_default_instance(client):
    # The template drops this claim when an operator script is configured
    # (same rule the privacy pages follow); a default instance has none.
    assert 'it runs no analytics' in client.get('/').content.decode()



def test_landing_shows_this_servers_totals_only_when_it_has_some(client):
    # The "on this server" half of the fork states the instance's real totals,
    # read from the site_stats cache; an empty server says nothing at all.
    cache.set('site_stats', {'site_total_points': 1204881, 'site_total_cities': 38,
                             'site_total_meters': 0}, 60)
    page = client.get('/').content.decode()
    assert '1,204,881' in page and 'points so far' in page
    cache.set('site_stats', {'site_total_points': 0, 'site_total_cities': 0,
                             'site_total_meters': 0}, 60)
    assert 'points so far' not in client.get('/').content.decode()

# ── quickstart ──────────────────────────────────────────────────────────────

def test_get_page_serves_and_links_the_apk(client):
    r = client.get('/get/')
    body = r.content.decode()
    assert r.status_code == 200
    assert 'href="/api/mobile/apk/"' in body
    assert 'github.com/waxn/roamly/releases' in body


def test_compose_file_is_complete_and_self_contained(client):
    compose = _compose_text(client)
    for service in ('  db:', '  redis:', '  web:'):
        assert service in compose
    assert 'image: waxn/roamly:latest' in compose
    assert 'image: postgis/postgis:16-3.5' in compose
    # The database URL is built from the one password in .env.
    assert 'postgis://roamly:${POSTGRES_PASSWORD}@db:5432/roamly' in compose
    assert 'SECRET_KEY: ${SECRET_KEY}' in compose
    # web must wait for a healthy database or `migrate` races Postgres on boot.
    assert 'condition: service_healthy' in compose
    assert 'migrate --noinput' in compose and 'collectstatic --noinput' in compose
    assert 'gunicorn roamly.wsgi:application' in compose


def test_compose_file_does_not_mount_over_the_images_code(client):
    # An empty host folder bind-mounted onto tracker/migrations hides the
    # image's own migrations, and `migrate` then creates no tables.
    compose = _compose_text(client)
    assert 'tracker/migrations' not in compose
    assert ':/app/tracker' not in compose
    assert './media:/app/media' in compose


def test_every_variable_the_compose_file_reads_is_set_by_the_env_recipe(client):
    page = client.get('/get/').content.decode()
    env = html.unescape(re.search(r'<code id="env-cmd">(.*?)</code>', page, re.S).group(1))
    compose = _compose_text(client)
    required = set(re.findall(r'\$\{([A-Z_]+)\}', compose))  # no :- default
    assert required == {'POSTGRES_PASSWORD', 'SECRET_KEY'}
    for name in required:
        assert f'{name}=' in env


def test_get_page_is_in_the_sitemap_and_not_blocked(client):
    assert '/get/' in client.get('/sitemap.xml').content.decode()
    assert 'Disallow: /get/' not in client.get('/robots.txt').content.decode()


def test_public_pages_have_one_h1_and_a_skip_link(client):
    for url in ('/', '/get/'):
        body = client.get(url).content.decode()
        assert body.count('<h1') == 1, url
        assert 'class="skip"' in body, url
        assert '<main id="main"' in body, url
