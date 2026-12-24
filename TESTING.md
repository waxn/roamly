# Testing Roamly

Two suites:

- **`tracker/tests/`** — the Django suite (pytest-django), run against a real
  PostgreSQL + PostGIS and Redis.
- **`mobile/app/src/test/`** — the Android app's JVM unit tests (no device or
  emulator needed).

## What is covered

The Django suite, by area (one file each, `tracker/tests/test_<name>.py`):

| Area | Files |
|---|---|
| Battery logging | `battery_analysis`, `battery_api`, `battery_versions`, `battery_apps` |
| Android updates | `mobile_apk`, `mobile_test_builds` (test builds only reach phones that ask) |
| Install and runtime | `install` (the image entrypoint, the SQLite guard in settings, `docker/gunicorn.conf.py`, `docker-compose.yml.example`, `.env.example` and the install docs), `healthz`, `scheduler_startup`, `net_utils` |
| Public site and legal | `site_pages`, `legal` |
| Location data and the map | `push_api`, `map_transport_filter`, `trip_lines`, `road_match`, `road_providers`, `gapfill`, `transport_incremental`, `water`, `style_layer`, `editor_places`, `place_detail_cache` |
| Flights | `flight_evidence`, `flight_points` |
| Stats, visits, achievements | `stats_time_spent`, `achievements`, `achievement_map`, `achievement_stats`, `wrapped`, `year_ago`, `duration_fmt` |
| Activities and health | `activity_chart`, `activity_edits`, `health_burn`, `health_calc`, `health_workouts` |
| Journals, notes, Ask | `journal_assist`, `journal_recap`, `journal_title_tasks`, `quick_notes`, `ask_chat`, `ask_edits`, `ask_web`, `ask_plan`, `recap_email_log` |
| Adventures and trip blog | `adventures_list`, `trip_blog` |
| Layouts | `layout_calendar`, `layout_home`, `layout_timeline` |
| Backups and accounts | `backup_restore`, `backup_safety`, `media_cleanup` |

`ls tracker/tests/` is the authoritative list.

The Android JVM tests (`mobile/app/src/test/java/com/roamly/`):
`data/api/PointRejectionTest`, `data/cache/JournalDraftsTest`,
`data/prefs/MapLayersTest`, `data/repository/QueueOwnerTest`, `data/repository/VersionCompareTest`,
`di/ServerUrlTest`, `flights/BcbpTest`, `notes/QuickNoteReminderTest`,
`tracking/BatchGuardTest`, `tracking/CounterTallyTest`, `tracking/PendingWorkTest`, `tracking/StreamRulesTest`
(stream, batch and backup alarm timing), `ui/journals/JournalEditorStateTest`,
`ui/notes/QuickNotesUiStateTest`.

---

## Running the Django suite

`requirements-dev.txt` (pytest, pytest-django, factory-boy, ruff) is not in the
runtime image. `pyproject.toml` points pytest at `roamly.settings` and
`tracker/tests`, with `--reuse-db`; pass `--create-db` after pulling new
migrations. Pages render through the manifest static storage, so run
`collectstatic` once first or every page test fails with a 500.
`HAS_POSTGIS` is a runtime check, so a test that asserts on spatial behaviour
must skip when it is false rather than fail.

### Without Docker

Needs Python 3.13, the GeoDjango libraries (GDAL, GEOS, PROJ), and a
PostgreSQL server with PostGIS that your user may create databases on (the
test database is `test_<name>` next to the one in `DATABASE_URL`).

```bash
python -m venv .venv && . .venv/bin/activate
pip install -c constraints.txt -r requirements.txt -r requirements-dev.txt
export DATABASE_URL=postgis://roamly:roamly@localhost:5432/roamly
export SECRET_KEY=test-only DEBUG=False
python manage.py collectstatic --noinput -v 0
pytest --create-db
```

If GDAL or GEOS are installed somewhere Django does not look, point
`GDAL_LIBRARY_PATH` / `GEOS_LIBRARY_PATH` at them from a small settings module
that does `from roamly.settings import *` and pass it with
`DJANGO_SETTINGS_MODULE`. Without `REDIS_URL` the cache is per-process
memory, which the suite is fine with.

### In Docker

On a staging copy, never the live server: the run creates and drops a test
database on the same PostgreSQL server. With the stack already up (`--no-deps`
does not start `db`):

```bash
docker compose run --rm --no-deps web sh -c \
  "pip install -q -c constraints.txt -r requirements-dev.txt && python manage.py collectstatic --noinput -v 0 && pytest --create-db"
```

The image's entrypoint only migrates before gunicorn, so `sh -c ...` runs as
given.

### Lint

CI runs only the rules that mean "this cannot work":

```bash
ruff check tracker roamly --select E9,F63,F7,F82
```

`pyproject.toml`'s wider rule set still has existing findings.

### Running the Android tests

```bash
cd mobile && ./gradlew testDebugUnitTest
```

---

## CI

- **`.github/workflows/tests.yml`** runs on pull requests, by hand, and as a
  reusable workflow. It runs in the Dockerfile's own base image
  (`python:3.13-slim`) with `postgis/postgis:16-3.5` and `redis:8.10-alpine`
  services, installs the GeoDjango libraries and both requirements files under
  `constraints.txt`, runs the ruff check above, `collectstatic`, then
  `pytest --create-db`, and re-emits failures as workflow annotations.
- **`docker-publish.yml`** calls `tests.yml` first and pushes no image unless
  it passes.
- **`mobile-check.yml`** compiles the app and runs `testDebugUnitTest`.

---

## What to widen next

