"""Journal lock: an opt-in PIN / phone unlock in front of the user's journals.

The lock is per account (UserProfile.journal_lock_enabled). An unlock is held
per client (a session, or an app's API key) in a JournalUnlockGrant row, never
in the session itself: every request rewrites the whole session
(SESSION_SAVE_EVERY_REQUEST), so a request in flight when the unlock landed
saved its stale copy over it. The row's marker is derived from the PIN hash
and ``journal_lock_version`` (the same idea as the Adventure PIN's
_adventure_pin_marker), so changing the PIN, removing a phone or turning the
lock off revokes every earlier unlock. An unlock lapses after IDLE_S without a
journal request; each journal request slides it forward.

Ways to unlock (the endpoints are in journal_lock_views):

* the account's Roamly PIN, with a per-account wrong-PIN lockout;
* an enrolled phone (JournalLockDevice): the app runs BiometricPrompt and then
  sends the token it got at enrollment;
* a browser asks a phone (JournalUnlockRequest): the phone approves with its
  own unlock, and the asking session picks the approval up when it polls;
* the account password (+ 2FA when on), for a forgotten PIN.

This module holds no views and never imports tracker.views, so views can import
the decorator without a cycle.
"""
import hashlib
import secrets
from functools import wraps

from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.cache import cache
from django.http import JsonResponse

# An unlock lapses after this long without a journal request.
IDLE_S = 15 * 60
# Re-stamp the session at most this often, so a page of journal requests does
# not rewrite the session row on every one.
_TOUCH_EVERY_S = 30
# How long a browser's "approve on my phone" request stays open.
REQUEST_TTL_S = 120
# Wrong-PIN lockout per account: after this many misses in the window, only the
# password (+ 2FA) unlocks. A 4-digit PIN cannot be searched in 5 tries.
PIN_FAIL_LIMIT = 5
PIN_FAIL_WINDOW_S = 900
PIN_MIN, PIN_MAX = 4, 8


def profile_of(user):
    from .models import UserProfile
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    return UserProfile.objects.filter(user=user).first()


def lock_enabled(user):
    p = profile_of(user)
    return bool(p and p.journal_lock_enabled)


def _marker(profile):
    raw = f"jlock:{profile.user_id}:{profile.journal_lock_version}:{profile.journal_pin_hash}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def client_hash(request):
    """Who holds an unlock: this session, or, for an app request authenticated
    by its API key alone (its session expired, so every request gets a new
    throwaway one), that key. Saves a session that has no key yet."""
    key_id = getattr(request, 'api_key_auth_id', None)
    if key_id:
        raw = f"jlock:apikey:{key_id}"
    else:
        if not request.session.session_key:
            request.session.save()
        raw = f"jlock:session:{request.session.session_key}"
    return hashlib.sha256(raw.encode()).hexdigest()


def is_unlocked(request, profile=None, touch=False):
    """Whether this client may read journals now. Always True while the
    account has no lock. touch=True slides the idle window."""
    from datetime import timedelta
    from django.utils import timezone
    from .models import JournalUnlockGrant
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        return False
    profile = profile or profile_of(user)
    if profile is None or not profile.journal_lock_enabled:
        return True
    row = JournalUnlockGrant.objects.filter(user=user, client_hash=client_hash(request)).first()
    if row is None or row.marker != _marker(profile):
        return False
    now = timezone.now()
    if now - row.last_seen > timedelta(seconds=IDLE_S):
        row.delete()
        return False
    if touch and now - row.last_seen > timedelta(seconds=_TOUCH_EVERY_S):
        # A plain UPDATE, so a concurrent relock (a DELETE) is never undone.
        JournalUnlockGrant.objects.filter(pk=row.pk).update(last_seen=now)
    return True


