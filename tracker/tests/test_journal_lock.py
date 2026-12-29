"""Journal lock: an opt-in PIN / phone unlock in front of journals.

The lock is per account; an unlock is per session and lapses after 15 idle
minutes. These tests pin the rules that make it a lock rather than a curtain:
every journal API answers 423 while locked, a PIN change relocks every
session, a phone approval unlocks only the browser that asked (once), and the
Ask tools never read a journal while the session is locked.
"""
import json
from datetime import date, timedelta
from unittest import mock

import pyotp
import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from tracker import journal_lock as jl
from tracker.models import (JournalEntry, JournalLockDevice, JournalUnlockGrant,
                            JournalUnlockRequest, UserProfile)

pytestmark = pytest.mark.django_db

JSON = 'application/json'
PIN = '4826'


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('linus', password='pw-123456',
                                              email='linus@example.com')
    UserProfile.objects.get_or_create(user=u)
    JournalEntry.objects.create(user=u, date=date(2026, 11, 20), title='Secret', body='private')
    return u


@pytest.fixture
def client_in(client, user):
    client.force_login(user)
    return client


def _post(client, url, body=None, **extra):
    return client.post(url, data=json.dumps(body or {}), content_type=JSON, **extra)


def _lock(client, pin=PIN):
    r = _post(client, '/api/journals/lock/setup/', {'password': 'pw-123456', 'pin': pin})
    assert r.status_code == 200, r.content
    return r


GATED = [
    ('get', '/api/journals/'),
    ('get', '/api/journals/stats/'),
    ('get', '/api/journals/search/?q=secret'),
    ('get', '/api/journals/2026-11-20/'),
    ('post', '/api/journals/2026-11-20/save/'),
    ('post', '/api/journals/2026-11-20/delete/'),
]


def test_lock_off_by_default(client_in):
    assert client_in.get('/api/journals/2026-11-20/').status_code == 200
    state = client_in.get('/api/journals/lock/').json()
    assert state['enabled'] is False and state['unlocked'] is True


@pytest.mark.parametrize('method,url', GATED)
def test_every_journal_api_is_gated(user, method, url):
    c = Client()
    c.force_login(user)
    _lock(c)  # setup unlocks this session
    _post(c, '/api/journals/lock/relock/')
    r = c.get(url) if method == 'get' else _post(c, url, {})
    assert r.status_code == 423
    assert r.json()['error'] == 'journal_locked'


def test_setup_needs_password(client_in):
    r = _post(client_in, '/api/journals/lock/setup/', {'password': 'wrong', 'pin': PIN})
    assert r.status_code == 403
    assert UserProfile.objects.get(user__username='linus').journal_lock_enabled is False


def test_pin_shape_is_checked(client_in):
    r = _post(client_in, '/api/journals/lock/setup/', {'password': 'pw-123456', 'pin': '12'})
    assert r.status_code == 400


def test_pin_unlocks_and_wrong_pin_does_not(client_in):
    _lock(client_in)
    _post(client_in, '/api/journals/lock/relock/')
    assert _post(client_in, '/api/journals/lock/unlock/', {'pin': '0000'}).status_code == 403
    assert client_in.get('/api/journals/2026-11-20/').status_code == 423
    assert _post(client_in, '/api/journals/lock/unlock/', {'pin': PIN}).status_code == 200
    assert client_in.get('/api/journals/2026-11-20/').status_code == 200


def _age_grants(user, seconds):
    JournalUnlockGrant.objects.filter(user=user).update(
        last_seen=timezone.now() - timedelta(seconds=seconds))


def test_unlock_lapses_after_idle(client_in, user):
    _lock(client_in)
    assert client_in.get('/api/journals/').status_code == 200
    _age_grants(user, jl.IDLE_S + 5)
    assert client_in.get('/api/journals/').status_code == 423


