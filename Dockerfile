# --- Native map matcher ------------------------------------------------------
# roadmatch/ is the Rust port of tracker/road_match.py's map matcher (Trip
# Lines). Built in its own stage so the toolchain never reaches the runtime
# image; only the wheel does. Rebuilt only when roadmatch/ changes.
FROM python:3.13-slim AS roadmatch
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo PATH=/opt/cargo/bin:$PATH
RUN case "$TARGETARCH" in arm64) arch=aarch64 ;; *) arch=x86_64 ;; esac \
    && curl -sSf -o /tmp/rustup-init "https://static.rust-lang.org/rustup/dist/${arch}-unknown-linux-gnu/rustup-init" \
    && chmod +x /tmp/rustup-init \
    && /tmp/rustup-init -y --no-modify-path --profile minimal --default-toolchain 1.100.0 \
    && rm /tmp/rustup-init
RUN pip install --no-cache-dir maturin==1.16.0
COPY roadmatch/ /src/roadmatch/
RUN cd /src/roadmatch && maturin build --release --locked --compatibility linux --auditwheel skip --out /wheels

# --- App ---------------------------------------------------------------------
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
WORKDIR /app

# Install GeoDjango system dependencies, plus ffmpeg for trip-blog video
# transcoding (tracker/video_tasks.py)
RUN apt-get update && apt-get install -y --no-install-recommends \
    binutils libproj-dev gdal-bin libgdal-dev libgeos-dev libpq-dev gcc ffmpeg \
    && rm -rf /var/lib/apt/lists/*

ENV CPLUS_INCLUDE_PATH=/usr/include/gdal
ENV C_INCLUDE_PATH=/usr/include/gdal

# constraints.txt pins what requirements.txt's specifiers resolve to, so the
# image is reproducible across rebuilds. See the header in that file.
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -c constraints.txt -r requirements.txt

# cloudflared, for a backup server (HA standby): its ha-connector service runs
# a second connector of the main tunnel during an outage, and its tunnel
# service runs the backup's own tunnel (docker-compose.standby.yml). A static
# Go binary from Cloudflare's multi-arch image; pinned, bumped like any
# dependency (docs/claude/dependencies.md). Unused on a main server.
COPY --from=cloudflare/cloudflared:2026.12.2 /usr/local/bin/cloudflared /usr/local/bin/cloudflared
# Fail the build, not a takeover, if the binary doesn't run on this
# architecture or this base image.
RUN cloudflared --version

COPY --from=roadmatch /wheels /tmp/roadmatch-wheels
RUN pip install --no-cache-dir /tmp/roadmatch-wheels/*.whl && rm -rf /tmp/roadmatch-wheels

COPY . .
RUN mkdir -p /app/staticfiles /app/media

# The native matcher must give exactly what the Python reference gives (the
# test suite runs the Python one: CI has no Rust toolchain). If they ever
# disagree, the image fails to build rather than drawing different lines.
RUN python -m tracker.road_match_parity

EXPOSE 8000

# Docker runs on PostgreSQL + PostGIS only: with this set, settings.py refuses
# to start without DATABASE_URL, and so does the entrypoint (with directions).
# Set after the build steps above, none of which have a database to point at.
ENV ROAMLY_IN_CONTAINER=1

# Talks to gunicorn from inside the container, so the request comes from
# loopback and HealthzMiddleware answers it before the Host check and the HTTPS
# redirect: ALLOWED_HOSTS set to a real domain (400) or SSL_REDIRECT=True (301)
# no longer make a healthy container read as unhealthy. Python rather than
# curl, which the slim base image does not have. The start period covers the
# migrations the entrypoint runs on the first start after an update.
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz/', timeout=5).status == 200 else 1)"]

# The entrypoint migrates and collects static files before gunicorn starts,
# and passes any other command through untouched (docker/entrypoint.sh).
# Run with sh rather than relying on the file's exec bit, which a checkout on
# a filesystem without one (Windows) would lose.
ENTRYPOINT ["/bin/sh", "/app/docker/entrypoint.sh"]
# Worker class, counts and timeouts live in docker/gunicorn.conf.py
# (WEB_WORKERS / WEB_THREADS size it).
CMD ["gunicorn", "--config", "/app/docker/gunicorn.conf.py", "roamly.wsgi:application"]
