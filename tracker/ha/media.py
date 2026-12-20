"""Media mirroring: the backup server keeps an exact copy of MEDIA_ROOT.

The database is replicated by sync.py; uploaded files (journal photos, trip
blog videos, profile pictures) are not rows, so they come over here, on the
same signed and encrypted channel. No SSH, cron or rsync on either machine.

Every 15 minutes the backup asks for a manifest (relative path, size, mtime in
nanoseconds of every regular file), downloads what is new or changed, and
deletes what the main server no longer has. Each file lands in a temp folder
first and is renamed into place only when its size matches, so a half-copied
file is never served. A run stops after ``RUN_BUDGET`` and the next one carries
on, so the first copy of a large media folder spreads over several runs
without blocking the health checks (it runs in its own thread).

Guards:

* paths are checked on both sides: nothing outside MEDIA_ROOT, no symlinks,
  nothing under the temp folder;
* a run that would delete more than half of the backup's files (and over 50)
  deletes nothing and emails instead: a main server whose media volume failed
  to mount must not empty the backup too;
* nothing is downloaded while the disk would drop below the reserve.
"""

import logging
import os
import posixpath
import shutil
import stat
import threading
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

TMP_DIR = '.ha-tmp'
RUN_BUDGET_S = 25 * 60
MASS_DELETE_MIN = 50
MASS_DELETE_FRACTION = 0.5
DISK_RESERVE = 512 * 1024 ** 2      # keep this much free after every download
ALERT_AFTER_FAILED_RUNS = 3

_LOCK_NAMESPACE = 0x52414d4c        # 'RAML'
_LOCK_KEY = 0x4d45                  # 'ME'
_running = threading.Lock()


class MediaError(Exception):
    pass


def _root():
    return os.path.realpath(settings.MEDIA_ROOT)


def safe_rel(rel):
    """``rel`` normalised, or None if it is not a plain path inside MEDIA_ROOT."""
    if not isinstance(rel, str) or not rel or '\x00' in rel or '\\' in rel:
        return None
    norm = posixpath.normpath(rel)
    if norm.startswith(('/', '..')) or norm in ('.', '') or norm.split('/')[0] == TMP_DIR:
        return None
    if any(part in ('..', '') for part in norm.split('/')):
        return None
    return norm


def _resolve(rel):
    """Absolute path for a safe ``rel``, refusing anything that resolves outside
    MEDIA_ROOT (a symlinked folder, for one)."""
    norm = safe_rel(rel)
    if norm is None:
        return None
    root = _root()
    full = os.path.join(root, *norm.split('/'))
    real = os.path.realpath(full)
    if real != full or not real.startswith(root + os.sep):
        return None
    return full


def scan():
    """{rel: [size, mtime_ns]} for every regular, non-symlinked file."""
    root = _root()
    out = {}
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == '.':
            dirnames[:] = [d for d in dirnames if d != TMP_DIR]
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            if safe_rel(rel) != rel:
                continue
            out[rel] = [st.st_size, st.st_mtime_ns]
    return out


# ── primary side ──────────────────────────────────────────────────────────────

def open_for_peer(rel):
    full = _resolve(rel)
    if full is None:
        raise MediaError('not a media path')
    try:
        st = os.lstat(full)
    except OSError:
        raise MediaError('no such file') from None
    if not stat.S_ISREG(st.st_mode):
        raise MediaError('not a regular file')
    return open(full, 'rb')


# ── backup side ───────────────────────────────────────────────────────────────

def _free():
    try:
        return shutil.disk_usage(_root()).free
    except OSError:
        return 0


def _fetch(rel, size, mtime_ns):
    from .sync import peer_request
    target = _resolve(rel)
    if target is None:
        raise MediaError(f'refused unsafe path {rel!r}')
    tmp_dir = os.path.join(_root(), TMP_DIR)
    os.makedirs(tmp_dir, exist_ok=True)
    tmp = os.path.join(tmp_dir, uuid.uuid4().hex)
    from .sync import PeerIncompatible
    try:
        # The path goes in the (encrypted) body, not the URL: a tunnel sees URLs.
        resp = peer_request('POST', '/api/ha/media/file/', json_body={'p': rel}, timeout=600)
    except PeerIncompatible as e:
        if 'HTTP 404' in str(e):
            return False     # deleted on the primary since the manifest; the next run drops it
        raise
    try:
        written = 0
        with open(tmp, 'wb') as out:
            reader = resp.raw
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > size:
                    break
                out.write(chunk)
        if written != size:
            os.remove(tmp)
            return False   # changed on the main server since the manifest: next run
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.utime(tmp, ns=(mtime_ns, mtime_ns))
        os.replace(tmp, target)
        return True
    finally:
        resp.close()
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _prune_empty_dirs(paths):
    root = _root()
    for d in sorted({os.path.dirname(p) for p in paths}, key=len, reverse=True):
        while d and d.startswith(root + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)


