"""One-command backup-server setup (tracker/ha/pairing.py, pairclient.py)."""
import base64
import json
import os
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.test import RequestFactory
from django.utils import timezone

from tracker.ha import crypto, pairclient, pairing, views
from tracker.models import HANodeConfig, UserProfile

pytestmark = pytest.mark.django_db

TOKEN = 'eyJ' + 'a' * 80
FORM = {'mode': 'connector', 'public_url': 'https://example.com', 'main_url': 'https://primary.example.com',
        'backup_url': 'https://backup.example.com', 'main_tunnel_token': TOKEN}


@pytest.fixture(autouse=True)
def primary(monkeypatch, settings):
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'primary')
    monkeypatch.setenv('HA_SYNC_SECRET', 's' * 64)
    monkeypatch.setenv('SECRET_KEY', 'the-secret-key')
    monkeypatch.setenv('EMAIL_HOST', 'smtp.example.com')
    monkeypatch.setenv('EMAIL_HOST_PASSWORD', 'p@ss word')
    monkeypatch.setattr('tracker.ha.alerts._send', lambda *a, **k: True)
    settings.ALLOWED_HOSTS = ['example.com', 'primary.example.com']
    cache.clear()


def test_the_bundle_carries_what_the_backup_needs():
    bundle, backup, mode, warnings = pairing.build_bundle(FORM)
    env = bundle['env']
    assert mode == 'connector' and backup == 'https://backup.example.com'
    assert env['HA_SYNC_SECRET'] == 's' * 64 and env['SECRET_KEY'] == 'the-secret-key'
    assert env['EMAIL_HOST'] == 'smtp.example.com' and env['EMAIL_HOST_PASSWORD'] == 'p@ss word'
    assert env['ROAMLY_MAIN_TUNNEL_TOKEN'] == TOKEN
    assert env['ROAMLY_HA_ROLE'] == 'standby' and env['COMPOSE_PROFILES'] == 'connector'
    assert 'backup.example.com' in env['ALLOWED_HOSTS'] and 'example.com' in env['ALLOWED_HOSTS']
    assert 'DATABASE_URL' not in env and 'POSTGRES_PASSWORD' not in env
    assert bundle['node']['peer_url'] == 'https://primary.example.com'
    assert set(bundle['files']) == {'docker-compose.yml', 'docker-compose.standby.yml'}
    assert warnings == [] or all('EMAIL' in w for w in warnings)


@pytest.mark.parametrize('change,msg', [
    ({'main_tunnel_token': ''}, "main tunnel's token"),
    ({'main_tunnel_token': 'short'}, 'does not look like'),
    ({'backup_url': 'https://example.com'}, 'hostname of its own'),
    ({'mode': 'dns', 'main_url': 'https://example.com'}, 'hostname of its own'),
    ({'backup_url': 'ftp://x'}, 'address like'),
])
def test_bad_forms_are_refused(change, msg):
    with pytest.raises(pairing.PairingError, match=msg):
        pairing.build_bundle(dict(FORM, **change))


def test_a_weak_secret_blocks_pairing(monkeypatch):
    monkeypatch.setenv('HA_SYNC_SECRET', 'short')
    with pytest.raises(pairing.PairingError, match='too short'):
        pairing.build_bundle(FORM)


def test_the_code_is_never_stored_and_the_bundle_is_collected_once():
    code, _ = pairing.create(FORM, by='admin')
    # Nothing on this node changes until the backup collects its settings.
    assert HANodeConfig.load().peer_url == ''
    stored = json.dumps(HANodeConfig.load().pairing)
    assert code not in stored and 'the-secret-key' not in stored and TOKEN not in stored
    lookup, _ = crypto.pairing_keys(code)
    assert pairing.redeem('0' * 64) is None
    blob = pairing.redeem(lookup)
    bundle = json.loads(crypto.open_bundle(code, blob))
    assert bundle['env']['SECRET_KEY'] == 'the-secret-key'
    assert pairing.redeem(lookup) is None   # once only
    assert HANodeConfig.load().peer_url == 'https://backup.example.com'


def test_an_expired_pairing_is_refused():
    code, _ = pairing.create(FORM)
    p = HANodeConfig.load().pairing
    p['expires'] = (timezone.now() - timedelta(seconds=1)).isoformat()
    HANodeConfig.objects.filter(pk=1).update(pairing=p)
    assert pairing.redeem(crypto.pairing_keys(code)[0]) is None


