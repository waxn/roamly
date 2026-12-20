"""The HA loop: one daemon thread per process, started from ``apps.ready()``.

Every gunicorn worker starts it; a PostgreSQL advisory lock per tick makes sure
only one of them does the work. Runs on both roles (it is exempt from the
scheduler switch that turns everything else off on a standby):

* standby, following:  health check every minute, Location delta every minute,
  changed tables every 15 minutes, Location bucket hashes every 6 hours, media
  mirroring every 15 minutes (in its own thread, media.py)
* standby, active/draining:  health check only (the primary drives failback)
* primary:  DNS check every 30 seconds (fence / failback)
* both:  watchdogs every tick (peer gone quiet, peer loop stalled, version
  drift, low disk), each an alert email that opens and closes by itself
"""

import logging
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

from django.db import close_old_connections, connection
from django.utils import timezone

from ..scheduler_utils import wait_for_app_registry
from .config import NORMAL, PRIMARY, STANDBY, role

logger = logging.getLogger(__name__)

TICK_S = 30
HEALTH_EVERY = timedelta(seconds=60)
LOCATIONS_EVERY = timedelta(seconds=60)
TABLES_EVERY = timedelta(minutes=15)
BUCKETS_EVERY = timedelta(hours=6)

_LOCK_NAMESPACE = 0x52414d4c   # 'RAML', shared with the other schedulers
_LOCK_KEY = 0x4841             # 'HA'

_thread = None


@contextmanager
def _tick_lock():
    if connection.vendor != 'postgresql':
        yield True
        return
    with connection.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [_LOCK_NAMESPACE, _LOCK_KEY])
        got = cur.fetchone()[0]
    try:
        yield got
    finally:
        if got:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, %s)", [_LOCK_NAMESPACE, _LOCK_KEY])


def _due(last, every):
    """Timing lives on HANodeConfig, not in this process: the advisory lock
    lets any one of the workers take a tick, so per-process timers would let
    each of them think a job was due."""
    return last is None or timezone.now() - last >= every


def _run(name, fn, *args):
    """(ok, result) of one step; a failure is logged, never raised."""
    from .health import log_event
    try:
        return True, fn(*args)
    except Exception as e:
        logger.exception("HA %s failed", name)
        log_event(f"{name} failed: {e}", error=True)
        return False, str(e)


SYNC_ALERT_AFTER = 3
PEER_SILENT_AFTER = timedelta(minutes=30)
PEER_LOOP_STALE = timedelta(minutes=5)
VERSION_GRACE = timedelta(minutes=30)   # the self-updater runs every 15
DISK_MIN_FREE = 1024 ** 3          # 1 GiB
DISK_MIN_FREE_FRACTION = 0.05


def tick():
    from ..models import HANodeConfig
    from . import health, media, sync
    r = role()
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(last_tick_at=timezone.now())
    cfg = HANodeConfig.load()
    _run('watchdog', watchdogs, cfg)
    if r == PRIMARY:
        _run('DNS check', health.primary_tick, cfg)
        return
    if r != STANDBY or not cfg.peer_url:
        return
    healthy = True
    if _due(cfg.last_health_at, HEALTH_EVERY):
        ok, healthy = _run('health check', health.standby_tick, cfg)
        healthy = bool(healthy) if ok else False
        cfg.refresh_from_db()
    elif cfg.last_health:
        healthy = any(v == 'ok' for v in cfg.last_health.values())
    if cfg.state != NORMAL or not healthy:
        return
    if cfg.last_bootstrap_at is None:
        return   # waits for the bootstrap (pairing runs it; or the admin panel button)
    steps = []
    if _due(cfg.last_sync_at, LOCATIONS_EVERY):
        steps.append(('Location sync', _run('Location sync', sync.sync_locations)))
    if _due(cfg.last_tables_sync_at, TABLES_EVERY):
        steps.append(('table sync', _run('table sync', sync.sync_tables)))
    if _due(cfg.last_bucket_check_at, BUCKETS_EVERY):
        steps.append(('Location check', _run('Location check', sync.check_location_buckets)))
    if steps:
        _sync_outcome(cfg, steps)
    _run('media mirroring', media.run_if_due)


def _sync_outcome(cfg, steps):
    """Count failed sync runs and alert after a few in a row (a single blip is
    normal); a clean run closes the alert."""
    from ..models import HANodeConfig
    from . import alerts
    failed = [(name, err) for name, (ok, err) in steps if not ok]
    if not failed:
        if cfg.sync_failures:
            HANodeConfig.objects.filter(pk=1).update(sync_failures=0)
        alerts.clear_alert('sync', 'Syncing from the main server works again')
        return
    n = cfg.sync_failures + 1
    HANodeConfig.objects.filter(pk=1).update(sync_failures=n)
    if n >= SYNC_ALERT_AFTER:
        detail = '\n'.join(f"  {name}: {err}" for name, err in failed)
        alerts.raise_alert(
            'sync', 'The backup server is falling behind',
            f"Copying data from the main server has failed {n} times in a row:\n{detail}\n\n"
            "The main server answers health checks, so this is not an outage, but the backup's copy "
            "is getting stale. If the error mentions different versions, update the backup server "
            "to the main server's version.")


