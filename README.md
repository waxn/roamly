# Roamly

Self-hosted location tracking you actually own. Push GPS from your phone, browse
your whole history on a MapLibre map, write up trips as illustrated journals,
see how long you've spent in every city, and keep every coordinate on hardware
you control.

[![Docker Hub](https://img.shields.io/docker/pulls/waxn/roamly)](https://hub.docker.com/r/waxn/roamly)

Roamly is a single Django app. The software has no SaaS backend and no
telemetry: whoever runs an instance holds its data, so run your own if you
don't want anyone else to.

Reverse geocoding — turning coordinates into city, state and country names — runs
**entirely offline** on your own server, from bundled US Census boundary data and
an offline place database. No coordinate is ever sent anywhere to be named, and
the web app loads no third-party JavaScript: the fonts and the map library are
served from your server, not a CDN.

Your browser does fetch map tiles from a tile provider, which is unavoidable for
a map. What else reaches the outside world is listed under
[Outbound connections](#outbound-connections); the full table is on the
instance's own `/privacy/` page.

---

## What it does

**Map.** A MapLibre GL map of everywhere you've been: a heatmap, speed-colored
GPS dots, optional connecting trail lines, time-range and per-device filters. On
PostGIS it serves Mapbox vector tiles (`ST_AsMVT`) so a million-point history
stays fast; on SQLite (local development only) it falls back to a classic
clustered GeoJSON renderer. Detail dots stream in progressively as you pan and zoom, so you're
never waiting on the whole dataset to load.

**Multiple devices.** Every phone, watch, or script gets its own API key and its
own color on the map. A device is created automatically the first time it pushes
a point, so there's nothing to set up in advance.

**Adventures.** Time-bounded journals for a single outing — a bike ride, a hike,
a road trip. Pick a device and a precise start/end, and Roamly pulls exactly the
points inside that window. Each adventure has a block-based editor (headings,
paragraphs, photo grids, callouts, embedded maps, location cards), named place
pins with radius-based dwell time, a timeline of photo posts, milestones with
emoji, and threaded comments. Publish one at a custom slug, optionally gated by a
short access pin.

**Health & activities.** A read-only bridge from Android's Health Connect —
steps, distance, calories and workouts — plus deliberately recorded rides, walks
and runs captured at high frequency, each with its own page, map and speed chart.
Health works on an account that never enabled GPS tracking at all.

**Visits & stats.** Roamly attributes the gaps between consecutive geocoded
points to the place you were sitting in, so you get real dwell time per
city / state / country — not just a point count. The stats page charts distance
over time and ranks your top places; a yearly overview compares the current
week / month / year against the last.

**Search.** Query your history by date, by town, or against a local cache of
OpenStreetMap points of interest. Every raw point is browsable and sortable in
the data table, and you can jump from any row straight to its spot on the map.

**Import & export.** Bring in CSV (with broad column aliasing for Garmin,
Strava, GPSLogger, and generic exports), GPX 1.0/1.1, Google Takeout Location
History JSON, or OwnTracks JSON. Export everything back out as CSV, GPX 1.1, or a
backup (JSON plus your photos, in one zip) you can restore on another instance.
It carries everything you created, but not data the server can rebuild or
instance-wide settings; what it leaves out is listed in
[`docs/claude/backups.md`](docs/claude/backups.md).

**Automatic backups.** Schedule data backups (and, separately, your uploaded
photos) to any S3-compatible storage — AWS S3, Backblaze B2, Cloudflare R2,
MinIO, Wasabi. Daily, weekly, or monthly, with optional retention limits.

**Reverse geocoding.** Fully offline and never on the push path. US points are
resolved by point-in-polygon against Census TIGER boundaries, so a point lands in
the town that actually *contains* it rather than the nearest larger one;
elsewhere a bundled offline place database is used. A background worker labels
new points shortly after they arrive, caching one lookup per ~111 m cell — no
network call, no rate limit, nothing to be blocked from.

**PWA.** Installable, works offline-ish, dark and light themes.

### The Android app

Roamly ships with a first-party Android client (`mobile/`, Kotlin + Jetpack
Compose) for people who don't want to wire up GPSLogger by hand. It logs in with
an API key — the durable credential, so it stays signed in even after the Django
session expires — and a device id is assigned automatically so uploads work
immediately.

The tracker is a foreground service built to survive Doze, battery saver,
reboots, and OS kills (durable intent flag, `START_STICKY`, a boot receiver, and
a watchdog coroutine that re-arms location updates if fixes stall). Interval, GPS
priority, minimum movement distance, and max accuracy are all tunable live.
Points are cached in Room and uploaded offline-first by a WorkManager job, with a
local CSV mirror written alongside. The app also browses your map, stats,
adventures, and health. It's built from source with Android Studio / Gradle (no
Play Store or F-Droid listing).

### Anything that speaks HTTP

You don't need the Roamly app at all. [GPSLogger](https://gpslogger.app/)
(Android) and [OwnTracks](https://owntracks.org/) (iOS/Android) both push to
Roamly out of the box, and anything that can POST JSON — curl, a Python script,
Tasker, Home Assistant, an Apple Shortcut — works against `/api/push/`.

---

## Quick start

You need Docker with the Compose plugin (`docker compose version` should
answer). The image is built for x86-64 and 64-bit ARM. From an empty folder:

```bash
mkdir roamly && cd roamly
curl -fsSL https://raw.githubusercontent.com/waxn/roamly/main/docker-compose.yml.example -o docker-compose.yml
cat > .env <<EOF
SECRET_KEY=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 16)
EOF
docker compose up -d
```

That starts three containers: the Roamly image (`waxn/roamly`), PostGIS and
Redis. On every start the image applies database migrations and collects static
files before the server comes up; `docker compose logs -f web` shows it. Open
`http://localhost:8001`, create an account (the first account on a new instance
becomes its admin), generate an API key under **Settings → API**, point a
tracker at `/api/push/`, and your points show up on the map within seconds.

Your data lives in `./data/postgres` (accounts and locations) and `./media`
(photos and videos). Those two folders are what to back up.

> **PostgreSQL + PostGIS is required in Docker.** The image refuses to start
> without a PostGIS `DATABASE_URL`, and the compose file builds one for its own
> `db` service from `POSTGRES_PASSWORD`. SQLite is for local development only:
> inside a container its file would be deleted with the container on the next
> update. Coming from an older image that ran on SQLite? Read
> [docs/upgrading.md](docs/upgrading.md) **before** you pull anything.

### On a real domain

Roamly does not terminate TLS. Put a reverse proxy on the same machine in front
of `127.0.0.1:8001` (Caddy: `roamly.example.com { reverse_proxy localhost:8001 }`),
then add to `.env` and run `docker compose up -d` again:

```bash
ALLOWED_HOSTS=roamly.example.com
CSRF_TRUSTED_ORIGINS=https://roamly.example.com
SITE_URL=https://roamly.example.com
```

`ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` are required for a real domain: a
hostname not in `ALLOWED_HOSTS` gets 400, and a sign-in from an origin not in
`CSRF_TRUSTED_ORIGINS` gets 403.

### Reaching it from your LAN

The compose file publishes the app on **127.0.0.1 only**. Docker writes its own
firewall rules ahead of ufw, so a port published on every interface is
reachable from outside whatever the host firewall says. To use the instance
directly from other machines, set `ROAMLY_BIND=0.0.0.0` in `.env` (and
`ROAMLY_PORT` to change 8001). Note that with `DEBUG` off (the default) the
session and CSRF cookies are marked `Secure`: browsers keep them over HTTPS or
on `localhost`, but not on `http://192.168.1.20:8001`, so you would not stay
signed in. A TLS proxy fixes that.

### Portainer

1. Create a new **Stack** and paste the contents of
   [`docker-compose.yml.example`](https://raw.githubusercontent.com/waxn/roamly/main/docker-compose.yml.example)
   into the web editor. It includes the `db` service; nothing else is needed.
2. Portainer resolves `./` paths against its own stack folder, so change
   `./data/...`, `./media` and `./staticfiles` to absolute host paths (for
   example `/srv/roamly/data/postgres`), and delete the `./docker-init` line.
3. Under **Environment variables** add `SECRET_KEY` and `POSTGRES_PASSWORD`,
   plus `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` for a real domain.
4. **Deploy the stack.** No `command:` is needed: the image migrates on start.

---

## Configuration

Everything is set through environment variables — in a `.env` file next to your
compose file, or in your host's stack settings. The compose file lists every
variable it passes to the container, so a variable that is only in `.env` does
nothing until it is listed there too. [`.env.example`](.env.example) documents
all of them.

| Variable | Required | Description |
|---|---|---|
| `SECRET_KEY` | Yes | Django secret key. Generate one with `openssl rand -hex 32`. |
| `POSTGRES_PASSWORD` | Yes | Password of the bundled PostGIS container. Keep it to letters and digits (`openssl rand -hex 16`): it goes into the database URL. |
| `ALLOWED_HOSTS` | For a real domain | Comma-separated hostnames, no protocol (e.g. `roamly.example.com`). Default `localhost,127.0.0.1`. |
| `CSRF_TRUSTED_ORIGINS` | For a real domain | Comma-separated origins **with** protocol (e.g. `https://roamly.example.com`). |
| `SITE_URL` | No | Public base for links in emails. Default `http://localhost:8001`. |
| `DEBUG` | No | Default `False`. Leave it off outside development: it shows full tracebacks with settings. |
| `DATABASE_URL` | No | Built from `POSTGRES_PASSWORD` for the bundled `db`. Set it only for a PostGIS server you run elsewhere (a direct connection, not a transaction pooler). |
| `ROAMLY_VERSION` | No | Image tag. Default `1.0`, which follows 1.0.x patch releases. |
| `ROAMLY_BIND` / `ROAMLY_PORT` | No | Where the app is published. Default `127.0.0.1` and `8001`. |
| `WEB_WORKERS` / `WEB_THREADS` | No | gunicorn processes and threads per process. Default 3 and 8. |
| `TRUSTED_PROXY_COUNT` | No | Reverse proxies in front (default 1). Decides the client IP every sign-in rate limit is keyed on. |
| `ADMIN_SIGNUP_KEY` | No | Lets a later signup become an instance admin by entering this key. The first account is always an admin. |
| `EMAIL_HOST` and friends | No | SMTP. Leave blank and every email feature stays off. |

> Change `SECRET_KEY` and `POSTGRES_PASSWORD` from anything you copied, and put
> Roamly behind HTTPS before exposing it to the internet. Don't publish the
> database port beyond `127.0.0.1`.

### Outbound connections

The server itself contacts, without any setup:

- **GitHub** (`api.github.com`, the repository in `MOBILE_UPDATE_REPO`, default
  `waxn/roamly`): every 15 minutes, to know the latest Android app release for
  the in-app updater. Carries only the server's IP address.
- **Open-Meteo**: a location rounded to about 1 km and a date, when a journal
  day has no weather yet. Can be switched off in the journal settings.
- **Overpass API mirrors**: bounding boxes of areas your users travelled
  through, when road, subway, water or place data is downloaded (an admin
  controls this in Admin Panel → Downloads).

Browsers fetch map tiles and map label fonts from the basemap providers. Every
other outside service (an AI provider, S3 backups, SMTP, Mapbox or OSRM road
snapping, flight lookups, push notifications, CAPTCHA, a backup server and the
Cloudflare DNS API) is off until an admin or user configures it. The instance's
`/privacy/` page lists every one, with what it sends.

---

## Architecture

A single Django app (`tracker/`) inside the `roamly` project. No separate
services or task queues — background work (geocoding, visit computation, POI
download, S3 backups) runs in Python threads launched from views, and stale jobs
auto-resume on startup.

- **Database** — PostgreSQL + PostGIS (required in Docker). PostGIS enables
  vector tiles and spatial queries. SQLite still works for local development,
  with fewer features; the `Location` and `Visit` models have dual backends so
  the same code runs on both.
- **Caching** — Redis when `REDIS_URL` is set (the compose file sets it), in
  memory otherwise. Per-user cache-generation keys invalidate every cached API
  response for a user whenever their location data changes.
- **Auth** — session-based for the web UI; an API-key Bearer middleware
  authenticates mobile and script clients on every endpoint.
- **Frontend** — server-rendered Django templates with vanilla JavaScript,
  MapLibre GL, and hand-rolled canvas charts. No build step.

**Stack:** Django 6 + Gunicorn, PostgreSQL 16 / PostGIS 3.5, Redis 8.10, Pillow
for image handling, boto3 for S3 backups. Android client: Kotlin, Jetpack
Compose, Room, WorkManager, Hilt.

### Running from source

The compose file pulls the published image. To build it from a checkout
instead, add a `docker-compose.override.yml` next to it; Compose merges it in
automatically, and git ignores it:

```bash
git clone https://github.com/waxn/roamly.git && cd roamly
cp docker-compose.yml.example docker-compose.yml
cp .env.example .env                  # set SECRET_KEY and POSTGRES_PASSWORD
cat > docker-compose.override.yml <<'YAML'
services:
  web:
    build:
      context: .
      # Optional: only if `pip install` cannot resolve DNS inside the build
      # container on your host.
      # network: host
    pull_policy: build
    # Optional: resolvers for the running container, if the host's do not work
    # from inside Docker.
    # dns:
    #   - 1.1.1.1
    #   - 8.8.8.8
YAML
docker compose up -d --build
```

After a `git pull`, run `docker compose up -d --build` again.

### Tests

See [TESTING.md](TESTING.md). In short, with a local PostGIS and the GeoDjango
libraries installed: `pip install -c constraints.txt -r requirements.txt -r
requirements-dev.txt`, then `pytest --create-db`.

---

## Updating

Read [docs/upgrading.md](docs/upgrading.md) before moving to a new release line
(for example 0.x to 1.0): it has the backup steps, the order for a live and a
backup server, and how to roll back. Within a release line:

```bash
docker compose exec -T db pg_dump -U roamly roamly > roamly-$(date +%F).sql
docker compose pull
docker compose up -d
```

The new container applies any new migrations before it starts serving.
Migrations only go forward, so the SQL dump (plus a copy of `./media`) is the
way back. Inside the app, Settings can also schedule automatic backups to any
S3-compatible bucket.

---

## Releases and image tags

Every push to `main` and every version tag (`v1.2.3`) runs the test suite and,
only if it passes, builds and pushes a multi-arch image (amd64 + arm64) to
Docker Hub (`.github/workflows/docker-publish.yml`). Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

| Git event | Docker tags published |
|---|---|
| Push to `main` | `latest`, `main` |
| Tag `v1.2.3` | `1.2.3`, `1.2` |

`latest` is the head of `main`, not the newest release. Pick a release with
`ROAMLY_VERSION` in `.env`: `1.2` follows that line's patch releases, `1.2.3`
stays put.

---

## Documentation

Full setup guides, the API reference, tracker configuration, and troubleshooting
live in the app itself at `/docs/`.

---

## License

Roamly is free software, released under the
[GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0). You may run,
study, modify and share it. If you modify Roamly and let other people use your
modified version over a network, the AGPL requires you to offer them the source
of your version. Third-party components and data keep their own licenses; they
are listed on the app's `/notices/` page.

## Legal pages: self-hosted vs. hosted

Every instance serves `/terms/`, `/privacy/` and `/notices/`. There are two
editions, chosen by one setting:

- **Self-hosted (default).** You run your own copy, so *you* are the operator of
  your users' data. The pages describe what the software does and defer to you
  for everything else. Read [`docs/legal-operator-guide.md`](docs/legal-operator-guide.md)
  before letting anyone else sign up.
- **Hosted service.** Set `ROAMLY_HOSTED=true` on the instance run as a public
  service, with `LEGAL_OPERATOR_NAME` and `LEGAL_GOVERNING_LAW` (the operator name
  also appears on the self-hosted pages). It swaps in
  the hosted terms and privacy policy, adds a required age-and-terms checkbox to
  signup, and records each acceptance.

The legal pages are a good-faith description of the software's behaviour, not
legal advice. If you operate an instance for other people, have a lawyer review
them for your jurisdiction.
