"""Each logged request is classified: bot or browser, where it came from, probe."""
import pytest

from tracker import client_classify as cc

GPTBOT = 'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)'
CLAUDEBOT = 'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)'
GOOGLEBOT_MOBILE = ('Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36 '
                    '(compatible; Googlebot/2.1; +http://www.google.com/bot.html)')
CHROME = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
          'Chrome/131.0.0.0 Safari/537.36')
SAFARI_IOS = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 '
              '(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')
HEADLESS = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
            'HeadlessChrome/120.0.0.0 Safari/537.36')


@pytest.mark.parametrize('ua, kind, name, category', [
    (GPTBOT, 'bot', 'GPTBot', 'ai'),
    (CLAUDEBOT, 'bot', 'ClaudeBot', 'ai'),
    (GOOGLEBOT_MOBILE, 'bot', 'Googlebot', 'search'),
    ('Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)', 'bot', 'AhrefsBot', 'seo'),
    ('facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)', 'bot', 'Facebook', 'social'),
    ('Mozilla/5.0 zgrab/0.x', 'bot', 'zgrab', 'scanner'),
    ('Mozilla/5.0 (compatible; FooCrawler/1.0)', 'bot', 'FooCrawler', 'other'),
    ('curl/8.5.0', 'script', 'curl', ''),
    ('python-requests/2.32.3', 'script', 'python-requests', ''),
    ('okhttp/4.12.0', 'script', 'okhttp', ''),
    (HEADLESS, 'script', 'Headless Chrome', ''),
    ('', 'script', 'Empty User-Agent', ''),
    ('Owntracks-Android/2.4.12', 'app', 'OwnTracks', ''),
    (CHROME, 'browser', '', ''),
    (SAFARI_IOS, 'browser', '', ''),
])
def test_user_agents_are_classified(ua, kind, name, category):
    assert cc.classify_client(ua) == (kind, name, category)


def test_the_app_header_and_tracker_paths_win_over_the_user_agent():
    assert cc.classify_client('okhttp/4.12.0', 'app') == ('app', 'Roamly app', '')
    assert cc.classify_client('', '', '/api/hw/upload/')[:2] == ('app', 'Roamly tracker')


@pytest.mark.parametrize('path', [
    '/wp-login.php', '/.env', '/.git/config', '/xmlrpc.php', '/cgi-bin/luci',
    '/backup.sql', '/a/../../etc/passwd', '/phpmyadmin/', '/vendor/phpunit/x',
])
def test_scanner_paths_are_probes(path):
    assert cc.is_probe(path)


@pytest.mark.parametrize('path', [
    '/', '/map/', '/admin/', '/admin-panel/', '/api/push/batch/', '/api/locations/12/delete/',
    '/robots.txt', '/sitemap.xml', '/settings/', '/share/abc/', '/data/', '/.well-known/assetlinks.json',
])
def test_roamly_paths_are_not_probes(path):
    assert not cc.is_probe(path)


@pytest.mark.parametrize('referer, domain, category', [
    ('https://www.google.com/search?q=secret', 'google.com', 'search'),
    ('https://news.ycombinator.com/item?id=1', 'news.ycombinator.com', 'community'),
    ('https://t.co/abc', 't.co', 'social'),
    ('https://chatgpt.com/', 'chatgpt.com', 'ai'),
    ('android-app://com.google.android.gm/', 'app:com.google.android.gm', 'app'),
    ('https://roamly.example/map/', '', 'direct'),
    ('https://www.roamly.example/map/', '', 'direct'),
    ('', '', 'direct'),
    ('https://blog.example.org/post', 'blog.example.org', 'other'),
])
def test_referrer_keeps_only_an_external_host(referer, domain, category):
    got = cc.referrer_domain(referer, 'roamly.example:443')
    assert got == domain
    assert cc.referrer_category(got) == category


@pytest.mark.django_db
def test_middleware_logs_the_classification(client, monkeypatch):
    rows = []
    monkeypatch.setattr('tracker.log_writer.enqueue_access', lambda **kw: rows.append(kw))
    client.get('/robots.txt?utm_source=newsletter&key=SECRET', HTTP_USER_AGENT=GPTBOT,
               HTTP_REFERER='https://www.google.com/search?q=roamly')
    client.get('/wp-login.php', HTTP_USER_AGENT='curl/8.5.0')
    client.get('/', HTTP_USER_AGENT=CHROME, HTTP_X_ROAMLY_VERSION='1.52.0')

    robots, probe, home = rows
    assert robots['path'] == '/robots.txt'  # no longer skipped: crawlers start here
    assert (robots['client_kind'], robots['client_name'], robots['bot_category']) == ('bot', 'GPTBot', 'ai')
    assert robots['referrer_domain'] == 'google.com'
    assert robots['utm_source'] == 'newsletter'
    assert 'SECRET' not in repr(robots)
    assert robots['route'] == 'robots.txt'
    assert probe['probe'] is True and probe['client_name'] == 'curl' and probe['route'] == ''
    assert home['client_kind'] == 'browser' and home['probe'] is False
    assert home['app_version'] == '1.52.0'
