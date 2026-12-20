"""Primary → standby replication for active-passive HA.

Application-level, over the private network, pulled by the standby. Primary
keys are preserved, so the standby is a row-for-row copy (the per-user backup
restore reassigns ids and so can't be used for this).

* **Tables** (everything except Location and the node-local / log / job /
  instance-reference tables): a content hash per table every 15 minutes;
  changed tables are replaced whole in one transaction. That carries edits and
  deletes without ``updated_at`` columns or tombstones.
* **Location** (the bulk of the data): every minute, rows after the last
  replicated id, re-reading an overlap below it so a slow commit that landed
  late isn't skipped; rows are replaced by id. Every six hours, per-bucket
  hashes over ids catch edits and deletes of older points.

Both use PostgreSQL ``COPY`` with explicit column lists from the models, so the
two nodes only need the same Roamly version (checked: the manifest carries the
latest applied migration). The standby loads with
``session_replication_role = replica``, which skips foreign-key checks and
user triggers (the map precompute's dirty trigger) during the load; the
``roamly`` database user the compose file creates is a superuser, which that
setting needs.

Point uploads the standby accepts while it is the active node are pulled back by
the primary on failback (``export_outage`` / ``import_outage``), matched by
natural key — username, device_id, latitude, longitude, timestamp — since ids
on the two databases diverged during the outage.
"""

import gzip
import io
import json
import logging
import shutil
import tempfile
import time
from datetime import datetime

import requests
from django.apps import apps
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from .auth import request_context, response_context, sign_headers, with_nonce
from .crypto import DecryptError, DecryptingReader, encrypt_bytes

logger = logging.getLogger(__name__)

REPLICATED_APPS = ('auth', 'contenttypes', 'tracker')

# Never replicated: node-local state, logs and job progress (each node has its
# own), and instance-wide reference data each node downloads for itself (large,
# and only needed by the primary's background work).
EXCLUDED_MODELS = {
    'tracker.location',             # its own channel below
    'tracker.hanodeconfig', 'tracker.mapdirtypoint', 'tracker.backupconfig',
    'tracker.accesslog', 'tracker.actionlog', 'tracker.dailylogrollup', 'tracker.sitestat',
    'tracker.uploadbatch',
    'tracker.summaryemaillog',
    'tracker.visitjob', 'tracker.geocodingjob', 'tracker.poidownloadjob', 'tracker.poimatchjob',
    'tracker.transportjob', 'tracker.roaddownloadjob', 'tracker.raildownloadjob',
    'tracker.waterdownloadjob',
    'tracker.poi', 'tracker.downloadedregion', 'tracker.boundary', 'tracker.roadsegment',
    'tracker.railsegment', 'tracker.railstation', 'tracker.waterfeature',
    # Large and appended to by every phone sync, so their hash changes every
    # cycle and a whole-table re-copy each 15 minutes would swamp a small VPS.
    # The backup server is for the map and stats; cell-signal and health pages
    # are empty there (docs/claude/ha.md).
    'tracker.cellsample', 'tracker.healthsample',
    # Battery logging snapshots: appended by every upload run, same reasoning;
    # the standby's Diagnostics → Battery tab is empty.
    'tracker.batterysample',
}

LOCATION_BATCH = 50000
LOCATION_OVERLAP_IDS = 5000
BUCKET_IDS = 50000
HTTP_TIMEOUT = 120


class SyncError(Exception):
    pass


class PeerIncompatible(SyncError):
    """The other node answered, so it is up, but the answer can't be used: an
    older Roamly (unencrypted answer), a different HA_SYNC_SECRET, clocks too
    far apart, HA off there. Health checks must not count this as down: a
    takeover would only take a working site away from a working server."""


# ── table catalogue ───────────────────────────────────────────────────────────

def _model_columns(model):
    return [f.column for f in model._meta.local_concrete_fields]


def replicated_models():
    out = []
    for model in apps.get_models(include_auto_created=True):
        meta = model._meta
        if meta.app_label not in REPLICATED_APPS or meta.proxy or not meta.managed:
            continue
        if meta.label_lower in EXCLUDED_MODELS:
            continue
        out.append(model)
    return sorted(out, key=lambda m: m._meta.db_table)