def watchdogs(cfg):
    """Checks that catch a node that broke quietly. Each one is an alert that
    opens and closes by itself."""
    from django.conf import settings
    from . import alerts
    r = role()
    now = timezone.now()
    info = cfg.peer_info or {}

    # The backup pulls something every minute. Silence for half an hour means
    # it is down, stuck, or cut off, and only the main server can notice.
    if r == PRIMARY and cfg.peer_url and cfg.last_peer_seen_at:
        quiet = now - cfg.last_peer_seen_at
        if quiet > PEER_SILENT_AFTER:
            alerts.raise_alert(
                'peer_silent', 'The backup server has gone quiet',
                f"The backup server hasn't contacted the main server for {int(quiet.total_seconds() // 60)} "
                "minutes (it normally does every minute). It may be down, out of disk, or unable to reach "
                "this server. Until it is back, there is no failover and its copy is getting stale.")
        else:
            alerts.clear_alert('peer_silent', 'The backup server is back in touch')

    # The other node answers, but its HA loop stopped ticking.
    seen = _parse(info.get('seen_at'))
    tick_at = _parse(info.get('last_tick_at'))
    if seen and now - seen < timedelta(minutes=5) and tick_at:
        other = 'backup server' if r == PRIMARY else 'main server'
        if seen - tick_at > PEER_LOOP_STALE:
            alerts.raise_alert(
                'peer_loop', f"The {other}'s failover loop has stopped",
                f"The {other} answers, but its failover loop last ran at {tick_at:%Y-%m-%d %H:%M} UTC. "
                f"Restart it: sudo docker compose restart web (on the {other}).")
        else:
            alerts.clear_alert('peer_loop', 'The failover loop on the other server runs again')

    # Version drift stops the sync; say so before anyone wonders.
    from roamly import __version__
    peer_version = info.get('version')
    if r == STANDBY and seen and now - seen < timedelta(minutes=10) and peer_version:
        _want_version(peer_version)
    if seen and now - seen < timedelta(minutes=10) and peer_version:
        from django.core.cache import cache
        if peer_version != __version__:
            # A routine upgrade: the self-updater follows within 15 minutes,
            # and the main server's own restart takes a moment. Only a
            # mismatch that outlasts that is a problem.
            first = cache.get('ha_version_mismatch_since')
            if first is None:
                first = time.time()
                cache.set('ha_version_mismatch_since', first, 86400)
            if time.time() - first >= VERSION_GRACE.total_seconds():
                alerts.raise_alert(
                    'version', 'The two servers run different Roamly versions',
                    f"This server runs {__version__}, the other one {peer_version}. The sync refuses to run "
                    "between different versions, so the backup's copy stops updating. Update the older one."
                    + (" A backup server installed with the setup script updates itself within 15 minutes."
                       if r == STANDBY else '')
                    + (f"\n\nIts self-updater last reported: {update_status()}" if r == STANDBY and update_status() else ''),
                    remind=timedelta(hours=24))
        else:
            cache.delete('ha_version_mismatch_since')
            alerts.clear_alert('version', 'Both servers run the same Roamly version again')

    # Disk: a full disk stops the database and the media copy alike.
    try:
        import shutil
        du = shutil.disk_usage(settings.MEDIA_ROOT)
        low = du.free < DISK_MIN_FREE or du.free < du.total * DISK_MIN_FREE_FRACTION
        if low:
            alerts.raise_alert(
                'disk', f"The {'backup' if r == STANDBY else 'main'} server is almost out of disk space",
                f"Only {du.free / 1024 ** 3:.1f} GB of {du.total / 1024 ** 3:.1f} GB is free. A full disk "
                "stops the database. Free some space or grow the disk."
                + (" Media mirroring pauses until there is room." if r == STANDBY else ''),
                remind=timedelta(hours=24))
        else:
            alerts.clear_alert('disk', 'Disk space is fine again')
    except OSError:
        pass


HA_DATA_DIR = '/app/data/ha'
_SEMVER = __import__('re').compile(r'^\d+\.\d+\.\d+$')


def _want_version(version):
    """(Backup.) Tell the host's self-updater (installed by the setup script)
    which release the main server runs. The version comes from the main
    server's authenticated ping answer; only a plain x.y.z is ever written, and
    the updater only pulls that tag of the official image. A no-op where the
    folder isn't mounted (a backup set up by hand)."""
    import os
    if not _SEMVER.match(str(version)) or not os.path.isdir(HA_DATA_DIR):
        return
    path = os.path.join(HA_DATA_DIR, 'want_version')
    try:
        with open(path) as f:
            if f.read().strip() == version:
                return
    except OSError:
        pass
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            f.write(version + '\n')
        os.replace(tmp, path)
    except OSError:
        logger.warning('HA: could not write %s', path, exc_info=True)


def update_status():
    """The self-updater's last result line, or ''."""
    import os
    try:
        with open(os.path.join(HA_DATA_DIR, 'update_status')) as f:
            return f.read().strip()[:200]
    except OSError:
        return ''


def _parse(iso):
    from django.utils.dateparse import parse_datetime
    try:
        return parse_datetime(iso) if iso else None
    except (TypeError, ValueError):
        return None


def _loop():
    wait_for_app_registry()
    time.sleep(20)   # let the app finish starting
    while True:
        try:
            close_old_connections()
            with _tick_lock() as got:
                if got:
                    tick()
        except Exception:
            logger.exception("HA loop tick failed")
        finally:
            close_old_connections()
        time.sleep(TICK_S)


def start_ha_scheduler():
    global _thread
    if role() not in (PRIMARY, STANDBY):
        return
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_loop, name='ha-scheduler', daemon=True)
    _thread.start()
