"""Endpoints for the journal lock (tracker/journal_lock.py has the rules).

Every JSON endpoint is @csrf_exempt + _require_api_intent, the convention for
anything the Android app also calls (it has a session but no CSRF token).
"""
import json
import threading
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import journal_lock as jl
from .email_utils import email_enabled, send_journal_pin_reset_email
from .models import JournalLockDevice, JournalUnlockRequest, UserProfile
from .views import (_client_ip, _device_label, _log_action, _rate_limited,
                    _require_api_intent, _require_password_and_2fa)

_LABEL_MAX = 200


def _body(request):
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _bad(msg, status=400, **extra):
    return JsonResponse({'error': msg, **extra}, status=status)


def _profile(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    return profile


def _state(request, profile):
    devices = [{
        'id': d.id, 'label': d.label,
        'created_at': d.created_at.isoformat(),
        'last_used': d.last_used.isoformat() if d.last_used else None,
    } for d in JournalLockDevice.objects.filter(user=request.user).order_by('created_at')]
    return {
        'enabled': profile.journal_lock_enabled,
        'unlocked': jl.is_unlocked(request, profile),
        'has_pin': bool(profile.journal_pin_hash),
        'devices': devices,
        'pin_locked_out': jl.pin_locked_out(request.user.id),
        'email_available': email_enabled() and bool(request.user.email),
        'totp_enabled': profile.totp_enabled,
        'idle_minutes': jl.IDLE_S // 60,
        'hide_quick_notes': profile.hide_quick_notes,
    }


def _intent_or_body(request):
    """(body, error response): the API-intent check, then the JSON body."""
    err = _require_api_intent(request)
    if err:
        return None, err
    body = _body(request)
    if body is None:
        return None, _bad('Invalid JSON')
    return body, None


@login_required
@require_GET
def lock_state_api(request):
    return JsonResponse(_state(request, _profile(request)))


@login_required
@csrf_exempt
@require_POST
def lock_setup_api(request):
    """Turn the lock on and/or set or change the PIN.

    Always needs the account password. Once the lock is on, it also needs this
    session to be unlocked: someone at an open, locked browser who knows the
    password could otherwise just set their own PIN, and the password route
    (unlock_api) already logs that as an unlock."""
    body, err = _intent_or_body(request)
    if err:
        return err
    if _rate_limited(request, 'jlock_setup', 10, 900, identifier=f'u{request.user.id}'):
        return _bad('Too many attempts. Try again later.', 429)
    profile = _profile(request)
    if profile.journal_lock_enabled and not jl.is_unlocked(request, profile):
        return jl.locked_response()
    password = str(body.get('password') or '')
    if not password or not request.user.check_password(password):
        return _bad('That password is not correct.', 403, need='password')

    fields = []
    pin = body.get('pin')
    if pin is not None:
        pin = str(pin).strip()
        if pin and not jl.valid_pin(pin):
            return _bad(f'A PIN is {jl.PIN_MIN} to {jl.PIN_MAX} digits.', need='pin')
        if not pin and not JournalLockDevice.objects.filter(user=request.user).exists():
            return _bad('Keep a PIN, or set up a phone first, so there is a way to unlock.',
                        need='pin')
        jl.set_pin(profile, pin)
        fields.append('journal_pin_hash')
    if not profile.journal_pin_hash and not JournalLockDevice.objects.filter(
            user=request.user).exists():
        return _bad('Choose a PIN to turn the lock on.', need='pin')
    if not profile.journal_lock_enabled:
        profile.journal_lock_enabled = True
        fields.append('journal_lock_enabled')
        _log_action(request, 'journal_lock_enable', 'Journal lock turned on')
    elif 'journal_pin_hash' in fields:
        _log_action(request, 'journal_pin_change', 'Journal PIN changed')
    if fields:
        profile.save(update_fields=fields)
    if 'journal_pin_hash' in fields:
        # A new PIN relocks every other browser and phone.
        jl.bump_version(profile)
    jl.clear_pin_fails(request.user.id)
    jl.grant(request, profile)
    return JsonResponse(_state(request, profile))


@login_required
@csrf_exempt
@require_POST
def lock_disable_api(request):
    body, err = _intent_or_body(request)
    if err:
        return err
    if _rate_limited(request, 'jlock_disable', 10, 900, identifier=f'u{request.user.id}'):
        return _bad('Too many attempts. Try again later.', 429)
    err = _require_password_and_2fa(request.user, body)
    if err:
        return err
    profile = _profile(request)
    profile.journal_lock_enabled = False
    profile.journal_pin_hash = ''
    profile.save(update_fields=['journal_lock_enabled', 'journal_pin_hash'])
    JournalLockDevice.objects.filter(user=request.user).delete()
    JournalUnlockRequest.objects.filter(user=request.user).delete()
    jl.bump_version(profile)
    jl.revoke(request)
    jl.clear_pin_fails(request.user.id)
    _log_action(request, 'journal_lock_disable', 'Journal lock turned off')
    return JsonResponse(_state(request, profile))


@login_required
@csrf_exempt
@require_POST
def lock_unlock_api(request):
    """Unlock this session with {pin}, {device_token} or {password, totp_code}."""
    body, err = _intent_or_body(request)
    if err:
        return err
    profile = _profile(request)
    if not profile.journal_lock_enabled:
        return JsonResponse({'status': 'ok', 'unlocked': True})
    if _rate_limited(request, 'jlock_unlock', 30, 900, identifier=f'u{request.user.id}'):
        return _bad('Too many attempts. Try again later.', 429)

    if body.get('device_token'):
        dev = jl.device_for_token(request.user, body.get('device_token'))
        if not dev:
            # The phone was removed (or the lock reset): it has to enroll again.
            return _bad('This phone is no longer set up to unlock journals.', 403,
                        need='enroll')
        jl.grant(request, profile)
        return JsonResponse({'status': 'ok', 'unlocked': True})

    if 'password' in body:
        err = _require_password_and_2fa(request.user, body)
        if err:
            _log_action(request, 'journal_unlock_fail', 'Wrong password for the journal lock')
            return err
        jl.clear_pin_fails(request.user.id)
        jl.grant(request, profile)
        _log_action(request, 'journal_unlock_password', 'Journals unlocked with the password')
        return JsonResponse({'status': 'ok', 'unlocked': True})

    if not profile.journal_pin_hash:
        return _bad('No PIN is set. Unlock with your phone or your password.', need='password')
    if jl.pin_locked_out(request.user.id):
        return _bad('Too many wrong PINs. Unlock with your password instead.', 429,
                    need='password')
    if not str(body.get('pin') or '').strip():
        return _bad('Enter your journal PIN.', need='pin')
    if jl.check_pin(profile, body.get('pin')):
        jl.grant(request, profile)
        return JsonResponse({'status': 'ok', 'unlocked': True})
    _log_action(request, 'journal_unlock_fail', 'Wrong journal PIN')
    if jl.pin_locked_out(request.user.id):
        return _bad('Too many wrong PINs. Unlock with your password instead.', 429,
                    need='password')
    return _bad('That PIN is not right.', 403, need='pin')


@login_required
@csrf_exempt
@require_POST
def lock_relock_api(request):
    err = _require_api_intent(request)
    if err:
        return err
    jl.revoke(request)
    return JsonResponse({'status': 'ok', 'unlocked': False})


@login_required
@csrf_exempt
@require_POST
def lock_device_enroll_api(request):
    """Set this phone up to unlock with its own lock. The app calls it after its
    BiometricPrompt passed and keeps the returned token.

    With the lock on, this session must already be unlocked (else holding the
    phone would be enough to enroll it). With the lock off it needs the
    password and turns the lock on."""
    body, err = _intent_or_body(request)
    if err:
        return err
    if _rate_limited(request, 'jlock_enroll', 10, 900, identifier=f'u{request.user.id}'):
        return _bad('Too many attempts. Try again later.', 429)
    profile = _profile(request)
    if profile.journal_lock_enabled:
        if not jl.is_unlocked(request, profile):
            return jl.locked_response()
    else:
        password = str(body.get('password') or '')
        if not password or not request.user.check_password(password):
            return _bad('That password is not correct.', 403, need='password')
    if JournalLockDevice.objects.filter(user=request.user).count() >= 20:
        return _bad('Remove a phone first: at most 20 can be set up.')
    label = str(body.get('label') or '').strip()[:_LABEL_MAX] or \
        _device_label(request.META.get('HTTP_USER_AGENT', ''))
    token = jl.new_device_token()
    dev = JournalLockDevice.objects.create(user=request.user, label=label,
                                           token_hash=jl.hash_token(token))
    if not profile.journal_lock_enabled:
        profile.journal_lock_enabled = True
        profile.save(update_fields=['journal_lock_enabled'])
        _log_action(request, 'journal_lock_enable', 'Journal lock turned on')
    _log_action(request, 'journal_device_add', f'Phone set up to unlock journals: {label}')
    jl.grant(request, profile)
    return JsonResponse({'device_id': dev.id, 'device_token': token,
                         **_state(request, profile)})


@login_required
@csrf_exempt
@require_POST
def lock_device_remove_api(request, device_id):
    """Remove an enrolled phone. Needs an unlocked session (the phone list is
    part of the lock), and relocks every session."""
    err = _require_api_intent(request)
    if err:
        return err
    profile = _profile(request)
    if not jl.is_unlocked(request, profile):
        return jl.locked_response()
    dev = JournalLockDevice.objects.filter(user=request.user, id=device_id).first()
    if not dev:
        return _bad('Not found', 404)
    if not profile.journal_pin_hash and JournalLockDevice.objects.filter(
            user=request.user).count() == 1 and profile.journal_lock_enabled:
        return _bad('Set a PIN first: this is the only way to unlock.', need='pin')
    dev.delete()
    _log_action(request, 'journal_device_remove', f'Phone removed from the journal lock: {dev.label}')
    jl.bump_version(profile)
    jl.grant(request, profile)
    return JsonResponse(_state(request, profile))


# --- Approve on phone ------------------------------------------------------

def _push_unlock_request(user_id, req_id, label):
    from django.db import close_old_connections
    from . import push_tasks
    try:
        push_tasks.send_push_to_user(
            user_id, title='Unlock journals?',
            body=f'{label} wants to open your journals.',
            data={'type': 'journal_unlock', 'request_id': req_id, 'label': label},
        )
    except Exception:
        pass
    finally:
        close_old_connections()


def _request_json(r):
    return {'id': r.id, 'label': r.requester_label, 'ip': r.ip,
            'status': r.status, 'created_at': r.created_at.isoformat(),
            'expires_at': r.expires_at.isoformat()}


@login_required
@csrf_exempt
@require_POST
def lock_request_create_api(request):
    """A browser asks the user's phones to unlock it."""
    err = _require_api_intent(request)
    if err:
        return err
    profile = _profile(request)
    if not profile.journal_lock_enabled:
        return _bad('The journal lock is off.')
    if _rate_limited(request, 'jlock_request', 10, 900, identifier=f'u{request.user.id}'):
        return _bad('Too many requests. Try again later.', 429)
    now = timezone.now()
    # One open request per session: a new one replaces it.
    sh = jl.session_hash(request)
    JournalUnlockRequest.objects.filter(user=request.user, session_hash=sh,
                                        status='pending').delete()
    JournalUnlockRequest.objects.filter(user=request.user, expires_at__lt=now - timedelta(days=1)).delete()
    label = _device_label(request.META.get('HTTP_USER_AGENT', ''))
    req = JournalUnlockRequest.objects.create(
        user=request.user, session_hash=sh, requester_label=label,
        ip=_client_ip(request) or None,
        expires_at=now + timedelta(seconds=jl.REQUEST_TTL_S))
    threading.Thread(target=_push_unlock_request, args=(request.user.id, req.id, label),
                     daemon=True, name='journal-unlock-push').start()
    return JsonResponse({'id': req.id, 'expires_in': jl.REQUEST_TTL_S,
                         'devices': JournalLockDevice.objects.filter(user=request.user).count()})


@login_required
@require_GET
def lock_request_status_api(request, req_id):
    """Polled by the asking browser. An approval unlocks this session, once."""
    req = JournalUnlockRequest.objects.filter(
        user=request.user, id=req_id, session_hash=jl.session_hash(request)).first()
    if not req:
        return _bad('Not found', 404)
    now = timezone.now()
    if req.status == 'approved' and req.consumed_at is None:
        req.consumed_at = now
        req.save(update_fields=['consumed_at'])
        jl.grant(request, _profile(request))
        return JsonResponse({'status': 'approved', 'unlocked': True})
    if req.status == 'pending' and req.expires_at < now:
        return JsonResponse({'status': 'expired'})
    return JsonResponse({'status': 'used' if req.consumed_at else req.status})


@login_required
@require_GET
def lock_requests_list_api(request):
    """Open requests, for the app (also its fallback when push is not set up)."""
    now = timezone.now()
    reqs = JournalUnlockRequest.objects.filter(
        user=request.user, status='pending', expires_at__gte=now).order_by('-created_at')[:5]
    return JsonResponse({'requests': [_request_json(r) for r in reqs]})


def _open_request(request, req_id):
    return JournalUnlockRequest.objects.filter(
        user=request.user, id=req_id, status='pending',
        expires_at__gte=timezone.now()).first()


@login_required
@csrf_exempt
@require_POST
def lock_request_approve_api(request, req_id):
    """A phone approves a browser's request with its own unlock: the enrolled
    phone's token (sent after BiometricPrompt) or the Roamly PIN."""
    body, err = _intent_or_body(request)
    if err:
        return err
    profile = _profile(request)
    if _rate_limited(request, 'jlock_unlock', 30, 900, identifier=f'u{request.user.id}'):
        return _bad('Too many attempts. Try again later.', 429)
    req = _open_request(request, req_id)
    if not req:
        return _bad('This request has expired.', 404)
    dev = None
    if body.get('device_token'):
        dev = jl.device_for_token(request.user, body.get('device_token'))
        if not dev:
            return _bad('This phone is no longer set up to unlock journals.', 403,
                        need='enroll')
    else:
        if jl.pin_locked_out(request.user.id):
            return _bad('Too many wrong PINs. Unlock with your password instead.', 429,
                        need='password')
        # Never approve on nothing: an approval with neither the phone's token
        # nor a PIN is a client bug, not a wrong guess.
        if not str(body.get('pin') or '').strip():
            return _bad('Confirm with your fingerprint or your journal PIN.', need='pin')
        if not jl.check_pin(profile, body.get('pin')):
            _log_action(request, 'journal_unlock_fail', 'Wrong journal PIN')
            return _bad('That PIN is not right.', 403, need='pin')
    req.status = 'approved'
    req.approved_by = dev
    req.save(update_fields=['status', 'approved_by'])
    _log_action(request, 'journal_unlock_approve',
                f'Journals unlocked on {req.requester_label} from a phone')
    return JsonResponse({'status': 'approved'})


@login_required
@csrf_exempt
@require_POST
def lock_request_deny_api(request, req_id):
    err = _require_api_intent(request)
    if err:
        return err
    req = _open_request(request, req_id)
    if req:
        req.status = 'denied'
        req.save(update_fields=['status'])
    return JsonResponse({'status': 'denied'})


# --- Forgot PIN ------------------------------------------------------------

@login_required
@csrf_exempt
@require_POST
def pin_reset_request_api(request):
    """Email a link to set a new journal PIN (password + 2FA on the page)."""
    err = _require_api_intent(request)
    if err:
        return err
    if not email_enabled() or not request.user.email:
        return _bad('Email is not available. Unlock with your password, then set a new PIN.',
                    need='password')
    if _rate_limited(request, 'jpinreset', 3, 3600, identifier=f'u{request.user.id}'):
        return _bad('A link was sent recently. Check your email.', 429)
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode
    uid = urlsafe_base64_encode(force_bytes(request.user.pk))
    token = jl.pin_reset_tokens.make_token(request.user)
    url = request.build_absolute_uri(f'/journals/pin-reset/{uid}/{token}/')
    send_journal_pin_reset_email(request.user.email, url, request.user.username)
    _log_action(request, 'journal_pin_reset_request', 'Journal PIN reset link emailed')
    return JsonResponse({'status': 'sent'})


def pin_reset_confirm(request, uidb64, token):
    """The emailed link: password (+ 2FA) and a new PIN. Works signed out too,
    since the link may be opened on another device."""
    from django.contrib.auth.models import User as AuthUser
    from django.utils.encoding import force_str
    from django.utils.http import urlsafe_base64_decode
    try:
        user = AuthUser.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)), is_active=True)
    except (TypeError, ValueError, OverflowError, AuthUser.DoesNotExist):
        user = None
    valid = user is not None and jl.pin_reset_tokens.check_token(user, token)
    profile = UserProfile.objects.filter(user=user).first() if valid else None
    ctx = {'valid': valid, 'done': False,
           'totp_enabled': bool(profile and profile.totp_enabled),
           'pin_min': jl.PIN_MIN, 'pin_max': jl.PIN_MAX}
    if request.method != 'POST' or not valid:
        return render(request, 'tracker/journal_pin_reset.html', ctx)
    if _rate_limited(request, 'jpinresetconfirm', 10, 900, identifier=f'u{user.id}'):
        messages.error(request, 'Too many attempts. Please wait a few minutes and try again.')
        return render(request, 'tracker/journal_pin_reset.html', ctx, status=429)
    pin1 = (request.POST.get('pin1') or '').strip()
    pin2 = (request.POST.get('pin2') or '').strip()
    err = _require_password_and_2fa(user, {
        'password': request.POST.get('password') or '',
        'totp_code': request.POST.get('totp_code') or '',
    })
    if err:
        messages.error(request, json.loads(err.content).get('error', 'Check your details.'))
    elif not jl.valid_pin(pin1):
        messages.error(request, f'A PIN is {jl.PIN_MIN} to {jl.PIN_MAX} digits.')
    elif pin1 != pin2:
        messages.error(request, 'The two PINs do not match.')
    else:
        jl.set_pin(profile, pin1)
        profile.save(update_fields=['journal_pin_hash'])
        jl.bump_version(profile)
        jl.clear_pin_fails(user.id)
        _log_action(request, 'journal_pin_reset', 'Journal PIN reset from the emailed link',
                    user=user)
        ctx['done'] = True
    return render(request, 'tracker/journal_pin_reset.html', ctx)