def _table_map():
    return {m._meta.db_table: m for m in replicated_models()}


def _location_model():
    from ..models import Location
    return Location


def schema_version():
    """Latest applied migration per replicated app: both nodes must match."""
    rec = MigrationRecorder.Migration.objects.filter(app__in=REPLICATED_APPS)
    latest = {}
    for app, name in rec.values_list('app', 'name'):
        if name > latest.get(app, ''):
            latest[app] = name
    return latest


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _cols_sql(model):
    return ', '.join(_q(c) for c in _model_columns(model))


# ── primary side: produce ─────────────────────────────────────────────────────

def table_hash(model):
    table, pk = model._meta.db_table, model._meta.pk.column
    with connection.cursor() as cur:
        cur.execute(f"SELECT md5(coalesce(string_agg(md5(t::text), '' ORDER BY t.{_q(pk)}), '')), count(*) "
                    f"FROM {_q(table)} t")
        h, n = cur.fetchone()
    return f"{h}:{n}"


def manifest():
    from ..map_precompute import _cutoff_id
    return {
        'schema': schema_version(),
        'tables': {t: table_hash(m) for t, m in _table_map().items()},
        'location_cutoff': _cutoff_id(),
    }


def _copy_out(sql, params=None):
    """Run ``COPY (sql) TO STDOUT`` into a gzipped temp file and return it, rewound."""
    raw = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
    with connection.cursor() as cur:
        if params:
            sql = cur.mogrify(sql, params).decode()
        cur.copy_expert(f"COPY ({sql}) TO STDOUT", raw)
    raw.seek(0)
    out = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
    with gzip.GzipFile(fileobj=out, mode='wb', compresslevel=5) as gz:
        shutil.copyfileobj(raw, gz)
    raw.close()
    out.seek(0)
    return out


def dump_table(table):
    model = _table_map().get(table)
    if model is None:
        raise SyncError(f'not a replicated table: {table}')
    return _copy_out(f"SELECT {_cols_sql(model)} FROM {_q(table)} ORDER BY {_q(model._meta.pk.column)}")


def dump_locations(after, upto, limit=LOCATION_BATCH):
    loc = _location_model()
    return _copy_out(
        f"SELECT {_cols_sql(loc)} FROM tracker_location WHERE id > %s AND id <= %s ORDER BY id LIMIT %s",
        [int(after), int(upto), int(limit)])


def location_buckets(upto):
    with connection.cursor() as cur:
        cur.execute(
            "SELECT id / %s AS b, md5(string_agg(md5(t::text), '' ORDER BY id)) "
            "FROM tracker_location t WHERE id <= %s GROUP BY b ORDER BY b",
            [BUCKET_IDS, int(upto)])
        return {str(b): h for b, h in cur.fetchall()}


# ── standby side: fetch and apply ─────────────────────────────────────────────

def _peer():
    from ..models import HANodeConfig
    url = (HANodeConfig.load().peer_url or '').rstrip('/')
    if not url:
        raise SyncError('No peer URL configured')
    return url


class PeerResponse:
    """A peer's answer, decrypted on the way in (crypto.py). ``.json()`` for
    small answers, ``.raw`` for a stream (read it once)."""

    def __init__(self, resp, context):
        from .config import sync_secret
        self._resp = resp
        self._secret = sync_secret()
        self._context = context
        self.gzipped = resp.headers.get('X-Roamly-HA-Gzip') == '1'
        self.headers = resp.headers

    @property
    def raw(self):
        try:
            return DecryptingReader(self._secret, self._context, self._resp.raw)
        except DecryptError as e:
            raise SyncError(f'peer answer rejected: {e}') from e

    def content(self):
        try:
            data = self.raw.read_all()
        except DecryptError as e:
            raise SyncError(f'peer answer rejected: {e}') from e
        finally:
            self.close()
        return gzip.decompress(data) if self.gzipped else data

    def json(self):
        try:
            return json.loads(self.content())
        except ValueError as e:
            raise SyncError('peer answer is not valid JSON') from e

    def close(self):
        self._resp.close()


