# Upgrading Roamly

This guide covers moving an existing instance to a new release line, and in
particular from 0.x to **1.0**. Within one release line (1.0.0 to 1.0.3) an
update is just a backup, `docker compose pull` and `docker compose up -d`; the
steps below are for the bigger moves. [CHANGELOG.md](../CHANGELOG.md) lists
what changed, with the breaking changes first.

What 1.0 changes for an install:

- The Docker image runs on **PostgreSQL + PostGIS only**. Without a PostGIS
  `DATABASE_URL` it exits with a message instead of falling back to SQLite.
- The image **applies migrations itself** when it starts (its entrypoint runs
  `migrate` and `collectstatic`, then gunicorn). A compose file needs no
  `command:`; an old one that still has `sh -c "migrate && ... && gunicorn"`
  keeps working.
- The shipped `docker-compose.yml.example` runs the published image
  `waxn/roamly:${ROAMLY_VERSION:-1.0}`, publishes the app on **127.0.0.1**
  only, and no longer mounts `./tracker/migrations`. A compose file that still
  mounts an old migrations folder there now stops at `migrate` with check
  `tracker.E001` instead of starting on a half-migrated database.
- **Uploaded files are access-checked**, and phones need **app 1.47**: 1.46
  and older shows no private photos. See [Apps, integrations and users](#apps-integrations-and-users).
- `?api_key=` in a URL works only on `/api/push/`; adventure PINs are stored
  hashed (migration 0127, one way); backups are format 29 (28 still restores).
- With a backup server, both nodes must move to 1.0 together (step 5).

Commands below use `docker compose`; add `sudo` if your Docker needs it. They
assume the stock service names (`web`, `db`) and database user and name
(`roamly`); adjust them if yours differ.

---

## 0. Before you pull anything

Nothing in this step changes your instance.

1. **Copy your compose file and `.env`** somewhere outside the folder:

   ```bash
   cp docker-compose.yml docker-compose.yml.before-1.0
   cp .env .env.before-1.0
   ```

   `docker-compose.yml` is yours: git ignores it, and a `git pull` never
   touches it. The repository ships `docker-compose.yml.example`.

2. **Find out whether you run on SQLite.** If your compose file has no `db`
   service, or `DATABASE_URL` is empty or missing in the `web` service's
   environment, the old image stored everything in `/app/db.sqlite3` *inside
   the container*. Go to [step 2](#2-sqlite-in-docker-export-before-you-pull)
   before anything else: pulling and recreating that container deletes the
   data.

3. **Check for local migrations** if your compose file mounts a folder onto
   `/app/tracker/migrations` (for example `./tracker/migrations:/app/tracker/migrations`,
   or `./migrations:/app/tracker/migrations` from an old README). 1.0 drops that
   mount, so whatever is in that folder stops being used.

   - In a git checkout:

     ```bash
     git status --porcelain tracker/migrations
     ```

     No output means the folder is exactly the repository's and the mount is
     safe to remove. Any `??` (untracked) or `M` (modified) file there is a
     migration that exists only on this machine. Stop and keep the mount until
     you know where it came from: the database has probably applied it, and
     the image does not have it.

   - Not a checkout (a folder Docker created): if it is empty, or its files
     all exist under the same names in the repository's `tracker/migrations/`,
     the mount is safe to remove. An empty folder there meant the image's
     migrations were hidden and `migrate` created no tables, so an instance
     that has been working had something else in it; compare before removing.

## 1. Back up

Take all three, and keep them until 1.0 has run for a while. Migrations only go
forward; the database dump is the way back.

```bash
# The whole database. -T matters: without it the dump goes through a
# terminal and can come out mangled.
docker compose exec -T db pg_dump -U roamly roamly > roamly-before-1.0.sql

# Photos, videos and profile pictures.
tar czf roamly-media-before-1.0.tgz media
```

Then download a backup from each account you care about (**Settings → Data
Management → Download Backup**). It is a zip of everything the account created,
including its photos, and can be restored on any instance. It leaves out what
the server can rebuild and instance-wide settings; the list is in
[docs/claude/backups.md](claude/backups.md).

## 2. SQLite in Docker: export before you pull

Only if step 0 found SQLite. The old container holds the only copy, in its own
writable layer. `docker compose pull` followed by `up`, `down`, or anything that
recreates the container deletes it. Do this **in the old, still-running
container**, before pulling:

1. Copy the database file out, as a safety copy (use your container's name;
   `docker compose ps` shows it):

   ```bash
   docker cp roamly_web:/app/db.sqlite3 ./roamly-before-1.0.sqlite3
   ```

2. Sign in to each account and download its backup (**Settings → Data
   Management → Download Backup**). Check that each zip opens.

3. Switch to the 1.0 compose file (step 3 below) and start it. It brings up an
   empty PostGIS database.

4. Create the accounts again (the first one becomes the admin), then restore
   each account's zip from **Settings → Data Management → Restore Backup**.

If the old container is already gone, the SQLite data went with it, unless you
copied `/app/db.sqlite3` out earlier. A copied file can be read by a source
checkout running locally on SQLite (leave `DATABASE_URL` unset), from which you
can download the backups the same way.

## 3. Installs that run the published image

1. Start from the new example and carry your settings over:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/waxn/roamly/main/docker-compose.yml.example -o docker-compose.yml
   ```

   Compare it with `docker-compose.yml.before-1.0` and copy over anything you
   had changed: extra environment variables, a different port, volume paths.
   `.env` keeps working as it is. Points to check:

   - `POSTGRES_PASSWORD` and `SECRET_KEY` must be in `.env`. `DATABASE_URL` can
     stay there, or be removed: the example builds it from `POSTGRES_PASSWORD`.
   - The app is now published on `127.0.0.1:8001`. If something on another
     machine reached it directly (not through a proxy on this host), set
     `ROAMLY_BIND=0.0.0.0` in `.env`. `ROAMLY_PORT` changes the port.
   - On a real domain, `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` must name it.

2. Pull and start:

   ```bash
   docker compose pull
   docker compose up -d
   docker compose logs -f web    # watch the migrations run, then gunicorn start
   ```

## 4. Installs built from a source checkout

```bash
git pull
```

Your `docker-compose.yml` is untouched by the pull. Either keep it, or move to
the example plus a build override (the README's "Running from source" shows
one). With your own file:

- Remove the `./tracker/migrations:/app/tracker/migrations` mount once step 0
  showed it is safe. Keeping it still works for a checkout whose folder matches
  the repository, but it stops new migrations from being part of the image you
  build.
- The `command:` can stay; the entrypoint passes it through. To use the image's
  own start-up instead, delete `command:` (or set it to
  `["gunicorn", "--config", "/app/docker/gunicorn.conf.py", "roamly.wsgi:application"]`).

Then rebuild and start:

```bash
docker compose up -d --build
docker compose logs -f web
```

## 5. A live server with a backup server

Read this before touching either node if you run active-passive HA (Admin panel
→ Backup server). The two nodes refuse to sync while their migrations differ,
and a primary that stops answering during its upgrade can make the standby take
over.

1. **On the backup server**, in Admin panel → Backup server, untick **Take over
   automatically when the main server is unreachable** and save. Do the same on
   the main server if you use automatic failback.
2. **Upgrade the main server** (step 3 or 4), and check it (step 6). Sync
   pauses now, with an error that the two nodes run different Roamly versions.
   That is expected; phones keep uploading to the main server.
3. **Upgrade the backup server promptly**, with its override file:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.standby.yml up -d    # add --build for a source build
   ```

   The 1.0 `docker-compose.standby.yml` sizes gunicorn with
   `WEB_WORKERS=1` / `WEB_THREADS=4` and its own gunicorn `command:`, so it
   still overrides a base compose file that has a `command:` of its own.
4. **Confirm sync resumes**: the backup server's Admin panel → Backup server
   status shows "Points synced" moving forward again within a few minutes, and
   no version error in its events.
5. **Turn automatic takeover back on** on the backup server (and failback on
   the main server, if you turned it off).

### Moving a backup server to 1.7

1.7 encrypts everything the two nodes send each other, so a 1.6 node and a 1.7
node can't sync at all. Follow the steps above, **main server first**: a 1.6
backup can't read the new main server's answers but never counts them as an
outage, and a 1.7 backup facing a 1.6 main server only raises an alert. Then:

- **Remove the media `rsync` cron job** on the backup if you added one. The
  backup now mirrors media itself, and rsync's `--delete` would wipe its
  temporary folder in the middle of a copy.
- **Take `docker-compose.standby.yml` from 1.7** (it is in the repository and
  in the image). It adds two optional services that stay off unless
  `COMPOSE_PROFILES` turns them on, and rotates the containers' logs.
- **Make sure email works on the backup** (the same `EMAIL_*` lines as the main
  server in its `.env`), then press **Send a test alert** on both servers.
- Nothing else changes for the DNS-switch setup you have. To move to the
  tunnel-connector method instead, or to rebuild the backup from scratch, use
  **Set up a backup server** on the main server and run its command on the
  backup VPS (it replaces the backup's data and `.env`, keeping the database
  password).

More on how the nodes work: [docs/claude/ha.md](claude/ha.md).

## 6. Verify

- `docker compose ps` shows `web` as **healthy** after a minute or two (the
  image carries its own health check).
- `curl -s http://127.0.0.1:8001/healthz/` (use your `ROAMLY_PORT`) answers
  `{"status": "ok", ...}` with both checks `ok`.
- The page footer shows the new version.
- You can sign in, and the map shows your history.
- A test point arrives: send one from the phone app, or

  ```bash
  curl -X POST http://127.0.0.1:8001/api/push/ \
    -H "Authorization: Bearer YOUR_API_KEY" -H "Content-Type: application/json" \
    -d '{"device_id": "upgrade-check", "latitude": 51.5, "longitude": -0.12}'
  ```

### Apps, integrations and users

What changes for the people and tools using the instance. None of it needs a
command; check each that applies.

1. **Update the Android app to 1.47 or newer** on every phone (the app's own
   updater offers it). `/media/` now serves a photo only to someone allowed to
   see it, and 1.46 or older loads photos without signing in, so it shows
   none of the private ones. Videos play from signed links that expire after
   90 days.
2. **Images linked from outside Roamly** (a forum post, a wiki) that point at a
   private photo now answer 404. Public adventure pages and trip-blog share
   links keep working for their viewers.
3. **Scripts that put the API key in the URL** (`?api_key=…`) must send it as
   `Authorization: Bearer YOUR_API_KEY` instead, except on `/api/push/`
   (OwnTracks' HTTP mode), which still takes it in the URL. `/api/push/batch/`
   needs the header.
4. **PIN-protected adventures:** the PINs are hashed during the upgrade
   (migration 0127; there is no way back except the dump from step 1).
   Everyone who had unlocked a page enters the PIN once more.
5. **Backups:** new backups are format 29. A 1.0 server restores format 28 and
   older; restoring format 29 on a 0.x server is not supported, so keep the
   backups from step 1 for a rollback. A restore now attributes everything to the
   restoring account and no longer recreates other people's memberships of
   your adventures and circles: invite them again after restoring.
6. **Imports** skip rows that carry no time (GPX route points, KML placemarks
   without a timestamp), which used to be stored at the moment of import. The
   result counts them under errors.

## 7. Roll back

Migrations are forward-only: an older image cannot run on a database a newer one
has migrated. Rolling back means the old image **and** the dump from step 1.

1. Go back to the previous version's files:
   - **To a 0.x release:** put back `docker-compose.yml.before-1.0` (and
     `.env.before-1.0`), with its `web` image pinned to the release you ran,
     e.g. `waxn/roamly:0.109.0`, or check out that tag for a source build.
     A 0.x image has no entrypoint, so it needs that file's own
     `command:` (migrate, collectstatic, gunicorn); the 1.0 example has none
     and would start it without collecting static files.
   - **Within 1.x:** set `ROAMLY_VERSION` in `.env` to the release you ran,
     e.g. `1.0.1`.
2. Stop the app and restore the dump into an empty database:

   ```bash
   docker compose stop web
   docker compose exec -T db psql -U roamly -d postgres -c "DROP DATABASE roamly;" -c "CREATE DATABASE roamly OWNER roamly;"
   docker compose exec -T db psql -U roamly -d roamly < roamly-before-1.0.sql
   docker compose up -d
   ```

3. Restore `./media` from the tarball if it changed.

Points uploaded between the upgrade and the rollback are not in the dump. The
phone app keeps every point until the server confirms it, so points from the
app are only lost if they were confirmed by the newer version. If that window
matters, export them as CSV or GPX from the newer version first and import them
again after the rollback.
