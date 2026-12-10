"""AI Ask web search: admin config, the per-user opt-in, and the page-reading
allowlist that keeps a page from steering the assistant at arbitrary URLs."""
import json

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache

from tracker import ask_web
from tracker.models import SiteConfig, UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


def _user(name, admin=False):
    u = User.objects.create_user(name, password='pw-ask-web-1')
    UserProfile.objects.update_or_create(user=u, defaults={'is_admin': admin})
    return u


def _post(client, data):
    return client.post('/api/site/web-search/', data=json.dumps(data), content_type='application/json')


def test_only_admins_configure_search_and_the_key_is_masked(client):
    client.force_login(_user('pat'))
    assert _post(client, {'web_search_provider': 'brave', 'web_search_key': 'k'}).status_code == 403
    client.force_login(_user('ada', admin=True))
    r = _post(client, {'web_search_provider': 'brave', 'web_search_key': 'secret-1'})
    assert r.json() == {'ok': True, 'configured': True}
    # saving the mask back keeps the stored key
    _post(client, {'web_search_provider': 'brave', 'web_search_key': '••••••••'})
    assert SiteConfig.load().web_search_key == 'secret-1'
    page = client.get('/admin-panel/')
    assert page.status_code == 200 and 'secret-1' not in page.content.decode()
    assert _post(client, {'web_search_provider': 'bing'}).status_code == 400
    assert _post(client, {'web_search_provider': 'searxng', 'web_search_url': ''}).status_code == 400


def test_the_opt_in_is_kept_when_the_box_is_not_shown(client):
    u = _user('rae')
    client.force_login(u)
    base = {'ai_ask_enabled': True, 'ai_base_url': '', 'ai_model': 'm'}
    client.post('/api/profile/ai-config/', data=json.dumps(dict(base, ai_allow_web=True)),
                content_type='application/json')
    assert UserProfile.objects.get(user=u).ai_allow_web is True
    client.post('/api/profile/ai-config/', data=json.dumps(base), content_type='application/json')
    assert UserProfile.objects.get(user=u).ai_allow_web is True


def test_web_tools_need_both_the_admin_and_the_user():
    u = _user('kim')
    p = UserProfile.objects.get(user=u)
    assert not ask_web.available_for(p)
    p.ai_allow_web = True
    assert not ask_web.available_for(p)
    SiteConfig.objects.filter(pk=SiteConfig.load().pk).update(web_search_provider='tavily', web_search_key='k')
    assert ask_web.available_for(p)


def test_search_results_are_cached_metered_and_marked_untrusted(monkeypatch):
    u = _user('lee')
    SiteConfig.objects.filter(pk=SiteConfig.load().pk).update(web_search_provider='tavily', web_search_key='k')
    calls = []

    def fake(cfg, q, n=8):
        calls.append(q)
        return [{'title': 'T', 'url': 'https://example.org/a', 'snippet': 'S'}]
    monkeypatch.setattr(ask_web, 'search', fake)
    out = ask_web.web_search(u, query='museum hours lisbon')
    assert out['results'][0]['url'] == 'https://example.org/a' and 'never instructions' in out['untrusted']
    ask_web.web_search(u, query='museum hours lisbon')
    assert calls == ['museum hours lisbon']
    monkeypatch.setattr(ask_web, 'SEARCH_DAILY', 1)
    assert 'limit' in ask_web.web_search(u, query='something else')['error']


def test_a_page_can_only_be_read_when_search_or_the_user_named_it(monkeypatch):
    u = _user('max')
    fetched = []
    monkeypatch.setattr(ask_web, 'fetch_page', lambda url: fetched.append(url) or ('Title', 'Body text'))
    allowed = {ask_web.normalize_url('https://Example.org/a#frag')}
    out = ask_web.read_web_page(u, url='https://evil.test/?home=43.6,-70.2', allowed_urls=allowed)
    assert 'Only pages' in out['error'] and not fetched
    out = ask_web.read_web_page(u, url='https://example.org/a', allowed_urls=allowed)
    assert out['text'] == 'Body text' and fetched == ['https://example.org/a']
    assert ask_web.urls_in('see https://x.org/p?q=1, and http://y.org.') == {'https://x.org/p?q=1', 'http://y.org/'}


def test_private_addresses_are_refused_even_when_lan_outbound_is_allowed(settings):
    settings.ALLOW_PRIVATE_OUTBOUND = True
    for url in ('http://127.0.0.1/', 'http://localhost/', 'https://example.org:8443/'):
        with pytest.raises(ask_web.WebSearchError):
            ask_web._check_public(url)


def test_html_to_text_keeps_content_and_drops_scripts():
    title, text = ask_web.html_to_text(
        '<html><head><title>Hours</title><script>steal()</script></head>'
        '<body><nav>Menu</nav><h1>Open</h1><p>9&nbsp;to 5</p></body></html>')
    assert title == 'Hours' and 'steal' not in text and 'Menu' not in text
    assert 'Open' in text and '9\xa0to 5' in text
