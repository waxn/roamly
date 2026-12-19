"""The admin panel's Bots, Traffic, Uploads, Security and Performance tabs."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone

from tracker.models import AccessLog, ActionLog, UploadBatch, UserProfile

pytestmark = pytest.mark.django_db

ENDPOINTS = ['bots', 'traffic', 'uploads', 'security', 'performance']


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin(client):
    user = User.objects.create_user('diagadmin', password='pw-admin-1')
    UserProfile.objects.update_or_create(user=user, defaults={'is_admin': True})
    client.force_login(user)
    return client


def _log(**kw):
    defaults = dict(ip_address='203.0.113.9', path='/', method='GET', status_code=200,
                    response_ms=20, timestamp=timezone.now() - timedelta(minutes=5))
    defaults.update(kw)
    return AccessLog.objects.create(**defaults)


@pytest.mark.parametrize('name', ENDPOINTS + ['upload-batches'])
def test_non_admins_are_refused(client, name):
    user = User.objects.create_user('plain', password='pw-plain-1')
    client.force_login(user)
    assert client.get(f'/api/admin/{name}/').status_code == 403


@pytest.mark.parametrize('name', ENDPOINTS)
def test_every_tab_answers_on_an_empty_log(admin, name):
    for rng in ('24h', '7d', '30d', 'all', 'bogus'):
        r = admin.get(f'/api/admin/{name}/?range={rng}')
        assert r.status_code == 200, (name, rng, r.content[:300])


def test_bots_tab_counts_bots_and_robots(admin):
    _log(client_kind='bot', client_name='GPTBot', bot_category='ai', path='/robots.txt')
    _log(client_kind='bot', client_name='GPTBot', bot_category='ai', path='/')
    _log(client_kind='browser')
    _log()  # logged before classification
    d = admin.get('/api/admin/bots/').json()
    assert d['bot_requests'] == 2
    assert d['ai_requests'] == 2
    assert d['robots_fetches'] == 1
    assert d['unclassified'] == 1
    assert d['bot_share'] == pytest.approx(66.7)
    assert d['top_bots'][0]['client_name'] == 'GPTBot'
    assert {p['path'] for p in d['top_bots'][0]['top_paths']} == {'/robots.txt', '/'}


def test_traffic_tab_groups_referrers(admin):
    _log(client_kind='browser', referrer_domain='google.com')
    _log(client_kind='browser', referrer_domain='news.ycombinator.com', path='/docs/')
    _log(client_kind='browser')
    _log(client_kind='browser', path='/api/locations/')   # API calls are not page views
    _log(client_kind='bot', client_name='GPTBot', referrer_domain='google.com')
    d = admin.get('/api/admin/traffic/').json()
    assert d['page_views'] == 3
    assert d['external_visits'] == 2
    cats = {c['category']: c['count'] for c in d['categories']}
    assert cats == {'direct': 1, 'search': 1, 'community': 1}
    assert {lp['path'] for lp in d['landing_pages']} == {'/', '/docs/'}


def test_uploads_tab_and_list(admin):
    user = User.objects.get(username='diagadmin')
    now = timezone.now()
    UploadBatch.objects.create(user=user, endpoint='batch', devices='p1', submitted=10, stored=8,
                               duplicates=1, rejected=1, status_code=200, response_ms=40,
                               newest_point=now - timedelta(minutes=3), timestamp=now - timedelta(minutes=1))
    UploadBatch.objects.create(user=None, endpoint='batch', status_code=401, timestamp=now)
    d = admin.get('/api/admin/uploads/').json()
    assert (d['batches'], d['failed'], d['stored'], d['duplicates'], d['rejected']) == (2, 1, 8, 1, 1)
    assert d['median_lag_s'] == 120
    dev = next(x for x in d['devices'] if x['devices'] == 'p1')
    assert dev['username'] == 'diagadmin' and dev['points'] == 8 and dev['max_lag_s'] == 120

    rows = admin.get('/api/admin/upload-batches/?failed=1').json()
    assert rows['total'] == 2   # the 401 and the batch with a rejected point
    assert admin.get('/api/admin/upload-batches/?user=diag').json()['total'] == 1


def test_security_tab_scores_offenders(admin):
    _log(ip_address='198.51.100.7', path='/.env', probe=True, status_code=404, client_kind='script', client_name='curl')
    _log(ip_address='198.51.100.7', path='/api/push/batch/', status_code=401)
    _log(ip_address='192.0.2.1', status_code=429)
    ActionLog.objects.create(action='login_fail', ip_address='198.51.100.7', timestamp=timezone.now())
    d = admin.get('/api/admin/security/').json()
    assert (d['probes'], d['bad_keys'], d['rate_limited'], d['login_fails']) == (1, 1, 1, 1)
    top = d['offenders'][0]
    assert top['ip'] == '198.51.100.7'
    assert top['score'] == 3 + 3 + 1
    assert d['probed_paths'][0]['path'] == '/.env'


def test_performance_tab_groups_by_route(admin):
    for ms in range(1, 21):
        _log(route='api/locations/<int:location_id>/', path=f'/api/locations/{ms}/', response_ms=ms * 10,
             status_code=500 if ms == 20 else 200, client_kind='browser',
             user_agent='Mozilla/5.0 (Windows NT 10.0) Chrome/131.0 Safari/537.36')
    _log(client_kind='app', client_name='Roamly app', app_version='1.53.0', route='api/push/batch/')
    d = admin.get('/api/admin/performance/').json()
    slow = d['slow_routes'][0]
    assert slow['route'] == 'api/locations/<int:location_id>/'
    assert slow['n'] == 20 and slow['errors'] == 1 and slow['max_ms'] == 200
    assert 180 <= slow['p95'] <= 200
    assert d['browsers'][0]['label'] == 'Chrome' and d['oses'][0]['label'] == 'Windows'
    assert d['app_versions'][0]['app_version'] == '1.53.0'
