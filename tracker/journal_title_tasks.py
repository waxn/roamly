"""Title the day's journal entry at night, so Journals already has one when it is opened.

A daemon thread from ``apps.ready()`` sweeps every ``CHECK_INTERVAL_S``. For each
account with AI set up **and the Journals "AI title" toggle on** (that toggle is the
consent to send an entry to the account's own provider; it is the per-user opt-out),
once it is ``WINDOW_START_HOUR`` or later, or before ``WINDOW_END_HOUR``, in that
user's own zone, it titles the untitled days among the last ``LOOKBACK_DAYS`` that
have something written (diary body or "what I did today" jot), and writes the daily
note for days with a diary body but no note (``journal_assist.autofill``). The window straddles
midnight so the day that just finished is titled once it is complete and, if the
server was down, still caught before morning.

Safety, all of it deliberate:
  * never overwrites: only entries whose title or note is blank are candidates, and
    each write is conditional on that field still being blank (``journal_assist.autofill``);
  * bounded: at most ``MAX_CALLS_PER_NIGHT`` provider calls per account per night,
    ``LOOKBACK_DAYS`` days back, newest first, and a short pause between calls;
  * idempotent: a titled day is never a candidate again, a day that came back
    unusable is remembered for the night, and a per-account advisory lock
    (namespace ``'RJTL'``) stops the three gunicorn workers working the same account;
  * fails soft: a provider error is logged, counted (``MAX_FAILURES_PER_NIGHT``) and
    left to the on-demand button; nothing here can raise out of the loop;
  * an entry edited in the last ``SETTLE_MINUTES`` is skipped so a title is never
    written under someone who is still typing.

Older untitled days are titled by an hourly backlog run (``backlog_for``): one
entry at a time, newest first, across the whole history, until none are left or
the provider answers 429. A 429 (or any other provider error, such as a rejected
key, which would fail every call) ends the run, and the next one starts an hour
later. It only writes titles, never notes or moods, under the same blank-title
rule, so a title typed by hand or written by the AI before is never replaced.
A rate limit hit by either run pauses both for ``BACKLOG_INTERVAL_S``.
"""
import logging
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

from django.core.cache import cache
from django.db import close_old_connections, connection
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

WINDOW_START_HOUR = 22     # local hour the night's titling opens (today's entry is nearly done)
WINDOW_END_HOUR = 6        # ...and closes
LOOKBACK_DAYS = 3          # today, yesterday and the two days before
MAX_CALLS_PER_NIGHT = 8
MAX_FAILURES_PER_NIGHT = 3
SETTLE_MINUTES = 15
CALL_PAUSE_S = 1.0
CHECK_INTERVAL_S = 30 * 60
BACKLOG_INTERVAL_S = 60 * 60   # between backlog runs, and the pause after a 429
BACKLOG_PAUSE_S = 2.0          # between calls inside a run, so it never bursts
UNUSABLE_SKIP_S = 7 * 24 * 3600   # a day whose reply was unusable waits this long
_LOCK_NAMESPACE = 0x524a544c   # 'RJTL'

_scheduler_thread = None


@contextmanager
def _user_lock(user_id):
    if connection.vendor != 'postgresql':
        yield True
        return
    got = False
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [_LOCK_NAMESPACE, user_id])
            got = bool(cur.fetchone()[0])
        yield got
    finally:
        if got:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, %s)", [_LOCK_NAMESPACE, user_id])


def in_window(local):
    return local.hour >= WINDOW_START_HOUR or local.hour < WINDOW_END_HOUR


def _night_id(local):
    """One id for the whole 22:00-06:00 stretch, so the counters don't reset at midnight."""
    return (local - timedelta(hours=WINDOW_END_HOUR)).date().isoformat()


def _cache_get(key):
    try:
        return cache.get(key) or 0
    except Exception:
        return 0


def _cache_set(key, value, ttl=24 * 3600):
    try:
        cache.set(key, value, ttl)
    except Exception:
        pass


def _pause_key(user_id):
    return f'jtitle:paused:{user_id}'


def _rate_limited(e):
    """A 429: pause this account's runs for an hour."""
    return getattr(e, 'status', None) == 429


def candidates(user, today):
    """Entries in the last LOOKBACK_DAYS days, newest first, that are untitled with
    something written, or have a diary body but no daily note."""
    from .models import JournalEntry
    since = today - timedelta(days=LOOKBACK_DAYS - 1)
    return (JournalEntry.objects.filter(user=user, date__gte=since, date__lte=today)
            .filter((Q(title='') & (~Q(body='') | ~Q(quick_note='')))
                    | (Q(quick_note='') & ~Q(body='')))
            .order_by('-date'))