def test_use_keeps_unlock_alive(client_in, user):
    _lock(client_in)
    _age_grants(user, jl.IDLE_S - 60)
    assert client_in.get('/api/journals/').status_code == 200
    # That request slid the window: the unlock is fresh again.
    assert JournalUnlockGrant.objects.get(user=user).last_seen > timezone.now() - timedelta(seconds=5)


def test_unlock_lives_outside_the_session(client_in):
    """Every request writes the whole session back, so a request that was
    already running when the unlock landed would save its stale copy over it.
    The unlock must survive the session data being replaced wholesale."""
    _lock(client_in)
    session = client_in.session
    for k in [k for k in session.keys() if not k.startswith('_auth')]:
        del session[k]
    session.save()
    assert client_in.get('/api/journals/').status_code == 200
    _post(client_in, '/api/journals/lock/relock/')
    assert client_in.get('/api/journals/').status_code == 423


def test_app_on_its_api_key_alone_stays_unlocked(user):
    """An app whose session expired is authenticated by its Bearer key, with
    a throwaway session per request: the unlock is kept on the key."""
    from tracker.models import APIKey
    key = APIKey.objects.create(user=user, name='Pixel')
    setup = Client()
    setup.force_login(user)
    _lock(setup)
    app = Client(HTTP_AUTHORIZATION=f'Bearer {key.key}', HTTP_X_ROAMLY_CLIENT='app')
    assert app.get('/api/journals/').status_code == 423
    assert _post(app, '/api/journals/lock/unlock/', {'pin': PIN}).status_code == 200
    app.cookies.clear()
    assert app.get('/api/journals/').status_code == 200
    # The browser that set the lock up is a different client.
    _post(setup, '/api/journals/lock/relock/')
    assert app.get('/api/journals/').status_code == 200


def test_pin_change_relocks_other_sessions(user):
    a, b = Client(), Client()
    a.force_login(user)
    b.force_login(user)
    _lock(a)
    assert _post(b, '/api/journals/lock/unlock/', {'pin': PIN}).status_code == 200
    assert b.get('/api/journals/').status_code == 200
    _lock(a, pin='9157')
    assert b.get('/api/journals/').status_code == 423
    assert a.get('/api/journals/').status_code == 200


def test_wrong_pin_lockout_then_password(client_in):
    _lock(client_in)
    _post(client_in, '/api/journals/lock/relock/')
    for _ in range(jl.PIN_FAIL_LIMIT):
        _post(client_in, '/api/journals/lock/unlock/', {'pin': '0000'})
    r = _post(client_in, '/api/journals/lock/unlock/', {'pin': PIN})
    assert r.status_code == 429 and r.json()['need'] == 'password'
    r = _post(client_in, '/api/journals/lock/unlock/', {'password': 'pw-123456'})
    assert r.status_code == 200
    assert client_in.get('/api/journals/').status_code == 200


def test_password_unlock_needs_totp_when_on(client_in, user):
    _lock(client_in)
    _post(client_in, '/api/journals/lock/relock/')
    profile = user.profile
    profile.refresh_from_db()   # saving a stale copy would turn the lock back off
    profile.totp_secret = pyotp.random_base32()
    profile.totp_enabled = True
    profile.save()
    r = _post(client_in, '/api/journals/lock/unlock/', {'password': 'pw-123456'})
    assert r.status_code == 403 and r.json()['need'] == 'totp_code'
    code = pyotp.TOTP(profile.totp_secret).now()
    r = _post(client_in, '/api/journals/lock/unlock/', {'password': 'pw-123456', 'totp_code': code})
    assert r.status_code == 200


def test_disable_needs_password(client_in, user):
    _lock(client_in)
    assert _post(client_in, '/api/journals/lock/disable/', {'password': 'no'}).status_code == 403
    assert _post(client_in, '/api/journals/lock/disable/', {'password': 'pw-123456'}).status_code == 200
    user.profile.refresh_from_db()
    assert user.profile.journal_lock_enabled is False and user.profile.journal_pin_hash == ''


