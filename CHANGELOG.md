# Changelog

Notable changes to the Roamly server and its Docker image. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). The Android app has its own notes
in [`mobile/changelog/`](mobile/changelog/). Before moving to a new release
line, read [docs/upgrading.md](docs/upgrading.md).

## [Unreleased]

### Breaking

- **Docker requires PostgreSQL + PostGIS.** The image no longer falls back to
  SQLite: without a PostGIS `DATABASE_URL` the container exits with
  directions, and `settings.py` refuses the same case inside the image.
  SQLite stays for local development. An install that ran the image on SQLite
  must export its data from the old container **before** pulling (see
  docs/upgrading.md).
- **The image applies migrations itself.** Its entrypoint runs `migrate` and
  `collectstatic` before gunicorn starts, so a compose file needs no
  `command:`. A compose file that still has its own
  `sh -c "migrate && ... && gunicorn"` command keeps working unchanged.
- **The `./tracker/migrations` bind mount is gone** from the example compose
  file and every install guide. Mounting a folder there hides the image's own
  migrations; remove it from your compose file after the checks in
  docs/upgrading.md.
- **The web port binds to 127.0.0.1 by default** in docker-compose.yml.example.
  Set `ROAMLY_BIND=0.0.0.0` to reach the app from other machines.
- **The Supabase option is removed** from `.env.example`: it could not work
  with the shipped compose file. An external PostGIS is an advanced override
  of `DATABASE_URL`.

### Added

- `docker/entrypoint.sh` and `docker/gunicorn.conf.py` in the image, with
  `WEB_WORKERS`, `WEB_THREADS` and `ROAMLY_SKIP_MIGRATE`.
- A `HEALTHCHECK` in the image itself.
- `ROAMLY_VERSION`, `ROAMLY_BIND` and `ROAMLY_PORT` in the example compose file.
- This changelog and `docs/upgrading.md`.

### Changed

- docker-compose.yml.example runs the published image
  (`waxn/roamly:${ROAMLY_VERSION:-1.0}`) instead of building from source; a
  build-from-source override, with the optional DNS settings, is in the
  README. It needs only `SECRET_KEY` and `POSTGRES_PASSWORD` in `.env` and
  derives `DATABASE_URL` from the password.
- The backup-server override sizes gunicorn with `WEB_WORKERS=1` /
  `WEB_THREADS=4`.
- README, the /get/ quick start and the in-app docs download the example
  compose file from an empty folder; README and TESTING.md were rewritten.
- The image's gunicorn now also has `max_requests` 10000 / jitter 500, which
  only the compose command used to pass.

### Fixed

- The container health check no longer reports a healthy server as unhealthy
  when `ALLOWED_HOSTS` names a real domain (400) or `SSL_REDIRECT` is on (301).
- Spaces in `ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` (`a.com, b.com`) no longer
  make the second name fail.
- The `SITE_URL` fallback uses port 8001, the port the compose file publishes.

### Security

- The example compose file no longer publishes the app on every interface,
  where Docker's own firewall rules bypass ufw.
- Local SQLite files, tooling caches and the firmware sources are kept out of
  the image's build context.

## [0.109.0] - 2026-12-05

Recorded activities can be cropped, expanded, cut and paused, with version
history on the web and the phone; backups carry the edits (format 28).

## [0.108.0] - 2026-12-04

Security and data-safety fixes: escaped names in pages, account files deleted
with the account, S3 endpoints checked, restores that no longer roll back
silently, scheduled backups taken over when stalled, schedulers only in
server processes, unstorable points rejected.

## [0.107.1] - 2026-12-04

Shared CSS and JS served as cacheable static files; date-field fixes on
adventures and stats.

## [0.107.0] - 2026-12-03

Active-passive HA with a backup server, a switch for all background
schedulers, and a nightly all-time map precompute.

## [0.106.1] - 2026-12-03

Custom dropdowns and date pickers follow their disabled state.

## [0.106.0] - 2026-12-02

Roamly Wrapped yearly story, a rebuilt welcome tour, and the Timeline's day
map on journals and adventures.

## [0.105.0] - 2026-12-02

The Trip Lines map matcher runs in Rust, matched trips are cached, and the
snapping provider can be chosen up front.

## [0.104.3] - 2026-12-01

Trip Lines are map-matched onto the roads actually driven.

## [0.104.2] - 2026-12-01

Trip Lines follow every road between fixes, querying the corridor piece by
piece.

## [0.104.1] - 2026-12-01

Release-process fix: the footer version is bumped before tagging.

## [0.104.0] - 2026-12-01

Trip Lines follow matched roads and are drawn like the Timeline map.

## [0.103.0] - 2026-11-30

The landing page leads with a replayable year on an atlas.

## [0.102.0] - 2026-11-30

Chronicle-style landing page; /get/ added to the sitemap.

## [0.101.0] - 2026-11-30

Boat as a transport mode with a downloaded water layer, the /get/ quickstart
page, a new public site, and privacy policies in numbered legal form.

## [0.100.0] - 2026-11-29

Delete points from a flight's recorded track on the web map.

Older releases are listed on the repository's
[tags page](https://github.com/waxn/roamly/tags).
