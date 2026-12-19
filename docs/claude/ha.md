# Active-passive HA (backup server)

_Read when: the backup server, `tracker/ha/`, `HANodeConfig`, `HAReadOnlyMiddleware`, `ROAMLY_HA_ROLE` / `ROAMLY_SCHEDULERS`, `docker-compose.standby.yml`, failover or failback._

**What it is.** A second Roamly node (e.g. a 512 MB VPS on Tailscale) keeps a row-for-row copy of the primary and takes over the public hostname when the primary is unreachable. While it is live it takes **point uploads only**. Phones already keep points until they get a 2xx (`UploadWorker.kt` → `Result.retry()`), so the outage loses nothing either way. What HA adds is that uploads keep landing and the map stays viewable. The user-facing setup guide lives in **Admin panel → Backup server** (`tab-ha` in `admin_panel.html`).

**Role and secrets come from the environment** (`tracker/ha/config.py`), never from the shared database:
- `ROAMLY_HA_ROLE=primary|standby` (unset = off)
- `HA_SYNC_SECRET`
- `CLOUDFLARE_API_TOKEN` (Zone → DNS → Edit on the one zone; tokens can't be scoped to a record)
- `CLOUDFLARE_ZONE_ID`, `CLOUDFLARE_RECORD_ID`

Both compose files pass them through, and `.env.example` documents them. **Both** nodes need the Cloudflare token: the standby flips the record, and the primary reads it every 30 s and flips it back on failback. Node-local settings (peer URL, the standby's second health-check URL, both tunnel targets, auto-failover/failback, failover check count) and live state are in the `HANodeConfig` singleton (migration `0125`). That model is never replicated or backed up.

**Scheduler switch.** `apps.ready()` starts the HA loop first, then returns early when `schedulers_enabled()` is false, which is either `ROAMLY_SCHEDULERS=off` or a standby. The reason: every other scheduler's advisory lock lives on its own node's database, so it can't stop a second node from repeating the nightly jobs and emails. A standby therefore never runs them, not even while active.

**Sync** (`tracker/ha/sync.py`) is pulled by the standby over signed `/api/ha/` endpoints. HMAC-SHA256 over `ts \n METHOD \n full path \n sha256(body)` with ±300 s skew (`auth.py`). A signature is accepted **once**: `verify` records it with `cache.add('ha_sig_seen:<sig>')` for the window and refuses a repeat, so a captured `control` drain/resume can't be resent. `peer_request` adds a random `ha_n` query parameter to every path (it is signed with the path; old peers verify it unchanged and ignore it), so two genuine identical requests in one second, such as the admin page and the tick both pinging, don't collide. A cache that raises is logged and skips only the replay check. With LocMemCache the record is per worker, so the check is complete only with Redis; views in `ha/views.py`. Every load uses PostgreSQL `COPY` with explicit column lists from the models. Loads run with `SET LOCAL session_replication_role = replica`, which skips FK checks and user triggers (including the map-dirty trigger) and needs the compose file's superuser `roamly`. **Primary keys are preserved.** The per-user backup restore reassigns ids, so it is not used here. The manifest carries the latest applied migration per app, and a mismatch stops the sync ("run the same Roamly version on both").
- **Tables.** Every model in `auth`, `contenttypes` and `tracker` except `EXCLUDED_MODELS`: Location (its own channel), node-local config, logs, job progress, and instance reference data (POI, roads, rail, water, boundaries, downloaded regions). Every 15 minutes the standby compares a per-table hash `md5(string_agg(md5(t::text) ORDER BY pk))` with the hashes recorded at the last sync, downloads the changed tables, and replaces them all in one transaction (delete, COPY, `setval`). That carries edits and deletes with no `updated_at` or tombstones. Derived tables (Visit, StatsSnapshot, HeatmapCell, TrackChunk, MapPrecomputeState) are included, because the standby runs no nightly jobs to rebuild them.
- **Location, every minute.** Rows `id > last_location_id − 5000` up to the primary's commit-safe cutoff (`map_precompute._cutoff_id`), in batches of 50k. The overlap re-reads a slow commit that landed below the last id. Rows are replaced by id and by natural key through a temp table, then the sequence is reset.
- **Location buckets, every 6 hours.** Per-50k-id bucket hashes are compared with the primary's, and differing buckets are cleared and re-copied. This catches edits and deletes of older points.
- **Bootstrap** (admin button) empties Location, force-replaces every table, then pulls all of Location. Until a standby's first bootstrap it is an ordinary writable instance, so its first admin can sign up. The bootstrap then replaces its accounts with the primary's.
- **Media is not replicated.** The guide offers an `rsync` cron line over Tailscale.

**Failover and fencing** (`tracker/ha/health.py`, loop in `tracker/ha/scheduler.py`). The loop is a daemon thread in every worker, single-flighted per 30 s tick by a pg advisory lock (`'RAML'`, `0x4841`), with all timing kept on `HANodeConfig` rather than in the process.
- **The standby** checks the primary every minute over two paths: `peer_url` (private) and `primary_check_url` (the primary's own tunnel hostname). It never checks the public name, which points at the standby after a failover. After `failover_checks` consecutive failures on **both** paths it re-checks once, PATCHes the CNAME to `standby_tunnel_target`, and reads it back. Only then does it set state `active`.
- **The primary** reads the record every 30 s. The record is the single source of truth: if it points elsewhere, the primary goes `fenced` (read-only). Two nodes that can't reach each other therefore can't both take writes. There is no epoch counter, because it could not cross a partition anyway. If Cloudflare can't be reached the primary keeps its state, since the tunnel can't deliver traffic either.

**Failback** (the primary drives it: automatic when fenced with `auto_failback` and the standby reachable, or the "Take the site back now" button):
1. `POST /api/ha/control/ {drain}`. The standby goes `draining` (read-only) and returns the last replicated id. Wait 10 s for in-flight uploads.
2. `GET /api/ha/outage/?after=<id>`: the points the standby took, with username, device_id string and device name.
3. `import_outage` maps them by natural key (username → user, `(user, device_id)` → Device, created if new) and `bulk_create(ignore_conflicts=True)`, so it is idempotent. It then busts caches and kicks geocoding.
4. PATCH the record home and read it back.
5. Set the primary `normal`.
6. `control {resume}`: the standby deletes its outage rows (`id > last_location_id`) and goes back to `normal`. The primary's copies of those points arrive back through ordinary sync.

If anything fails before step 4, `control {undrain}` puts the standby back to `active` and the primary stays fenced. A standby left `draining` follows the record: back to `normal` if it points at the primary, back to `active` after 10 minutes otherwise. If the record is pointed back by hand while the standby is still `active`, the primary sees the standby's state in its ping and runs failback anyway, so outage points are never stranded.

**Read-only middleware** (`HAReadOnlyMiddleware`, right after `ApiKeyAuthMiddleware`). For any non-safe method, and for **every** method on `/api/push/*` (OwnTracks GET pushes write too), it consults `read_only_reason()`, which caches `(state, bootstrapped)` for 5 s:
- standby (bootstrapped, not active) → read-only;
- active standby → `/api/push/*` only;
- fenced primary → read-only.

`/api/ha/`, `/api/site/ha/`, `/login/`, `/logout/` and the TOTP pages always pass. A refused request gets a 503 with `Retry-After: 120` (JSON under `/api/`). `HA_BANNER` (context processor) puts a banner on `base.html`. **Sessions are local** (DB sessions, not replicated), so a switch signs everyone out; phones are unaffected (API keys are plain rows and are replicated).

**Admin API.** `GET`/`POST /api/site/ha/` returns status or saves settings. `POST /api/site/ha/action/` takes `test | bootstrap | sync | promote` (standby) or `check_dns | failback` (primary). Long actions run in a `db_thread` and log to `HANodeConfig.events`.

**Standby sizing.** `docker-compose.standby.yml` is force-added past the `docker-compose.*.yml` ignore rule so a fresh clone has it. It sets gunicorn to 1×4 (`WEB_WORKERS=1`, `WEB_THREADS=4`, plus a `command:` that is the image's own gunicorn CMD, so it also replaces the `command:` of a base compose file that still has one), Postgres `shared_buffers=96MB` (plus small work_mem and connection limits), Redis `--maxmemory 32mb`, and `ROAMLY_HA_ROLE=standby`, and its header comment explains adding 2 GB of swap.

**The standby's tunnel must route the public name.** After the CNAME flip, requests reach the standby's tunnel with `Host: example.com`, and cloudflared only serves the hostnames in its ingress. The dashboard won't add a hostname whose DNS record exists, so the guide uses a locally managed tunnel (`config.yml` ingress for both `example.com` and `backup.example.com`, with `route dns` only for the backup name).

**Not replicated:** `CellSample`, `HealthSample` and `BatterySample`. All are appended on every phone sync, so a whole-table copy every cycle would swamp a small VPS, and the standby's cell-signal, health and Diagnostics → Battery pages are empty. On failback only Location and Device come back (the only rows `/api/push/*` writes). Labels, flags, transport mode, POI and the visit flag are left for the primary to redo, then geocoding and visit detection are kicked.

**Hosts.** Each node must list the addresses it is reached by in `ALLOWED_HOSTS`: its Tailscale IP, its own tunnel hostname, and on the standby the public name too (plus `CSRF_TRUSTED_ORIGINS`). The guide says so. Peer URLs are admin-set and deliberately bypass `validate_outbound_url`, which would refuse Tailscale's `100.64.0.0/10`. No redirects are followed.

**Legal.** Both privacy pages list the operator's backup server and the Cloudflare DNS API as recipients (`LEGAL_VERSION` 2026-12-04).