def sync_media(accept_deletes=False):
    """One mirroring run. Returns a stats dict; raises on a failed run."""
    from .sync import peer_request
    from . import alerts
    started = time.monotonic()
    remote_raw = peer_request('GET', '/api/ha/media/manifest/', timeout=600).json()['files']
    remote = {}
    for rel, meta in remote_raw.items():
        norm = safe_rel(rel)
        if norm != rel or not isinstance(meta, list) or len(meta) != 2:
            continue
        remote[rel] = (int(meta[0]), int(meta[1]))
    local = scan()
    todo = [(rel, s, m) for rel, (s, m) in remote.items()
            if local.get(rel) != [s, m]]
    todo.sort(key=lambda t: t[1])   # small files first: most of them land in the first run
    gone = [rel for rel in local if rel not in remote]

    stats = {'files': len(remote), 'bytes': sum(s for s, _ in remote.values()),
             'to_copy': len(todo), 'copied': 0, 'copied_bytes': 0, 'deleted': 0,
             'skipped_changed': 0, 'held_deletes': 0, 'disk_full': False, 'complete': False}

    for rel, size, mtime_ns in todo:
        if time.monotonic() - started > RUN_BUDGET_S:
            break
        if _free() - size < DISK_RESERVE:
            stats['disk_full'] = True
            break
        if _fetch(rel, size, mtime_ns):
            stats['copied'] += 1
            stats['copied_bytes'] += size
        else:
            stats['skipped_changed'] += 1

    if gone:
        mass = not accept_deletes and len(gone) > MASS_DELETE_MIN and len(gone) > MASS_DELETE_FRACTION * max(1, len(local))
        if mass:
            stats['held_deletes'] = len(gone)
            alerts.raise_alert(
                'media_deletes', 'Media mirroring held back a mass delete',
                f"The main server's media folder is missing {len(gone)} of the backup's {len(local)} "
                "files. That looks more like a media volume that failed to mount than like real "
                "deletions, so the backup deleted nothing and keeps its copies. If the files really "
                "were deleted on purpose, turn media mirroring off and on again in the backup's admin "
                "panel (Backup server) to accept the deletions.", remind=timedelta(hours=24))
        else:
            removed = []
            for rel in gone:
                full = _resolve(rel)
                if full is None:
                    continue
                try:
                    os.remove(full)
                    removed.append(full)
                except FileNotFoundError:
                    pass
            _prune_empty_dirs(removed)
            stats['deleted'] = len(removed)
            alerts.clear_alert('media_deletes', 'Media deletions are being mirrored again')
    else:
        alerts.clear_alert('media_deletes', 'Media deletions are being mirrored again')

    stats['complete'] = (stats['copied'] + stats['skipped_changed'] == len(todo)) and not stats['disk_full']
    return stats


def accept_mass_delete():
    """Called when an admin turns mirroring back on: the next run may delete
    what the main server no longer has, however much that is."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(media_stats=dict(cfg.media_stats or {}, accept_deletes=True))


def run_if_due():
    """(Backup, from the HA tick.) Start a run in its own thread when one is due
    and none is running anywhere."""
    from ..models import HANodeConfig
    from .config import NORMAL, STANDBY, role
    cfg = HANodeConfig.load()
    if role() != STANDBY or not cfg.media_sync or cfg.state != NORMAL or not cfg.last_bootstrap_at:
        return False
    stats = cfg.media_stats or {}
    # A run that did not finish continues sooner than the regular interval.
    every = timedelta(minutes=2) if stats and not stats.get('complete', True) else timedelta(minutes=15)
    if cfg.last_media_sync_at and timezone.now() - cfg.last_media_sync_at < every:
        return False
    if not _running.acquire(blocking=False):
        return False
    HANodeConfig.objects.filter(pk=1).update(last_media_sync_at=timezone.now())
    from ..scheduler_utils import db_thread
    db_thread(_run_locked, name='ha-media').start()
    return True


def _run_locked():
    from django.db import connection
    from ..models import HANodeConfig
    from . import alerts
    from .health import log_event
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [_LOCK_NAMESPACE, _LOCK_KEY])
            if not cur.fetchone()[0]:
                return
        try:
            prev = HANodeConfig.load().media_stats or {}
            try:
                stats = sync_media(accept_deletes=bool(prev.get('accept_deletes')))
            except Exception as e:
                logger.exception('HA media sync failed')
                failures = int(prev.get('failures') or 0) + 1
                HANodeConfig.objects.filter(pk=1).update(
                    media_stats=dict(prev, failures=failures, last_error=str(e)[:300],
                                     complete=False, at=timezone.now().isoformat()))
                log_event(f"Media mirroring failed: {e}", error=True)
                if failures >= ALERT_AFTER_FAILED_RUNS:
                    alerts.raise_alert('media', 'Media mirroring is failing',
                                       f"Copying photos and other media to the backup server has failed "
                                       f"{failures} times in a row: {e}")
                return
            stats.update(failures=0, last_error='', at=timezone.now().isoformat())
            HANodeConfig.objects.filter(pk=1).update(media_stats=stats)
            alerts.clear_alert('media', 'Media mirroring works again')
            if stats['copied'] or stats['deleted']:
                log_event(f"Media: copied {stats['copied']} file(s), deleted {stats['deleted']}"
                          + ('' if stats['complete'] else '; continuing in the next run'))
            if stats['disk_full']:
                alerts.raise_alert('media_disk', 'Media mirroring paused: the backup disk is full',
                                   "The backup server stopped copying media because its disk is nearly "
                                   "full. Grow the disk or free space; it carries on by itself.",
                                   remind=timedelta(hours=24))
            else:
                alerts.clear_alert('media_disk', 'Media mirroring has disk space again')
        finally:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s, %s)", [_LOCK_NAMESPACE, _LOCK_KEY])
    finally:
        _running.release()