def pregenerate_for(profile, force=False, pause=CALL_PAUSE_S):
    """Title this account's untitled recent days and write the daily note where there
    is a body but no note. Returns how many entries got something written.

    Outside the night window this does nothing unless ``force`` (tests). Raises
    nothing: failures are logged and counted, and the manual button remains.
    """
    from . import ai_tasks, journal_assist
    from .tz_utils import user_timezone

    if not (profile.ai_configured and profile.journal_auto_title):
        return 0
    written = 0
    with user_timezone(profile.user_id):
        local = timezone.localtime()
        if not force and not in_window(local):
            return 0
        night = _night_id(local)
        calls_key = f'jtitle:calls:{profile.user_id}:{night}'
        fails_key = f'jtitle:fails:{profile.user_id}:{night}'
        if _cache_get(_pause_key(profile.user_id)):
            return 0
        calls, fails = _cache_get(calls_key), _cache_get(fails_key)
        settled = timezone.now() - timedelta(minutes=SETTLE_MINUTES)
        for entry in list(candidates(profile.user, local.date())[:LOOKBACK_DAYS * 2]):
            if calls >= MAX_CALLS_PER_NIGHT or fails >= MAX_FAILURES_PER_NIGHT:
                break
            if not journal_assist._entry_text(entry):
                continue
            if entry.updated_at and entry.updated_at > settled and not force:
                continue
            tried_key = f'jtitle:tried:{entry.pk}:{night}'
            if _cache_get(tried_key):
                continue
            calls += 1
            _cache_set(calls_key, calls)
            _cache_set(tried_key, 1)
            try:
                got = journal_assist.autofill(profile, entry, mood=False)
            except (ai_tasks.AIProviderError, journal_assist.AutofillError) as e:
                if _rate_limited(e):
                    # Not this entry's fault: try it again after the pause.
                    _cache_set(tried_key, 0)
                    _cache_set(_pause_key(profile.user_id), 1, BACKLOG_INTERVAL_S)
                    logger.info('Night journal titles for user %s paused: rate-limited', profile.user_id)
                    break
                fails += 1
                _cache_set(fails_key, fails)
                logger.warning('Night journal title for user %s (%s) failed: %s',
                               profile.user_id, entry.date, e)
                continue
            except Exception:
                fails += 1
                _cache_set(fails_key, fails)
                logger.exception('Night journal title for user %s (%s) crashed', profile.user_id, entry.date)
                continue
            if got.get('title') or got.get('note'):
                written += 1
            if pause:
                time.sleep(pause)
    return written


def backlog_for(profile, pause=BACKLOG_PAUSE_S):
    """Title this account's untitled days with something written, one at a time,
    newest first, until none are left or the provider says no. Titles only: notes
    across the whole history would put AI text on the map for every old day.
    Returns how many got a title. Raises nothing."""
    from . import ai_tasks, journal_assist
    from .models import JournalEntry
    from .tz_utils import user_timezone

    if not (profile.ai_configured and profile.journal_auto_title):
        return 0
    if _cache_get(_pause_key(profile.user_id)):
        return 0
    settled = timezone.now() - timedelta(minutes=SETTLE_MINUTES)
    todo = list(JournalEntry.objects.filter(user=profile.user, title='')
                .filter(~Q(body='') | ~Q(quick_note='')).order_by('-date')
                .values_list('pk', flat=True))
    written = 0
    called = False
    for pk in todo:
        skip_key = f'jtitle:unusable:{pk}'
        if _cache_get(skip_key):
            continue
        # Re-read each one: a title may have been typed since the list was taken.
        entry = JournalEntry.objects.filter(pk=pk, title='').first()
        if entry is None or not journal_assist._entry_text(entry):
            continue
        if entry.updated_at and entry.updated_at > settled:
            continue
        if called and pause:
            time.sleep(pause)
        called = True
        try:
            with user_timezone(profile.user_id):   # the day's places, in the user's own day
                got = journal_assist.autofill(profile, entry, mood=False, note=False)
        except journal_assist.AutofillError as e:
            _cache_set(skip_key, 1, UNUSABLE_SKIP_S)
            logger.info('Journal title backlog for user %s (%s) unusable: %s',
                        profile.user_id, entry.date, e)
            continue
        except ai_tasks.AIProviderError as e:
            if _rate_limited(e):
                _cache_set(_pause_key(profile.user_id), 1, BACKLOG_INTERVAL_S)
            logger.info('Journal title backlog for user %s stopped after %s: %s',
                        profile.user_id, written, e)
            break
        except Exception:
            logger.exception('Journal title backlog for user %s (%s) crashed', profile.user_id, entry.date)
            break
        if got.get('title'):
            written += 1
    return written


def _backlog_due(user_id):
    """True at most once per BACKLOG_INTERVAL_S per account."""
    key = f'jtitle:backlog:{user_id}'
    if _cache_get(key):
        return False
    # A minute short of the hour, so the 30-minute sweep doesn't land just
    # before the key expires and push the run to 90 minutes.
    _cache_set(key, 1, BACKLOG_INTERVAL_S - 60)
    return True


def _sweep():
    from .models import UserProfile
    profiles = (UserProfile.objects.filter(ai_ask_enabled=True, journal_auto_title=True)
                .exclude(ai_base_url='').exclude(ai_api_key='').exclude(ai_model='')
                .select_related('user'))
    for profile in profiles:
        try:
            with _user_lock(profile.user_id) as got:
                if got:
                    pregenerate_for(profile)
                    if _backlog_due(profile.user_id):
                        backlog_for(profile)
        except Exception:
            logger.exception('Night journal titling failed for user %s', profile.user_id)


def _scheduler_loop():
    # Started from apps.ready(), i.e. during apps.populate(); see scheduler_utils.
    from .scheduler_utils import wait_for_app_registry, idle_sleep
    wait_for_app_registry()
    while True:
        try:
            close_old_connections()
            _sweep()
        except Exception:
            logger.exception('Journal title scheduler error')
        idle_sleep(CHECK_INTERVAL_S)


def start_journal_title_scheduler():
    """Start the nightly journal-title sweep thread (called once on app startup)."""
    global _scheduler_thread
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return
    _scheduler_thread = threading.Thread(target=_scheduler_loop, daemon=True)
    _scheduler_thread.start()
    logger.info('Journal title scheduler started')
