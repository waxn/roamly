"""Login with TOTP, backup codes, and the login rate limit."""
import pyotp
import pytest
from django.core.cache import cache

from tracker.models import TOTPBackupCode, UserProfile
from tracker.views import _generate_totp_backup_codes

APP = {'HTTP_X_ROAMLY_CLIENT': 'app'}


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def totp_user(django_user_model):
    user = django_user_model.objects.create_user('totp_user', password='pw-123456')
    secret = pyotp.random_base32()
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.totp_secret = secret
    profile.totp_enabled = True
    profile.save()
    return user, secret


def _logged_in(client):
    return client.get('/api/devices/').status_code == 200


def _login(client, password='pw-123456'):
    return client.post('/login/', {'username': 'totp_user', 'password': password}, **APP)


@pytest.mark.django_db
def test_password_alone_does_not_log_a_totp_account_in(client, totp_user):
    r = _login(client)
    assert r.json()['status'] == 'totp_required'
    assert not _logged_in(client)
    assert client.post('/totp/', {'code': '000000'}, **APP).status_code == 400
    assert not _logged_in(client)


@pytest.mark.django_db
def test_a_current_totp_code_finishes_the_login(client, totp_user):
    user, secret = totp_user
    _login(client)
    r = client.post('/totp/', {'code': pyotp.TOTP(secret).now()}, **APP)
    assert r.json()['status'] == 'ok'
    assert _logged_in(client)


@pytest.mark.django_db
def test_a_backup_code_works_once(client, totp_user):
    user, _ = totp_user
    code = _generate_totp_backup_codes(user)[0]
    _login(client)
    assert client.post('/totp/', {'code': code}, **APP).json()['status'] == 'ok'
    assert TOTPBackupCode.objects.filter(user=user, used_at__isnull=False).count() == 1
    client.logout()
    _login(client)
    assert client.post('/totp/', {'code': code}, **APP).status_code == 400
    assert not _logged_in(client)


@pytest.mark.django_db
def test_totp_without_a_pending_login_is_refused(client, totp_user):
    _, secret = totp_user
    r = client.post('/totp/', {'code': pyotp.TOTP(secret).now()}, **APP)
    assert r.status_code == 400 and not _logged_in(client)


@pytest.mark.django_db
def test_repeated_wrong_passwords_hit_the_rate_limit(client, totp_user):
    statuses = [_login(client, password='wrong').status_code for _ in range(11)]
    assert 429 not in statuses[:10] and statuses[10] == 429
    # Even the right password is refused while limited.
    assert _login(client).status_code == 429


@pytest.mark.django_db
def test_repeated_wrong_totp_codes_hit_the_rate_limit(client, totp_user):
    _, secret = totp_user
    _login(client)
    statuses = [client.post('/totp/', {'code': '000000'}, **APP).status_code for _ in range(11)]
    assert statuses[10] == 429
    r = client.post('/totp/', {'code': pyotp.TOTP(secret).now()}, **APP)
    assert r.status_code == 429 and not _logged_in(client)