def test_the_pair_endpoint_limits_guessing():
    rf = RequestFactory()
    for _ in range(views._PAIR_LIMIT):
        resp = views.pair(rf.post('/api/ha/pair/', json.dumps({'id': 'x'}), content_type='application/json'))
        assert resp.status_code == 404
    resp = views.pair(rf.post('/api/ha/pair/', json.dumps({'id': 'x'}), content_type='application/json'))
    assert resp.status_code == 429


def test_pairclient_writes_a_private_env(tmp_path):
    bundle, *_ = pairing.build_bundle(FORM)
    pairclient.write(str(tmp_path), bundle)
    env = (tmp_path / '.env').read_text()
    assert oct(os.stat(tmp_path / '.env').st_mode)[-3:] == '600'
    assert "EMAIL_HOST_PASSWORD='p@ss word'" in env
    assert 'POSTGRES_PASSWORD=' in env
    assert (tmp_path / 'docker-compose.standby.yml').is_file()
    assert json.loads((tmp_path / 'data' / 'ha' / 'node.json').read_text())['failover_mode'] == 'connector'
    # Re-pairing keeps the database password the data folder was made with.
    first = [line for line in env.splitlines() if line.startswith('POSTGRES_PASSWORD=')]
    pairclient.write(str(tmp_path), bundle)
    again = [line for line in (tmp_path / '.env').read_text().splitlines() if line.startswith('POSTGRES_PASSWORD=')]
    assert first == again


def test_the_setup_script_is_served_with_version_and_address():
    from roamly import __version__
    resp = views.setup_script(RequestFactory().get('/ha/setup.sh', HTTP_HOST='primary.example.com'))
    text = resp.content.decode()
    assert resp.status_code == 200
    assert f'ROAMLY_VERSION="{__version__}"' in text
    assert 'http://primary.example.com' in text and '__MAIN_URL__' not in text


def test_bundle_round_trip_through_seal():
    bundle, *_ = pairing.build_bundle(FORM)
    blob = crypto.seal_bundle('code-123', json.dumps(bundle).encode())
    assert b'the-secret-key' not in blob and base64.b64encode(blob)


# ── the setup screen's first step ─────────────────────────────────────────────

@pytest.fixture
def admin(client, django_user_model):
    u = django_user_model.objects.create_user('ada', password='x')
    UserProfile.objects.update_or_create(user=u, defaults={'is_admin': True})
    client.force_login(u)
    client.defaults['HTTP_HOST'] = 'example.com'   # the fixture's ALLOWED_HOSTS
    return client


def test_env_check_tells_a_missing_compose_line_from_a_missing_env_line(monkeypatch):
    # Not listed in docker-compose.yml: the container never gets the variable.
    monkeypatch.delenv('ROAMLY_HA_ROLE')
    monkeypatch.delenv('HA_SYNC_SECRET')
    assert pairing.env_check() == {'role': 'absent', 'secret': 'absent'}
    # Listed as NAME=${NAME:-} but not in .env: it arrives blank.
    monkeypatch.setenv('ROAMLY_HA_ROLE', '')
    monkeypatch.setenv('HA_SYNC_SECRET', '')
    assert pairing.env_check() == {'role': 'empty', 'secret': 'empty'}
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'main')
    monkeypatch.setenv('HA_SYNC_SECRET', 'short')
    assert pairing.env_check() == {'role': 'wrong', 'secret': 'short'}
    monkeypatch.setenv('ROAMLY_HA_ROLE', 'primary')
    monkeypatch.setenv('HA_SYNC_SECRET', 's' * 32)
    assert pairing.env_check() == {'role': 'ok', 'secret': 'ok'}


def test_the_suggested_secret_does_not_change_between_polls(admin, monkeypatch):
    monkeypatch.delenv('ROAMLY_HA_ROLE')
    monkeypatch.delenv('HA_SYNC_SECRET')
    first = admin.get('/api/site/ha/').json()['pairing']
    second = admin.get('/api/site/ha/').json()['pairing']
    assert len(first['suggested_secret']) == 64
    assert first['suggested_secret'] == second['suggested_secret']
    assert first['env'] == {'role': 'absent', 'secret': 'absent'}


def test_no_secret_is_suggested_once_one_arrived(admin, monkeypatch):
    monkeypatch.delenv('ROAMLY_HA_ROLE')
    p = admin.get('/api/site/ha/').json()['pairing']
    assert p['env'] == {'role': 'absent', 'secret': 'ok'} and p['problem']
    assert p['suggested_secret'] == ''


def test_the_setup_screen_renders(admin):
    page = admin.get('/admin-panel/')
    assert page.status_code == 200
    html = page.content.decode()
    assert all(f'id="ha-step-{n}"' in html for n in (1, 2, 3))
