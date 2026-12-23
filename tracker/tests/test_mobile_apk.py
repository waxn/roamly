"""The APK cache only ever holds a complete, matching download."""
import hashlib
import io
import os

import pytest
from django.core.cache import cache

from tracker import views

pytestmark = pytest.mark.django_db

APK = b'PK\x03\x04' + b'a' * 1000


@pytest.fixture(autouse=True)
def _env(settings, tmp_path, monkeypatch):
    settings.MEDIA_ROOT = str(tmp_path)
    cache.clear()


def _release(monkeypatch, body, size, digest=''):
    monkeypatch.setattr(views, '_fetch_latest_mobile_release', lambda force=False, test=False: {
        'version_name': '1.0.0', 'asset_url': 'https://github.com/x/y.apk',
        'size': size, 'digest': digest})

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(views.urllib.request, 'urlopen', lambda req, timeout=0: Resp(body))


def _apk_dir(settings):
    return os.path.join(settings.MEDIA_ROOT, 'apk')


def test_a_short_download_is_not_cached(client, settings, monkeypatch):
    _release(monkeypatch, APK[:500], len(APK))
    assert client.get('/api/mobile/apk/').status_code == 502
    assert os.listdir(_apk_dir(settings)) == []


def test_a_digest_mismatch_is_not_cached(client, settings, monkeypatch):
    _release(monkeypatch, APK, len(APK), 'sha256:' + '0' * 64)
    assert client.get('/api/mobile/apk/').status_code == 502
    assert os.listdir(_apk_dir(settings)) == []


def test_a_matching_download_is_cached_and_served(client, settings, monkeypatch):
    _release(monkeypatch, APK, len(APK), 'sha256:' + hashlib.sha256(APK).hexdigest())
    r = client.get('/api/mobile/apk/')
    assert r.status_code == 200 and b''.join(r.streaming_content) == APK
    assert os.listdir(_apk_dir(settings)) == ['roamly-1.0.0.apk']