def grant(request, profile):
    from datetime import timedelta
    from django.utils import timezone
    from .models import JournalUnlockGrant
    now = timezone.now()
    JournalUnlockGrant.objects.update_or_create(
        client_hash=client_hash(request),
        defaults={'user': profile.user, 'marker': _marker(profile), 'last_seen': now})
    # Lapsed rows of this account (logged-out sessions, old app keys).
    JournalUnlockGrant.objects.filter(
        user=profile.user, last_seen__lt=now - timedelta(seconds=IDLE_S)).delete()


def revoke(request):
    from .models import JournalUnlockGrant
    if getattr(request, 'user', None) is not None and request.user.is_authenticated:
        JournalUnlockGrant.objects.filter(user=request.user, client_hash=client_hash(request)).delete()


def bump_version(profile):
    """Relock every client of this account."""
    from .models import JournalUnlockGrant
    profile.journal_lock_version = (profile.journal_lock_version or 0) + 1
    profile.save(update_fields=['journal_lock_version'])
    JournalUnlockGrant.objects.filter(user=profile.user).delete()


def locked_response():
    return JsonResponse({'error': 'journal_locked', 'locked': True,
                         'message': 'Journals are locked.'}, status=423)


def journal_unlock_required(view):
    """423 for a journal API while this session has not unlocked; a request
    that gets through keeps the unlock alive. Goes under @login_required."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not is_unlocked(request, touch=True):
            return locked_response()
        return view(request, *args, **kwargs)
    return wrapped


# --- PIN -------------------------------------------------------------------

def valid_pin(pin):
    pin = str(pin or '')
    return pin.isdigit() and PIN_MIN <= len(pin) <= PIN_MAX


def set_pin(profile, pin):
    from django.contrib.auth.hashers import make_password
    profile.journal_pin_hash = make_password(pin) if pin else ''


def _pin_fail_key(user_id):
    return f"jpinfail:{user_id}"


def pin_locked_out(user_id):
    try:
        return (cache.get(_pin_fail_key(user_id)) or 0) >= PIN_FAIL_LIMIT
    except Exception:
        return False


def clear_pin_fails(user_id):
    try:
        cache.delete(_pin_fail_key(user_id))
    except Exception:
        pass


def check_pin(profile, pin):
    """Check a PIN, counting misses toward the lockout. The caller checks
    pin_locked_out first; a lockout is never lifted by a right PIN."""
    from django.contrib.auth.hashers import check_password
    pin = str(pin or '').strip()
    if profile.journal_pin_hash and pin and check_password(pin, profile.journal_pin_hash):
        clear_pin_fails(profile.user_id)
        return True
    key = _pin_fail_key(profile.user_id)
    try:
        cache.add(key, 0, PIN_FAIL_WINDOW_S)
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, PIN_FAIL_WINDOW_S)
    except Exception:
        pass
    return False


# --- Enrolled phones -------------------------------------------------------

def hash_token(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def new_device_token():
    return secrets.token_urlsafe(32)


def device_for_token(user, token):
    """The user's enrolled phone holding this token, stamped as used, or None."""
    from django.utils import timezone
    from .models import JournalLockDevice
    token = str(token or '')
    if not token:
        return None
    dev = JournalLockDevice.objects.filter(user=user, token_hash=hash_token(token)).first()
    if dev:
        dev.last_used = timezone.now()
        dev.save(update_fields=['last_used'])
    return dev


def session_hash(request):
    """The client an unlock request belongs to (only it may take the approval)."""
    return client_hash(request)


# --- PIN reset link --------------------------------------------------------

class JournalPinResetTokenGenerator(PasswordResetTokenGenerator):
    """Emailed "forgot my journal PIN" links. The PIN hash and lock version are
    in the hash, so a link stops working once it has been used (or the PIN
    changed some other way)."""
    key_salt = 'tracker.journal_lock.JournalPinResetTokenGenerator'

    def _make_hash_value(self, user, timestamp):
        p = profile_of(user)
        pin_hash = p.journal_pin_hash if p else ''
        version = p.journal_lock_version if p else 0
        return f"{user.pk}{timestamp}{pin_hash}{version}{user.password}"


pin_reset_tokens = JournalPinResetTokenGenerator()
