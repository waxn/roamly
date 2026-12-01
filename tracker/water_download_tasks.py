"""Download OSM water into WaterFeature (background thread), for boat detection.

A sibling of rail_download_tasks — the same daemon thread + singleton Job row +
worker token mechanics, the same Overpass politeness and failover, and it reuses
road_download_tasks' `_visited_boxes` for area selection: the ~2km cells anyone on
the instance travelled through, **including the cells between consecutive fixes**,
which is where a ferry crossing or an open-water leg is. Coverage is tracked
independently as ``DownloadedRegion(kind='water')``.

**Admin-only, instance-wide singleton** (`WaterDownloadJob`, pk=1): WaterFeature
has no user FK and is shared by everyone on the instance.

What is fetched per box (all `out body geom`):
  * ``natural=coastline`` ways — the sea is the right-hand side of one;
  * ``natural=water`` and ``waterway=riverbank`` *ways* — lakes, reservoirs and
    rivers mapped as an area. **Relations are not fetched**: a multipolygon like
    a Great Lake returns every member's geometry, which is enormous and is what
    would time Overpass out. Small ponds are dropped at store time;
  * ``route=ferry`` ways and relations — lines, so safe to fetch as relations.
"""

import logging
import secrets
import time

from .scheduler_utils import db_thread
from django.db import close_old_connections
from django.utils import timezone

from . import overpass
from .water import WATER_AVAILABLE_CACHE_KEY, parse_elements
from .road_download_tasks import (
    _visited_boxes, _mark_covered,
    OVERPASS_TIMEOUT, MAX_TIMEOUT_BISECT_DEPTH,
    BOXES_PER_REQUEST, MAX_ATTEMPTS, RETRY_BACKOFF_S, REQUEST_SLEEP_S,
    STALE_AFTER_S, INSERT_CHUNK, CONNECTIVITY_FAIL_LIMIT,
)

logger = logging.getLogger(__name__)

_running_thread = None

def _download_boxes(boxes, attempt=1, beat=None, depth=0):
    """Fetch water features intersecting any of `boxes`.

    Returns (features, failed_box_count, unreachable, error). The same
    retry-then-bisect on a reached-but-failing endpoint, fail-the-batch-fast on an
    unreachable pool, as road_download_tasks._download_boxes (see its docstring)."""
    clauses = []
    for (s, w, n, e) in boxes:
        bb = f'({s:.5f},{w:.5f},{n:.5f},{e:.5f})'
        clauses.append(f'  way["natural"="coastline"]{bb};')
        clauses.append(f'  way["natural"="water"]{bb};')
        clauses.append(f'  way["waterway"="riverbank"]{bb};')
        clauses.append(f'  way["route"="ferry"]{bb};')
        clauses.append(f'  relation["route"="ferry"]{bb};')
    query = (
        f'[out:json][timeout:{OVERPASS_TIMEOUT}];\n'
        f'(\n' + '\n'.join(clauses) + f'\n);\n'
        f'out body geom;\n'
    )
    res = overpass.overpass_query(query, beat=beat)

    def _halves():
        mid = len(boxes) // 2
        lf, lc, lu, le = _download_boxes(boxes[:mid], beat=beat, depth=depth + 1)
        rf, rc, ru, re_ = _download_boxes(boxes[mid:], beat=beat, depth=depth + 1)
        return lf + rf, lc + rc, lu and ru, le or re_

    if res.kind in ('http', 'timeout'):
        if attempt < MAX_ATTEMPTS:
            time.sleep(RETRY_BACKOFF_S * attempt)
            return _download_boxes(boxes, attempt + 1, beat, depth)
        if len(boxes) > 1 and (res.kind == 'http' or depth < MAX_TIMEOUT_BISECT_DEPTH):
            return _halves()
        logger.warning('Overpass %s for %d water box(es) via %s: %s',
                       res.kind, len(boxes), res.endpoint, res.error)
        return [], len(boxes), False, res

    if res.kind == 'unreachable':
        if attempt < MAX_ATTEMPTS:
            time.sleep(RETRY_BACKOFF_S * attempt)
            return _download_boxes(boxes, attempt + 1, beat, depth)
        logger.warning('No Overpass endpoint reachable, failing batch of %d boxes: %s',
                       len(boxes), res.error)
        return [], len(boxes), True, res

    result = res.data
    if result.get('remark'):
        logger.warning('Overpass remark on water download: %s', result['remark'])
        if len(boxes) > 1:
            return _halves()
    return parse_elements(result.get('elements', [])), 0, False, None


def _store(features):
    """bulk_create with ignore_conflicts. Returns how many were added."""
    from django.contrib.gis.geos import LineString, MultiLineString, Polygon
    from .models import WaterFeature

    added = 0
    for i in range(0, len(features), INSERT_CHUNK):
        objs = []
        for f in features[i:i + INSERT_CHUNK]:
            try:
                if 'ring' in f:
                    geom = Polygon(f['ring'], srid=4326)
                elif len(f['lines']) == 1:
                    geom = LineString(f['lines'][0], srid=4326)
                else:
                    geom = MultiLineString([LineString(c) for c in f['lines']], srid=4326)
            except Exception:
                continue
            objs.append(WaterFeature(ref=f['ref'], kind=f['kind'], name=f['name'], geom=geom))
        if objs:
            added += len(WaterFeature.objects.bulk_create(objs, ignore_conflicts=True))
    return added