def peer_request(method, path, base=None, json_body=None, stream=False, timeout=HTTP_TIMEOUT):
    """A signed, end-to-end encrypted request to the other node. The body (if
    any) is encrypted before it is signed; the answer must come back encrypted
    under a key bound to this request's signature, or it is refused."""
    from .config import sync_secret
    base = (base or _peer()).rstrip('/')
    path = with_nonce(path)
    ts = str(int(time.time()))
    body = b''
    if json_body is not None:
        body = encrypt_bytes(sync_secret(), request_context(ts, method, path), json.dumps(json_body).encode())
    headers = sign_headers(method, path, body, ts=ts)
    # Every answer is ciphertext; keep the GZip middleware out of it.
    headers['Accept-Encoding'] = 'identity'
    if body:
        headers['Content-Type'] = 'application/octet-stream'
    try:
        resp = requests.request(method, base + path, data=body or None, headers=headers,
                                timeout=timeout, stream=True, allow_redirects=False)
    except requests.RequestException as e:
        raise SyncError(f'{base}: {e.__class__.__name__}') from e
    if resp.status_code != 200:
        detail = None
        if 400 <= resp.status_code < 500 and 'json' in (resp.headers.get('Content-Type') or ''):
            try:
                detail = resp.json().get('error')
            except (ValueError, AttributeError):
                detail = None
        resp.close()
        msg = f'{base}{path.split("?")[0]}: HTTP {resp.status_code}' + (f' ({str(detail)[:200]})' if detail else '')
        # A 4xx with Roamly's own {"error": ...} body comes from a running
        # Roamly (bad signature, clock skew, HA off). Anything else (timeouts,
        # Cloudflare's 5xx/530 pages, HTML) says nothing about it being up.
        raise (PeerIncompatible if detail else SyncError)(msg)
    if resp.headers.get('X-Roamly-HA-Enc') != '1':
        resp.close()
        raise PeerIncompatible(f'{base}: the other node sent an unencrypted answer. It runs an older Roamly; '
                               'update both nodes to the same version (the main server first).')
    return PeerResponse(resp, response_context(headers['X-Roamly-HA-Sig']))


def _fetch_copy(path):
    """Download a gzipped COPY stream from the peer into a plain temp file."""
    resp = peer_request('GET', path, stream=True)
    out = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
    try:
        with gzip.GzipFile(fileobj=resp.raw, mode='rb') as gz:
            shutil.copyfileobj(gz, out)
    except DecryptError as e:
        out.close()
        raise SyncError(f'peer answer rejected: {e}') from e
    finally:
        resp.close()
    out.seek(0)
    return out


def _replica_mode(cur):
    # Skip FK checks and user triggers while loading a copy; transaction-scoped.
    cur.execute("SET LOCAL session_replication_role = replica")


def _reset_sequence(cur, model):
    table, pk = model._meta.db_table, model._meta.pk.column
    cur.execute("SELECT pg_get_serial_sequence(%s, %s)", [table, pk])
    seq = cur.fetchone()[0]
    if seq:
        cur.execute(f"SELECT setval(%s, GREATEST((SELECT coalesce(max({_q(pk)}), 0) FROM {_q(table)}), 1))",
                    [seq])


def _check_schema(remote):
    local = schema_version()
    if remote != local:
        raise SyncError('The two nodes run different Roamly versions (migrations differ); '
                        'update both to the same version.')


