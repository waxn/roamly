"""Run the background schedulers in one process only.

gunicorn starts several workers and each ran ``apps.ready()``, so every
scheduler loop ran once per worker: three copies of ~18 loops, each with its
own Postgres connection, against a default ``max_connections`` of 100. The
loops are safe to duplicate (each job claims its own row or advisory lock),
but the copies bought nothing and cost connections.

The process that holds a session-level PostgreSQL advisory lock is the one
that runs them. The lock sits on a dedicated psycopg connection opened outside
Django's connection handling, because Django recycles its own connections
(``CONN_MAX_AGE``, ``close_old_connections``), and closing the connection would
silently release the lock. Other workers retry every minute, so when the
holder exits (``--max-requests`` recycles workers) another takes over. The
holder pings its connection on the same beat and re-takes the lock if
Postgres dropped it; if another worker took it in between, both now run the
loops until one restarts, which is the old behaviour and harmless.

With a non-PostgreSQL database there is nothing to lock on, so the
schedulers just run.
"""
import logging
import threading
import time

logger = logging.getLogger(__name__)

# 'RSCH' + 1: distinct from the per-job namespaces used with the two-int form.
LOCK_KEY = 0x52534348_0001
RETRY_S = 60

_lock_conn = None
_thread = None


def _open_raw_connection():
    from django.db import connections
    wrapper = connections['default']
    conn = wrapper.get_new_connection(wrapper.get_connection_params())
    conn.autocommit = True
    return conn


def try_acquire():
    """Take the leader lock on a fresh dedicated connection. True if held."""
    global _lock_conn
    conn = None
    try:
        conn = _open_raw_connection()
        with conn.cursor() as cur:
            cur.execute('SELECT pg_try_advisory_lock(%s)', [LOCK_KEY])
            got = bool(cur.fetchone()[0])
    except Exception:
        logger.exception('Scheduler leader lock: could not reach the database')
        got = False
    if got:
        _lock_conn = conn
    elif conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    return got


def still_held():
    """Whether the lock connection is alive (and so still holds the lock)."""
    if _lock_conn is None:
        return False
    try:
        with _lock_conn.cursor() as cur:
            cur.execute('SELECT 1')
        return True
    except Exception:
        return False


def release():
    """Drop the lock (tests; a process exit releases it anyway)."""
    global _lock_conn
    if _lock_conn is not None:
        try:
            _lock_conn.close()
        except Exception:
            pass
    _lock_conn = None


def _uses_postgres():
    from django.db import connections
    return connections['default'].vendor == 'postgresql'


def _leader_loop(start):
    from .scheduler_utils import wait_for_app_registry
    wait_for_app_registry()
    started = False
    warned = False
    while True:
        if not started:
            if try_acquire():
                logger.info('This process runs the schedulers')
                started = True
                start()
        elif not still_held():
            release()
            if try_acquire():
                logger.warning('Scheduler leader lock was lost and taken back')
                warned = False
            elif not warned:
                logger.error('Scheduler leader lock lost to another process; '
                             'schedulers run in both until one restarts')
                warned = True
        time.sleep(RETRY_S)


def run_schedulers_once(start):
    """Call ``start()`` in exactly one process of this database's deployment."""
    global _thread
    if not _uses_postgres():
        start()
        return
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_leader_loop, args=(start,), daemon=True,
                               name='scheduler-leader')
    _thread.start()
