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

COPY --from=roadmatch /wheels /tmp/roadmatch-wheels
RUN pip install --no-cache-dir /tmp/roadmatch-wheels/*.whl && rm -rf /tmp/roadmatch-wheels

COPY . .
RUN mkdir -p /app/staticfiles /app/media

# The native matcher must give exactly what the Python reference gives (the
# test suite runs the Python one: CI has no Rust toolchain). If they ever
# disagree, the image fails to build rather than drawing different lines.
RUN python -m tracker.road_match_parity

EXPOSE 8000
# Kept in step with docker-compose.yml.example. gthread rather than the
# default sync worker: 3 sync workers is 3 concurrent requests for the whole
# app, and one slow streaming download takes a third of that.
CMD ["gunicorn", "roamly.wsgi:application", "--bind", "0.0.0.0:8000", \
     "--worker-class", "gthread", "--workers", "3", "--threads", "8", \
     "--timeout", "120", "--graceful-timeout", "30"]