def test_enroll_requires_unlocked_session(client_in):
    _lock(client_in)
    _post(client_in, '/api/journals/lock/relock/')
    assert _post(client_in, '/api/journals/lock/devices/enroll/', {'label': 'Pixel'}).status_code == 423
    _post(client_in, '/api/journals/lock/unlock/', {'pin': PIN})
    r = _post(client_in, '/api/journals/lock/devices/enroll/', {'label': 'Pixel'})
    assert r.status_code == 200
    token = r.json()['device_token']
    dev = JournalLockDevice.objects.get()
    assert dev.token_hash == jl.hash_token(token) and token not in dev.token_hash


def test_enroll_with_lock_off_needs_password_and_turns_it_on(client_in, user):
    assert _post(client_in, '/api/journals/lock/devices/enroll/', {}).status_code == 403
    r = _post(client_in, '/api/journals/lock/devices/enroll/', {'password': 'pw-123456'})
    assert r.status_code == 200
    user.profile.refresh_from_db()
    assert user.profile.journal_lock_enabled is True
    _post(client_in, '/api/journals/lock/relock/')
    r = _post(client_in, '/api/journals/lock/unlock/', {'device_token': r.json()['device_token']})
    assert r.status_code == 200


def test_removed_phone_cannot_unlock(client_in):
    _lock(client_in)
    token = _post(client_in, '/api/journals/lock/devices/enroll/', {}).json()['device_token']
    dev = JournalLockDevice.objects.get()
    assert _post(client_in, f'/api/journals/lock/devices/{dev.id}/remove/').status_code == 200
    r = _post(client_in, '/api/journals/lock/unlock/', {'device_token': token})
    assert r.status_code == 403 and r.json()['need'] == 'enroll'


@mock.patch('tracker.journal_lock_views._push_unlock_request')
def test_phone_approval_unlocks_only_the_asking_session_once(_push, user):
    browser, phone, other = Client(), Client(), Client()
    for c in (browser, phone, other):
        c.force_login(user)
    _lock(phone)
    token = _post(phone, '/api/journals/lock/devices/enroll/', {}).json()['device_token']
    _post(browser, '/api/journals/lock/relock/')

    req_id = _post(browser, '/api/journals/lock/request/').json()['id']
    assert browser.get(f'/api/journals/lock/request/{req_id}/').json()['status'] == 'pending'
    # Another session of the same account cannot take the approval.
    assert other.get(f'/api/journals/lock/request/{req_id}/').status_code == 404

    assert [r['id'] for r in phone.get('/api/journals/lock/requests/').json()['requests']] == [req_id]
    assert _post(phone, f'/api/journals/lock/request/{req_id}/approve/', {'device_token': 'nope'}).status_code == 403
    assert _post(phone, f'/api/journals/lock/request/{req_id}/approve/', {'device_token': token}).status_code == 200

    assert browser.get(f'/api/journals/lock/request/{req_id}/').json()['status'] == 'approved'
    assert browser.get('/api/journals/').status_code == 200
    assert browser.get(f'/api/journals/lock/request/{req_id}/').json()['status'] == 'used'
    assert other.get('/api/journals/').status_code == 423


@mock.patch('tracker.journal_lock_views._push_unlock_request')
def test_expired_request_cannot_be_approved(_push, client_in):
    _lock(client_in)
    req_id = _post(client_in, '/api/journals/lock/request/').json()['id']
    JournalUnlockRequest.objects.filter(id=req_id).update(
        expires_at=timezone.now() - timedelta(seconds=1))
    r = _post(client_in, f'/api/journals/lock/request/{req_id}/approve/', {'pin': PIN})
    assert r.status_code == 404


