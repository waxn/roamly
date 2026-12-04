"""The HA loop: one daemon thread per process, started from ``apps.ready()``.

Every gunicorn worker starts it; a PostgreSQL advisory lock per tick makes sure
only one of them does the work. Runs on both roles (it is exempt from the
scheduler switch that turns everything else off on a standby):

* standby, following:  health check every minute, Location delta every minute,
  changed tables every 15 minutes, Location bucket hashes every 6 hours
* standby, active/draining:  health check only (the primary drives failback)
* primary:  DNS check every 30 seconds (fence / failback)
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
    from .health import log_event
    try:
        return fn(*args)
    except Exception as e:
        logger.exception("HA %s failed", name)
        log_event(f"{name} failed: {e}", error=True)
        return None


def tick():
    from ..models import HANodeConfig
    from . import health, sync
    r = role()
    cfg = HANodeConfig.load()
    if r == PRIMARY:
        _run('DNS check', health.primary_tick, cfg)
        return
    if r != STANDBY or not cfg.peer_url:
        return
    healthy = True
    if _due(cfg.last_health_at, HEALTH_EVERY):
        healthy = _run('health check', health.standby_tick, cfg)
        cfg.refresh_from_db()
    elif cfg.last_health:
        healthy = any(v == 'ok' for v in cfg.last_health.values())
    if cfg.state != NORMAL or not healthy:
        return
    if cfg.last_bootstrap_at is None:
        return   # waits for "Bootstrap now" in the admin panel
    if _due(cfg.last_sync_at, LOCATIONS_EVERY):
        _run('Location sync', sync.sync_locations)
    if _due(cfg.last_tables_sync_at, TABLES_EVERY):
        _run('table sync', sync.sync_tables)
    if _due(cfg.last_bucket_check_at, BUCKETS_EVERY):
        _run('Location check', sync.check_location_buckets)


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
