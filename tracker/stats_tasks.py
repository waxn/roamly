"""Nightly precomputation of the heavy Stats / Visits / Places payloads.

The Stats, Visits and Places pages aggregate the user's *entire* location
history (dwell-time per city, gated distance, per-place radius scans). Doing that
live on every visit is slow — and because a tracking phone pushes points
constantly, the per-user response cache (`cache_gen`) is busted continuously, so
those pages almost never hit a warm cache.

This module computes everything once and stores it on the per-user
``StatsSnapshot`` row, which the API views serve instantly. It is **decoupled
from cache_gen on purpose**: snapshots refresh once a night (the scheduler below)
or on demand (the "recalculate" button), not on every push.

A refresh is **incremental by default**: the expensive streaming work is cached
per UTC day in ``StatsSnapshot.partials_json`` (see ``stats_partials``), so a run
only re-reads the days that could have changed — since the last completed run,
plus an overlap — and rolls the all-time payloads up from the day map. A full
whole-history pass still happens whenever it must (first run, a version bump, or
history appearing *before* what the map covers) and can always be asked for
explicitly from the recalculate menu.

No external scheduler/queue — mirrors ``backup_tasks``: a daemon thread started
from ``apps.ready()`` loops and runs due work.
"""

import logging
import threading
from .scheduler_utils import db_thread, idle_sleep
from contextlib import contextmanager
from datetime import timedelta

from django.db import connection, close_old_connections
from django.utils import timezone


logger = logging.getLogger(__name__)

_threads = {}            # user_id -> on-demand compute thread (in-process guard)
_scheduler_thread = None
SCHEDULER_CHECK_INTERVAL = 900   # 15 min between nightly sweeps
# A snapshot whose compute thread was killed mid-run (process restart/redeploy —
# the daemon thread dies with the process) is left status='running' in the DB
# forever. Without recovery the scheduler skips it for good and every Stats
# request falls back to a full live whole-history recompute. Treat a 'running'
# row older than this as dead and reclaimable. (SQLite-only fallback guard — on
# PostgreSQL the advisory lock below is the real single-flight guard.)
STALE_RUNNING_S = 1800           # 30 min

# How far back the nightly quality-flag scan looks. Bounded so the piggybacked scan stays
# cheap next to the stats recompute; Diagnostics still offers an all-time run on demand.
FLAG_SCAN_DAYS = 7

# Advisory-lock namespace (first of the two int4 keys) so our per-user compute
# locks never collide with other pg_advisory_lock users in the same database.
_LOCK_NAMESPACE = 0x52414d4c       # 'RAML'


@contextmanager
def _user_compute_lock(user_id):
    """Yield ``True`` iff this thread holds the exclusive compute lock for ``user_id``.

    On PostgreSQL this is a **session advisory lock** — the true single-flight
    guard. It guarantees at most one heavy snapshot compute per user across all
    gunicorn workers and threads *regardless of how long the compute takes*, and
    PostgreSQL auto-releases it if the holding connection/process dies, so a
    killed compute can never wedge it (unlike a status='running' DB row). This is
    what stops concurrent full-history recomputes from piling up into a CPU /
    web↔db-traffic storm.

    On SQLite (no advisory locks) it is a no-op that always yields ``True``; the
    atomic status claim in ``compute_snapshot`` is the dedupe guard there.
    """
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