def sync_tables(force=False):
    """Replace every replicated table whose hash differs from the primary's.
    Returns the number of tables replaced."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    man = peer_request('GET', '/api/ha/manifest/').json()
    _check_schema(man['schema'])
    tables = _table_map()
    known = cfg.table_hashes or {}
    # Compared with the hashes recorded at the last sync, not recomputed
    # locally: a login on the standby touches auth_user.last_login, which is
    # no reason to re-copy the table (the next real change replaces it anyway).
    changed = [t for t, h in man['tables'].items()
               if t in tables and (force or known.get(t) != h)]
    files = {}
    try:
        for t in changed:
            files[t] = _fetch_copy(f'/api/ha/table/{t}/')
        with transaction.atomic(), connection.cursor() as cur:
            _replica_mode(cur)
            for t in changed:
                model = tables[t]
                cur.execute(f"DELETE FROM {_q(t)}")
                cur.copy_expert(f"COPY {_q(t)} ({_cols_sql(model)}) FROM STDIN", files[t])
                _reset_sequence(cur, model)
    finally:
        for f in files.values():
            f.close()
    HANodeConfig.objects.filter(pk=1).update(table_hashes=man['tables'], last_tables_sync_at=timezone.now())
    return len(changed)


def _apply_location_copy(fileobj, delete_range=None):
    """Load a Location COPY stream, replacing rows by id (and any row holding
    the same natural key under another id). ``delete_range`` (lo, hi) first
    clears that id range — for a bucket re-sync, which also drops deletes."""
    loc = _location_model()
    cols = _cols_sql(loc)
    with transaction.atomic(), connection.cursor() as cur:
        _replica_mode(cur)
        cur.execute("CREATE TEMP TABLE ha_loc (LIKE tracker_location INCLUDING DEFAULTS) ON COMMIT DROP")
        cur.copy_expert(f"COPY ha_loc ({cols}) FROM STDIN", fileobj)
        if delete_range:
            cur.execute("DELETE FROM tracker_location WHERE id BETWEEN %s AND %s", list(delete_range))
        cur.execute("DELETE FROM tracker_location l USING ha_loc h WHERE l.id = h.id")
        cur.execute(
            "DELETE FROM tracker_location l USING ha_loc h WHERE l.device_id = h.device_id "
            "AND l.latitude = h.latitude AND l.longitude = h.longitude AND l.timestamp = h.timestamp")
        cur.execute(f"INSERT INTO tracker_location ({cols}) SELECT {cols} FROM ha_loc")
        cur.execute("SELECT count(*), coalesce(max(id), 0) FROM ha_loc")
        n, top = cur.fetchone()
        _reset_sequence(cur, loc)
    return n, top


def sync_locations():
    """Pull Location rows after the last replicated id (with an overlap below
    it). Returns the number of rows loaded."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    man = peer_request('GET', '/api/ha/manifest/?tables=0').json()
    _check_schema(man['schema'])
    cutoff = int(man['location_cutoff'])
    last = cfg.last_location_id
    after = max(0, last - LOCATION_OVERLAP_IDS)
    total = 0
    while after < cutoff:
        f = _fetch_copy(f'/api/ha/locations/?after={after}&upto={cutoff}&limit={LOCATION_BATCH}')
        try:
            n, top = _apply_location_copy(f)
        finally:
            f.close()
        total += n
        if n == 0 or top <= after:
            break
        after = top
        last = max(last, top)
        HANodeConfig.objects.filter(pk=1).update(last_location_id=last)
    HANodeConfig.objects.filter(pk=1).update(last_location_id=max(last, cfg.last_location_id),
                                             last_sync_at=timezone.now())
    return total


