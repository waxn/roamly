#!/bin/sh
# Entrypoint of the Roamly image.
#
# 1. Refuses to start without a PostgreSQL/PostGIS DATABASE_URL. The image used
#    to fall back to SQLite at /app/db.sqlite3, which lives in the container's
#    own writable layer: every `docker compose pull && up -d` recreated the
#    container and threw the whole history away.
# 2. When the command is gunicorn (the image's CMD, or a compose `command:`
#    that starts with gunicorn), applies migrations and collects static files
#    first, so a compose file or a Portainer stack needs no `command:` at all.
#    ROAMLY_SKIP_MIGRATE=1 skips both.
# 3. Runs the command with exec, so gunicorn is PID 1 and gets docker's SIGTERM.
#
# Any other command passes straight through untouched, for example an older
# compose file's `sh -c "python manage.py migrate && ... && gunicorn ..."`, or
# `docker compose run --rm web python manage.py shell`.
#
# POSIX sh: the image's /bin/sh is dash.
set -eu

APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

case "${DATABASE_URL:-}" in
    postgres://*|postgresql://*|postgis://*|pgsql://*)
        ;;
    *)
        cat >&2 <<'MSG'
roamly: DATABASE_URL is not set to a PostgreSQL/PostGIS database, so Roamly will not start.

The Docker image runs on PostgreSQL + PostGIS only. SQLite is for local
development: inside a container its file lives in the container itself and is
deleted whenever the container is recreated (for example by an update).

- New install: start from docker-compose.yml.example. It runs the PostGIS `db`
  service and points DATABASE_URL at it; only SECRET_KEY and POSTGRES_PASSWORD
  have to be in .env.
- Coming from an image that ran on SQLite: the data lived inside the old
  container and survives only while that container exists. Do not remove it.
  Run it on its previous image tag, download a backup from each account
  (Settings -> Data Management -> Download Backup), then start this version
  with the db service and restore the backups.

Step by step: docs/upgrading.md
https://github.com/waxn/roamly/blob/main/docs/upgrading.md
MSG
        exit 64
        ;;
esac

if [ "$#" -eq 0 ]; then
    echo "roamly: no command given to the entrypoint" >&2
    exit 64
fi

if [ "$1" = "gunicorn" ] && [ "${ROAMLY_SKIP_MIGRATE:-}" != "1" ]; then
    echo "roamly: applying database migrations"
    python "$APP_DIR/manage.py" migrate --noinput
    echo "roamly: collecting static files"
    python "$APP_DIR/manage.py" collectstatic --noinput
fi

exec "$@"