def compute_snapshot(user_id):
    """Recompute and store the whole snapshot for one user. Holds a per-user
    single-flight lock (PostgreSQL advisory lock; SQLite atomic claim) for the
    whole compute so concurrent workers / the recalculate button can't double-run
    — overlapping full-history recomputes are what pin CPU and saturate web↔db."""
    from django.db.models import Q
    from django.contrib.auth.models import User
    from .models import Location, StatsSnapshot
    from .views import (
        _compute_overview_from_qs, _compute_distance_from_qs,
        _compute_visits_from_qs, _compute_yearly_payload, _compute_places_payload,
        _compute_transport_breakdown_from_qs, _flag_suspicious_locations,
    )
    from .tz_utils import user_timezone

    # Resolve the row's pk without dragging the (potentially multi-MB) JSON
    # columns over the wire — we only need it to claim the row.
    snap_id = StatsSnapshot.objects.filter(user_id=user_id).values_list('id', flat=True).first()
    if snap_id is None:
        snap_id = StatsSnapshot.objects.get_or_create(user_id=user_id)[0].pk

    # Single-flight guard. On PostgreSQL the advisory lock makes overlapping
    # full-history recomputes structurally impossible — no matter how long a
    # compute runs — which is what prevents the concurrent-recompute CPU / db
    # traffic storm. Bail instantly if another worker already holds it.
    with _user_compute_lock(user_id) as got_lock:
        if not got_lock:
            return  # another worker is already computing this user

        if connection.vendor == 'postgresql':
            # We definitively hold the exclusive lock, so just record state; no
            # need to guess at staleness. This also self-heals a row left
            # 'running' by a killed process the instant its lock frees.
            StatsSnapshot.objects.filter(pk=snap_id).update(
                status='running', started_at=timezone.now(), error='')
        else:
            # SQLite has no advisory lock: fall back to an atomic DB claim that
            # takes the row only if it isn't freshly running. This both dedupes
            # concurrent threads and self-heals a stale 'running' claim.
            stale_cutoff = timezone.now() - timedelta(seconds=STALE_RUNNING_S)
            claimed = StatsSnapshot.objects.filter(pk=snap_id).filter(
                ~Q(status='running') | Q(started_at__isnull=True) | Q(started_at__lt=stale_cutoff)
            ).update(status='running', started_at=timezone.now(), error='')
            if not claimed:
                return  # already being computed elsewhere

        try:
            user = User.objects.get(id=user_id)
            all_qs = Location.objects.filter(device__user=user)

            # Label what was recorded since the last pass before the snapshot's
            # transport breakdown reads the labels. Already per-user and
            # single-flighted by the lock above, like the quality scan below;
            # a failure here must not cost the user their stats.
            try:
                from .transport_tasks import classify_backlog
                labelled = classify_backlog(user_id)
                if labelled:
                    logger.info(f"Labelled transport mode on {labelled} point(s) for user {user_id}")
            except Exception:
                logger.exception(f"Transport detection backlog failed for user {user_id}")

            # The snapshot bakes in day boundaries — _compute_distance_from_qs
            # keys its buckets by local day, _compute_yearly_payload starts its
            # week/month/year at local midnight — so the worker has to compute
            # under the same zone a request would. This thread has no request to
            # inherit one from, hence activating it explicitly here.
            with user_timezone(user):
                overview = _compute_overview_from_qs(all_qs, user)
                overview['distance'] = _compute_distance_from_qs(all_qs, 'daily')
                visits = _compute_visits_from_qs(all_qs.exclude(city=''))
                yearly = _compute_yearly_payload(user, visits=visits)
                places = _compute_places_payload(user)
                transport = _compute_transport_breakdown_from_qs(all_qs)

            StatsSnapshot.objects.filter(pk=snap_id).update(
                stats_json=overview, visits_json=visits, yearly_json=yearly,
                places_json=places, transport_json=transport, status='done', error='',
                computed_at=timezone.now(),
            )
            logger.info(f"Stats snapshot computed for user {user_id}")

            # Piggyback the quality scan on the nightly pass: it is already per-user,
            # already single-flighted by the lock above, and trivial next to the
            # full-history stats work. Bounded to the trailing week so it stays cheap —
            # the all-time scan is still available on demand from Diagnostics. Kept out
            # of the transaction-critical part above: a scan failure must not mark an
            # otherwise-good snapshot as errored.
            try:
                flagged = _flag_suspicious_locations(
                    user, window_start=timezone.now() - timedelta(days=FLAG_SCAN_DAYS))
                if flagged:
                    logger.info(f"Flagged {flagged} suspect point(s) for user {user_id}")
            except Exception:
                logger.exception(f"Quality flag scan failed for user {user_id}")

            # All-time map precompute (heatmap cells + month track chunks), on the
            # same per-user lock. Runs after the transport labelling above, whose
            # `plane` labels it reads. Its own failure must not error the snapshot.
            try:
                from . import map_precompute
                map_precompute.run(user_id)
            except Exception:
                logger.exception(f"Map precompute failed for user {user_id}")

            # December and January: have the year's Wrapped counted before it is opened.
            try:
                from . import wrapped
                with user_timezone(user):
                    wrapped.prewarm(user_id)
            except Exception:
                logger.exception(f"Wrapped prewarm failed for user {user_id}")
        except Exception as e:
            logger.exception(f"Stats snapshot failed for user {user_id}")
            StatsSnapshot.objects.filter(pk=snap_id).update(status='error', error=str(e)[:500])