def check_location_buckets():
    """Compare per-bucket hashes of Location with the primary's and re-copy the
    buckets that differ (edits and deletes of already-replicated points).
    Returns the number of buckets re-copied."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    upto = cfg.last_location_id
    if not upto:
        return 0
    remote = peer_request('GET', f'/api/ha/location-buckets/?upto={upto}', timeout=600).json()['buckets']
    local = location_buckets(upto)
    fixed = 0
    for b in sorted(set(remote) | set(local), key=int):
        if remote.get(b) == local.get(b):
            continue
        lo = int(b) * BUCKET_IDS
        hi = min(lo + BUCKET_IDS - 1, upto)
        f = _fetch_copy(f'/api/ha/locations/?after={lo - 1}&upto={hi}&limit={BUCKET_IDS}')
        try:
            _apply_location_copy(f, delete_range=(lo, hi))
        finally:
            f.close()
        fixed += 1
    HANodeConfig.objects.filter(pk=1).update(last_bucket_check_at=timezone.now())
    return fixed


def bootstrap():
    """Make this standby a full copy of the primary: every replicated table,
    then all of Location."""
    from ..models import HANodeConfig
    with transaction.atomic(), connection.cursor() as cur:
        _replica_mode(cur)
        cur.execute("DELETE FROM tracker_location")
    HANodeConfig.objects.filter(pk=1).update(last_location_id=0, table_hashes={})
    sync_tables(force=True)
    n = sync_locations()
    HANodeConfig.objects.filter(pk=1).update(last_bootstrap_at=timezone.now(),
                                             last_bucket_check_at=timezone.now())
    from django.core.cache import cache
    from .config import _STATE_CACHE_KEY
    cache.delete(_STATE_CACHE_KEY)   # now read-only: drop the cached "not bootstrapped"
    return n


# ── failback: the outage points ───────────────────────────────────────────────

# poi: a standby id (POIs aren't replicated). The labels and processing flags
# are left for the primary to redo: the standby has no boundary data to
# geocode with, and the primary must run its own visit detection and
# transport labelling over the pulled points.
_OUTAGE_SKIP = {'id', 'device', 'location', 'poi', 'processed_for_visits', 'city', 'state',
                'country', 'country_code', 'place_name', 'transport_mode', 'flag', 'flag_reason'}


def _outage_fields():
    loc = _location_model()
    return [f for f in loc._meta.local_concrete_fields if f.name not in _OUTAGE_SKIP]


def export_outage(after_id):
    """(Standby.) Points received while this node was active — every Location
    above the last id replicated from the primary — with the owner's username
    and the device's id string, which is what the primary matches on."""
    loc = _location_model()
    fields = _outage_fields()
    rows = []
    qs = (loc.objects.filter(id__gt=after_id).select_related('device__user').order_by('id'))
    for obj in qs.iterator(chunk_size=5000):
        row = {'username': obj.device.user.username, 'device_id': obj.device.device_id,
               'device_name': obj.device.name}
        for f in fields:
            v = getattr(obj, f.attname)
            row[f.attname] = v.isoformat() if isinstance(v, datetime) else v
        rows.append(row)
    return rows


def import_outage(rows):
    """(Primary.) Insert the standby's outage points, mapped onto this
    database's users and devices by natural key. Idempotent: the unique key
    (device, latitude, longitude, timestamp) drops anything already here.
    Returns (inserted, skipped_unknown_user)."""
    from django.contrib.auth.models import User
    from django.contrib.gis.geos import Point
    from ..models import Device
    loc = _location_model()
    fields = {f.attname: f for f in _outage_fields()}
    users = {}
    devices = {}
    batch = []
    skipped = 0
    touched_users = set()
    for r in rows:
        uname = r.get('username')
        if uname not in users:
            users[uname] = User.objects.filter(username=uname).first()
        user = users[uname]
        if user is None:
            skipped += 1
            continue
        key = (user.id, r.get('device_id'))
        if key not in devices:
            devices[key] = Device.objects.get_or_create(
                user=user, device_id=r['device_id'], defaults={'name': r.get('device_name') or ''})[0]
        kwargs = {}
        for name, f in fields.items():
            if name in r:
                kwargs[name] = f.to_python(r[name])
        obj = loc(device=devices[key], **kwargs)
        if obj.latitude is not None and obj.longitude is not None:
            obj.location = Point(obj.longitude, obj.latitude, srid=4326)
        batch.append(obj)
        touched_users.add(user.id)
        if len(batch) >= 2000:
            loc.objects.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        loc.objects.bulk_create(batch, ignore_conflicts=True)
    for uid in touched_users:
        try:
            from ..views import _bust_user_cache
            _bust_user_cache(uid)
        except Exception:
            pass
        try:
            from ..geocoding_tasks import ensure_auto_geocode
            ensure_auto_geocode(uid)   # labels them, then kicks visit detection
        except Exception:
            pass
        try:
            from ..visit_tasks import ensure_auto_visits
            ensure_auto_visits(uid)
        except Exception:
            pass
    return len(rows) - skipped, skipped


def discard_outage(after_id):
    """(Standby, after a completed failback.) Drop the points it took while
    active: the primary has them now, under its own ids, and they arrive back
    through ordinary replication."""
    with transaction.atomic(), connection.cursor() as cur:
        _replica_mode(cur)
        cur.execute("DELETE FROM tracker_location WHERE id > %s", [int(after_id)])


def gzip_bytes(obj):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode='wb') as gz:
        gz.write(json.dumps(obj, separators=(',', ':')).encode())
    return buf.getvalue()