def _water_download_worker(token):
    """Download water for the whole instance. Exits when the job stops naming it."""
    from .models import WaterDownloadJob

    processed = 0
    added_total = 0
    failed = 0
    last_err = None

    def _beat(_n=None):
        WaterDownloadJob.objects.filter(pk=1, worker_token=token).update(
            updated_at=timezone.now())

    try:
        boxes, box_cells = _visited_boxes('water', beat=_beat)
        batches = [boxes[i:i + BOXES_PER_REQUEST]
                   for i in range(0, len(boxes), BOXES_PER_REQUEST)]
        cell_batches = [box_cells[i:i + BOXES_PER_REQUEST]
                        for i in range(0, len(box_cells), BOXES_PER_REQUEST)]

        try:
            job = WaterDownloadJob.objects.get(pk=1)
        except WaterDownloadJob.DoesNotExist:
            return
        if job.worker_token != token:
            return
        job.total = len(batches)
        job.save(update_fields=['total', 'updated_at'])
        logger.info('Water download: %d new areas in %d batches', len(boxes), len(batches))

        consecutive_unreachable = 0
        for batch, cell_batch in zip(batches, cell_batches):
            try:
                job.refresh_from_db()
                if job.status != 'running' or job.worker_token != token:
                    return
            except WaterDownloadJob.DoesNotExist:
                return

            features, failed_boxes, unreachable, err = _download_boxes(batch, beat=_beat)
            if err is not None:
                last_err = err
            if features:
                added_total += _store(features)
            failed += failed_boxes
            processed += 1
            consecutive_unreachable = consecutive_unreachable + 1 if unreachable else 0
            if failed_boxes == 0:
                _mark_covered('water', [k for keys in cell_batch for k in keys])

            written = WaterDownloadJob.objects.filter(
                pk=1, worker_token=token, status='running'
            ).update(processed=processed, features=added_total, failed=failed,
                     updated_at=timezone.now(), **overpass.error_fields(last_err))
            if not written:
                return

            if consecutive_unreachable >= CONNECTIVITY_FAIL_LIMIT:
                remaining = len(batches) - processed
                if remaining:
                    failed += remaining
                    processed = len(batches)
                    WaterDownloadJob.objects.filter(
                        pk=1, worker_token=token, status='running'
                    ).update(processed=processed, failed=failed, updated_at=timezone.now(),
                             **overpass.error_fields(last_err))
                logger.warning(
                    'Water download: Overpass unreachable for %d consecutive batches, '
                    'giving up early (%d of %d batches skipped)',
                    CONNECTIVITY_FAIL_LIMIT, remaining, len(batches))
                return

            time.sleep(REQUEST_SLEEP_S)
    except Exception:
        logger.exception('Water download crashed')
    finally:
        try:
            WaterDownloadJob.objects.filter(
                pk=1, worker_token=token, status='running'
            ).update(processed=processed, features=added_total, failed=failed,
                     status='completed', updated_at=timezone.now(),
                     **overpass.error_fields(last_err))
        except Exception:
            pass
        try:
            from django.core.cache import cache
            cache.delete(WATER_AVAILABLE_CACHE_KEY)
        except Exception:
            pass
        global _running_thread
        _running_thread = None
        close_old_connections()
        logger.info('Water download done: %s batches, %s features, %s areas failed',
                    processed, added_total, failed)


def _is_thread_alive():
    return _running_thread is not None and _running_thread.is_alive()


def _start_thread(token):
    global _running_thread
    t = db_thread(_water_download_worker, args=(token,))
    _running_thread = t
    t.start()


def _claim():
    from .models import WaterDownloadJob
    token = secrets.token_hex(8)
    WaterDownloadJob.objects.filter(pk=1).update(worker_token=token, updated_at=timezone.now())
    return token


def start_water_download():
    from .models import WaterDownloadJob

    job, created = WaterDownloadJob.objects.get_or_create(
        pk=1, defaults={'status': 'running', 'total': 0},
    )
    if not created:
        if job.status == 'running' and _is_thread_alive():
            return job
        job.status = 'running'
        job.total = 0
        job.processed = 0
        job.features = 0
        job.failed = 0
        job.last_error = ''
        job.last_error_kind = ''
        job.last_error_endpoint = ''
        job.save(update_fields=['status', 'total', 'processed', 'features', 'failed',
                                'last_error', 'last_error_kind', 'last_error_endpoint',
                                'updated_at'])
    _start_thread(_claim())
    return job


def stop_water_download():
    from .models import WaterDownloadJob
    stopped = WaterDownloadJob.objects.filter(
        pk=1, status='running'
    ).update(status='stopped', worker_token='', updated_at=timezone.now())
    return bool(stopped)


def get_water_download_status():
    from .models import DownloadedRegion, WaterDownloadJob, WaterFeature

    total_features = WaterFeature.objects.count()
    covered = DownloadedRegion.objects.filter(kind='water').count()
    try:
        job = WaterDownloadJob.objects.get(pk=1)
    except WaterDownloadJob.DoesNotExist:
        return {'status': 'idle', 'phase': '', 'processed': 0, 'total': 0,
                'features': 0, 'failed': 0, 'total_features': total_features,
                'covered': covered,
                'last_error': '', 'last_error_kind': '', 'last_error_endpoint': ''}

    if job.status == 'running' and not _is_thread_alive():
        if (timezone.now() - job.updated_at).total_seconds() > STALE_AFTER_S:
            _start_thread(_claim())

    return {
        'status': job.status,
        'phase': 'scanning' if (job.status == 'running' and not job.total) else 'downloading',
        'processed': job.processed or 0,
        'total': job.total or 0,
        'features': job.features or 0,
        'failed': job.failed or 0,
        'total_features': total_features,
        'covered': covered,
        'last_error': job.last_error or '',
        'last_error_kind': job.last_error_kind or '',
        'last_error_endpoint': job.last_error_endpoint or '',
    }