def start_stats_compute(user_id):
    """Kick an on-demand recompute in the background (the recalculate button)."""
    t = _threads.get(user_id)
    if t is not None and t.is_alive():
        return 'running'
    t = db_thread(compute_snapshot, args=(user_id,))
    _threads[user_id] = t
    t.start()
    return 'started'


def get_status(user_id):
    from .models import StatsSnapshot
    # Only the small status columns — never pull the JSON blobs (this is polled
    # every 2s by the recalculate bar; SELECT *'ing the multi-MB payload here was
    # a major source of web↔db traffic).
    snap = (StatsSnapshot.objects
            .filter(user_id=user_id)
            .values('status', 'computed_at', 'error')
            .first())
    if not snap:
        return {'status': 'idle', 'computed_at': None, 'error': ''}
    return {
        'status': snap['status'],
        'computed_at': snap['computed_at'].isoformat() if snap['computed_at'] else None,
        'error': snap['error'] or '',
    }


def _stats_scheduler_loop():
    """Refresh every user's snapshot once per local day. The first sweep after
    midnight recomputes everyone; later sweeps skip users already done today, so
    it's restart-safe (no missed-cron, no duplicate runs)."""
    from .models import StatsSnapshot, Device
    from .tz_utils import user_timezone

    # Started from apps.ready(), i.e. during apps.populate() — so the first
    # sweep below would otherwise race the tail of startup. See the helper.
    from .scheduler_utils import wait_for_app_registry
    wait_for_app_registry()

    while True:
        try:
            # This daemon thread has no request/response cycle, so Django never
            # fires the request_started/request_finished signals that normally
            # enforce CONN_MAX_AGE and discard broken connections. We sleep 900s
            # between sweeps — longer than conn_max_age (600s) — so the held
            # connection is always obsolete by the next pass, and a DB restart /
            # network blip leaves it errored. Without this call the first stale
            # connection makes every subsequent sweep raise (caught + swallowed
            # below), silently freezing snapshots forever. Closing here forces a
            # fresh, healthy connection for each sweep.
            close_old_connections()

            # Ask Device, not Location. This was
            #   SELECT DISTINCT d.user_id FROM tracker_location JOIN tracker_device
            # — a full scan of the largest table in the app plus a hash aggregate,
            # to answer a question a table with a handful of rows already holds.
            # And with no sweep-level lock it ran once per gunicorn worker every
            # 15 minutes: ~288 full-table scans a day on a 3-worker instance.
            #
            # Keep the .order_by(): a values_list(...).distinct() inherits the
            # model's Meta.ordering, which forces the ordering column into the
            # SELECT and breaks the DISTINCT. That bug once made this return one
            # row per timestamp rather than one per user. Device has no
            # Meta.ordering today, but the call is cheap and the failure is
            # silent, so it stays.
            user_ids = list(
                Device.objects.order_by()
                .values_list('user_id', flat=True)
                .distinct()
            )
            for uid in user_ids:
                if uid is None:
                    continue
                # Only the computed_at column — never drag the JSON payload per
                # user/sweep. If it was already refreshed today, skip it.
                snap = (StatsSnapshot.objects
                        .filter(user_id=uid)
                        .values('computed_at')
                        .first())
                # "Today" is per user now that snapshots bucket by local day, so
                # the freshness test has to be made in that user's own zone —
                # one shared localdate() would recompute a user whose day hasn't
                # turned over yet, and skip one whose has.
                with user_timezone(uid):
                    fresh = bool(
                        snap and snap['computed_at']
                        and timezone.localtime(snap['computed_at']).date() >= timezone.localdate()
                    )
                if fresh:
                    continue
                # compute_snapshot's advisory lock makes this a cheap no-op if a
                # compute is already in flight (this or another worker), so we no
                # longer need a fragile time-based "is it running" guess here.
                compute_snapshot(uid)
        except Exception:
            logger.exception("Stats scheduler error")

        idle_sleep(SCHEDULER_CHECK_INTERVAL)


def start_stats_scheduler():
    """Start the nightly snapshot scheduler thread (called once on app startup)."""
    global _scheduler_thread
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return
    _scheduler_thread = threading.Thread(target=_stats_scheduler_loop, daemon=True)
    _scheduler_thread.start()
    logger.info("Stats snapshot scheduler started")
