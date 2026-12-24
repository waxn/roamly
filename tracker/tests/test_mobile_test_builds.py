"""Test builds reach only the phones that ask for them (`?test=1`)."""
import io
import json

import pytest
from django.core.cache import cache

from tracker import views


def gh(version, *, prerelease=False, draft=False, apk=True, prefix='mobile-v'):
    name = f'Roamly{version}.apk'
    return {
        'tag_name': prefix + version, 'prerelease': prerelease, 'draft': draft, 'body': f'notes {version}',
        'assets': [{'name': name, 'size': 5, 'browser_download_url': f'https://github.com/x/{name}'}] if apk else [],
    }


STABLE = gh('1.54.0')
RC1 = gh('1.55.0-rc1', prerelease=True)


@pytest.fixture
def github(monkeypatch):
    """A fake GitHub: set `.releases`; `.urls` records what was asked."""
    class Fake:
        releases = [RC1, STABLE]
        urls = []
        down = False

        def open(self, req, timeout=0):
            self.urls.append(req.full_url)
            if self.down:
                raise OSError('GitHub is down')
            if req.full_url.endswith('/releases/latest'):
                body = next(r for r in self.releases if not r['prerelease'] and not r['draft'])
            else:
                body = self.releases
            return io.BytesIO(json.dumps(body).encode())

    fake = Fake()
    fake.urls = []
    monkeypatch.setattr(views.urllib.request, 'urlopen', fake.open)
    cache.clear()
    yield fake
    cache.clear()


def version(rf, query=''):
    return json.loads(views.mobile_version_check(rf.get('/api/mobile/version/' + query)).content)


def test_only_a_phone_that_asks_is_offered_a_test_build(rf, github):
    # Both orders: neither answer may leak into the other through the cache.
    for queries in (['', '?test=1', ''], ['?test=1', '', '?test=1']):
        cache.clear()
        for q in queries:
            got = version(rf, q)
            assert got['version_name'] == ('1.55.0-rc1' if q else '1.54.0')
            assert got['download_url'] == '/api/mobile/apk/' + q


@pytest.mark.django_db   # closing the response sends request_finished, which checks the connection
def test_the_download_matches_the_offer(rf, github, settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT = str(tmp_path)
    fetched = []

    def open_(req, timeout=0):
        if req.full_url.endswith('.apk'):
            fetched.append(req.full_url)
            return io.BytesIO(b'PK\x03\x04a')
        return github.open(req, timeout)
    monkeypatch.setattr(views.urllib.request, 'urlopen', open_)
    for q, name in (('', 'Roamly1.54.0.apk'), ('?test=1', 'Roamly1.55.0-rc1.apk')):
        response = views.mobile_download_apk(rf.get('/api/mobile/apk/' + q))
        assert response.status_code == 200
        response.close()
        assert fetched[-1].endswith(name)


@pytest.mark.parametrize('releases, expected', [
    ([gh('1.55.0'), gh('1.55.0-rc2', prerelease=True)], '1.55.0'),           # the final beats its test builds
    ([gh('1.55.0-rc9', prerelease=True), gh('1.55.0-rc10', prerelease=True)], '1.55.0-rc10'),
    ([gh('1.54.1'), gh('1.55.0-rc1', prerelease=True)], '1.55.0-rc1'),       # by version, not by date
    ([gh('1.9.0'), gh('1.10.0')], '1.10.0'),
    ([gh('2.0.0', prefix='v'), STABLE], '1.54.0'),                           # a server release
    ([gh('1.56.0-rc1', prerelease=True, draft=True), STABLE], '1.54.0'),
    ([gh('1.56.0-rc1', prerelease=True, apk=False), STABLE], '1.54.0'),      # its APK is still building
    ([gh('nightly', prerelease=True), STABLE], '1.54.0'),
])
def test_the_newest_build_wins(releases, expected):
    assert views._newest_mobile_release(releases)['version_name'] == expected


def test_no_builds_at_all(rf, github):
    github.releases = []
    assert views.mobile_version_check(rf.get('/api/mobile/version/?test=1')).status_code == 503


def test_answers_are_cached(rf, github):
    version(rf, '?test=1')
    version(rf, '?test=1')
    assert len(github.urls) == 1
    cache.clear()
    github.down = True
    for _ in range(2):
        assert views.mobile_version_check(rf.get('/api/mobile/version/?test=1')).status_code == 503
    assert len(github.urls) == 2
