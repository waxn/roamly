"""Gunicorn settings for the Roamly image.

The image's CMD loads this file (`gunicorn --config /app/docker/gunicorn.conf.py
roamly.wsgi:application`), so a compose file needs no `command:` to get them.
Command-line flags still win over anything here, which is how an older compose
file that passes its own flags keeps working.

WEB_WORKERS and WEB_THREADS size the server: 3 x 8 by default, 1 x 4 on the
backup-server override (docker-compose.standby.yml) for a 512 MB VPS.
"""
import os


def _positive_int(name, default):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f'{name} must be a whole number, got {raw!r}') from None
    if value < 1:
        raise SystemExit(f'{name} must be at least 1, got {value}')
    return value


bind = '0.0.0.0:8000'

# gthread rather than the default sync worker. With sync workers, 3 workers
# meant 3 concurrent requests for the entire app, and a single blocking call
# took a third of it: mobile_download_apk streams a ~40 MB APK from GitHub
# with a 120 s timeout, unauthenticated. Three of those and the site was down.
worker_class = 'gthread'
workers = _positive_int('WEB_WORKERS', 3)
threads = _positive_int('WEB_THREADS', 8)

timeout = 120
graceful_timeout = 30

# max_requests was 500. All background work (geocoding, imports, POI matching,
# visit detection, backup export, the schedulers) runs in daemon threads
# started from apps.ready(), so recycling a worker kills whatever it was doing
# mid-flight. A phone pushing every 30 s plus a browser polling a status
# endpoint reaches 500 requests in minutes, and job recovery only fires when
# someone polls that job's status, so an unattended run just died. 10000 keeps
# the leak protection the setting is for without shredding jobs several times
# an hour.
max_requests = 10000
max_requests_jitter = 500

# Never preload. apps.ready() would run in the master before the fork, threads
# do not survive fork(), and each module's `_scheduler_thread` guard would then
# see a non-None object in the workers and skip starting them: every background
# job would silently stop.
preload_app = False