def test_pin_reset_link_is_single_use_and_needs_password(client_in, user):
    _lock(client_in)
    with mock.patch('tracker.journal_lock_views.email_enabled', return_value=True), \
            mock.patch('tracker.journal_lock_views.send_journal_pin_reset_email') as send:
        assert _post(client_in, '/api/journals/pin-reset/').status_code == 200
    url = send.call_args[0][1]
    path = url.split('testserver', 1)[1]
    anon = Client()
    assert anon.get(path).context['valid'] is True
    r = anon.post(path, {'password': 'wrong', 'pin1': '7777', 'pin2': '7777'})
    assert r.context['done'] is False
    r = anon.post(path, {'password': 'pw-123456', 'pin1': '7777', 'pin2': '7777'})
    assert r.context['done'] is True
    # The session that was unlocked with the old PIN is locked again.
    assert client_in.get('/api/journals/').status_code == 423
    assert _post(client_in, '/api/journals/lock/unlock/', {'pin': '7777'}).status_code == 200
    # Used once: the PIN hash changed, so the token no longer checks out.
    assert anon.get(path).context['valid'] is False


def test_journal_photo_media_is_locked_too(client_in, user):
    from tracker.models import JournalPhoto
    from django.core.files.uploadedfile import SimpleUploadedFile
    entry = JournalEntry.objects.get(user=user)
    photo = JournalPhoto.objects.create(
        entry=entry, image=SimpleUploadedFile('p.jpg', b'\xff\xd8\xff\xe0jpeg', content_type='image/jpeg'))
    try:
        _lock(client_in)
        assert client_in.get(photo.image.url).status_code == 200
        _post(client_in, '/api/journals/lock/relock/')
        assert client_in.get(photo.image.url).status_code == 404
    finally:
        photo.image.delete(save=False)


def test_ask_tools_answer_locked_without_reading(user):
    from tracker import ai_tasks
    profile = user.profile
    profile.ai_allow_journals = True
    profile.save()
    allowed = ai_tasks.journal_access(profile, unlocked=False)
    assert allowed == ai_tasks.JOURNALS_LOCKED
    call = {'function': {'name': 'read_journal_entry', 'arguments': json.dumps({'date': '2026-11-20'})}}
    with mock.patch.dict(ai_tasks.TOOL_DISPATCH, {'read_journal_entry': mock.Mock()}) as d:
        result = ai_tasks._run_one_tool(user, call, 0, allowed)
        d['read_journal_entry'].assert_not_called()
    assert result['locked'] is True
    assert 'private' not in json.dumps(result)
    # Unlocked, the real tool runs.
    result = ai_tasks._run_one_tool(user, call, 0, ai_tasks.journal_access(profile, unlocked=True))
    assert 'locked' not in result


def test_ask_access_stays_off_without_opt_in(user):
    from tracker import ai_tasks
    assert ai_tasks.journal_access(user.profile, unlocked=False) is False


def test_hide_quick_notes_autosaves(client_in, user):
    r = client_in.post('/api/journals/settings/', data=json.dumps({'hide_quick_notes': True}),
                       content_type=JSON)
    assert r.status_code == 200 and r.json()['hide_quick_notes'] is True
    user.profile.refresh_from_db()
    assert user.profile.hide_quick_notes is True


@mock.patch('tracker.journal_lock_views._push_unlock_request')
def test_empty_pin_is_refused_without_counting(_push, client_in):
    _lock(client_in)
    _post(client_in, '/api/journals/lock/relock/')
    req_id = _post(client_in, '/api/journals/lock/request/').json()['id']
    for _ in range(jl.PIN_FAIL_LIMIT + 1):
        r = _post(client_in, f'/api/journals/lock/request/{req_id}/approve/', {})
        assert r.status_code == 400 and r.json()['need'] == 'pin'
        assert _post(client_in, '/api/journals/lock/unlock/', {'pin': ''}).status_code == 400
    assert JournalUnlockRequest.objects.get(id=req_id).status == 'pending'
    # None of that counted toward the wrong-PIN lockout.
    assert _post(client_in, '/api/journals/lock/unlock/', {'pin': PIN}).status_code == 200