The rest of this document is the plan for widening the suite. It is ordered by
value rather than by coverage: the point is to protect the things whose
failure is *silent*, not to reach a percentage.

## Why this matters here specifically

Roamly's worst failure mode is not a crash. It is **losing or corrupting a
location history quietly** — a restore that reports success with fewer points, an
aggregate that drifts, an endpoint that returns another user's track. None of
those raise an exception, so none of them show up in the error log; they are only
visible if something asserts on the result.

Two real examples from this codebase:

* `trip_add_member` inserted a membership from a bare username with no consent
  step, and the adventure payload then returned that member's own GPS track — a
  complete cross-tenant disclosure that no test would have let through.
* `trip_visits_api` held a copy of `_compute_visits_from_qs` that had drifted:
  its `states` entries silently lacked the `time_spent` key the identical field
  on the Visits page had.

---

## Suite 1 — Permissions matrix (build this first)

**Highest value by a wide margin.** It is one test, it is driven off the URLconf
so new endpoints are covered without anyone remembering to add them, and it
catches the entire class of bug that has actually occurred here.

```python
# tracker/tests/test_permissions.py
import pytest
from django.urls import get_resolver

# Endpoints that are public BY DESIGN. Anything not listed must reject an
# anonymous caller. Keep this list short and justify each entry — it is the
# allow-list a reviewer reads to check nothing leaked into it.
PUBLIC = {
    'landing', 'login', 'signup', 'docs', 'privacy', 'terms',
    'robots_txt', 'healthz', 'offline', 'service_worker',
    'adventure_public', 'trip_public_detail', 'trip_verify_pin',
    'contact_api', 'email_unsubscribe', 'mobile_version_check',
    'mobile_download_apk', 'password_reset_request', 'password_reset_confirm',
    'verify', 'verify_resend', 'totp_verify', 'trip_join',
}

def test_every_endpoint_rejects_anonymous(client):
    """Anonymous callers get 302/403/404 from everything not explicitly public."""
    ...

def test_every_endpoint_rejects_another_user(client, user_a, user_b, fixtures_of_a):
    """user_b must not read or mutate anything belonging to user_a."""
    ...
```

The second test is the one that matters. Build a fixture account with a device,
locations, an adventure, a journal entry, a place and an activity; then sign in as
a *different* user and walk every id-taking URL, asserting 403 or 404. Assert on
the **response body** too, not just the status: the adventure disclosure returned
200 with the victim's coordinates in it.

---

## Suite 2 — Backup round-trip

`test_backup_restore.py` already covers restoring row by row and that what was
exported comes back. The full round-trip below is still worth having. One test
that guards several invariants at once:

```python
def test_backup_round_trip(user_with_everything, fresh_db):
    """Export -> restore into a clean database -> assert equality."""
```

Build an account with devices, locations, adventures carrying **body blocks with
`[^pin:ID]` refs**, journals with photos, health samples, workouts and activities.
Export via `_write_backup_json`, restore via `restore_backup`, and compare.

This single test covers:

* the `meta.version` contract (a bump that forgets `restore_backup` fails here);
* `_remap_story_body_ids` — restoring into a fresh database gives every blurb a
  new id, so a `body` copied verbatim would orphan every pin footnote;
* the `counts` integrity check added alongside version 14;
* the consent rule that a restore may only carry `accepted_at`/`share_track` for
  the restoring user's own membership.

Add a second, cheaper test that restores a **v9 backup fixture** to prove old
files still load — `restore_backup` claims to accept every version, and nothing
checks it.

---

## Suite 3 — Auth flows

* login by username and by email, including the single-active-match rule;
* the ordering: TOTP is checked before the unverified-email branch, which is
  before the new-device branch;
* rate limits return 429, and — importantly — that a rotated `X-Forwarded-For`
  does **not** reset the counter (this was a real bypass);
* `_safe_next` rejects an off-site redirect;
* the destructive-delete gate: wrong password, wrong phrase and missing TOTP each
  refuse, and the data survives.

---

## Suite 4 — Pure helpers

Fast, no database, and they encode rules that are easy to break unknowingly:

| Function | What to pin down |
|---|---|
| `_gated_distance_segments` | the `initial_state='MOVING'` escape hatch; that a suspect point earns no credit |
| `_detect_dwells` | a stay produces one dwell; the radius is the 90th percentile, not the max |
| `dwell_utils.bridges_gap` | the `min_gap_s` floor — without it a slow walk chains into one long false "stay" |
| `_visits_dwell_gap` | the 1h cross-label cap, and that a bridged gap lifts it |
| `tz_utils.aware_local` | **the DST cases.** Santiago, Havana, Beirut, Gaza and Hebron all shift at 00:00, so a day boundary can be imaginary or ambiguous. Fold semantics are opposite in the two cases — this is the subtlest code in the app |
| `_is_spike` / `_is_jitter` | a motorway drive is not a spike; a stationary phone reporting 40mph Doppler is jitter |
| `niceAxis` | 21,000 gives a tick *step* of 5,000, not a ceiling of 25,000 quartered |

---

## Mobile

Beyond the nine JVM test files above, the seams worth covering first, in order:

* **`LocationFilter`** — `accept()` is a pure check and `commit()` advances the
  state. Conflating them once made capture go completely silent whenever accuracy
  degraded, which is the worst possible bug in a tracker.
* **`DriftAnchor`** — each release threshold is load-bearing and tuned against
  real-world values (walking pace vs `MOVE_SPEED_MPS`, the corroborated hard
  break). Table-driven tests over synthetic fix sequences.
* **`UpdateRepository`**'s semver comparison — pure, trivial to test, and it
  decides whether an update is offered at all.

None of these need Android instrumentation; they are plain JVM unit tests.
