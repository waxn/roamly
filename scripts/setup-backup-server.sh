#!/usr/bin/env bash
# Roamly backup-server setup: one command on a fresh VPS.
#
# Don't download this file from GitHub: get the command from your MAIN
# server's Admin panel -> Backup server -> "Set up a backup server". It serves
# this script with its own version and address filled in, and gives you a
# one-time code (valid 30 minutes, works once):
#
#   curl -fsSL https://primary.example.com/ha/setup.sh | sudo bash -s -- https://primary.example.com <code>
#
# What it does, in order (it asks before anything optional):
#   1. installs Docker if it is missing (Docker's official get.docker.com script);
#   2. adds 2 GB of swap on a small machine;
#   3. turns on automatic time sync (the two servers must agree on the time);
#   4. collects every setting from the main server with the one-time code
#      (the settings travel encrypted with a key only the code can open) and
#      writes them to /opt/roamly-backup (.env is readable by root only);
#   5. starts Roamly and copies your data over;
#   6. installs a timer that keeps this server on the main server's version;
#   7. offers automatic security updates for the operating system.
#
# Re-running it with a new code re-pairs (keeping the copied data).
# Environment: ROAMLY_BACKUP_DIR (default /opt/roamly-backup), ROAMLY_YES=1
# (answer yes to every question).
set -euo pipefail

ROAMLY_VERSION="__ROAMLY_VERSION__"
MAIN_URL="${1:-__MAIN_URL__}"
CODE="${2:-}"
DIR="${ROAMLY_BACKUP_DIR:-/opt/roamly-backup}"
IMAGE="waxn/roamly:${ROAMLY_VERSION}"
YES="${ROAMLY_YES:-}"

say()  { printf '\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33m!!  %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31mxx  %s\033[0m\n' "$*" >&2; exit 1; }
ask() {   # ask "question" y|n  -> true for yes
    local q="$1" def="$2" a=""
    if [ -n "$YES" ]; then [ "$def" = y ] || [ "$YES" = 1 ]; return; fi
    if [ -r /dev/tty ]; then
        read -r -p "$q [$([ "$def" = y ] && echo Y/n || echo y/N)] " a </dev/tty || a=""
    fi
    a="${a:-$def}"
    [[ "$a" =~ ^[Yy] ]]
}

[ "$(id -u)" = 0 ] || die "Run it as root: put sudo before bash."
case "$ROAMLY_VERSION" in
    *__*) die "Get this script from your main server (Admin panel -> Backup server), not from GitHub." ;;
esac
[[ "$ROAMLY_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "Unexpected version '$ROAMLY_VERSION'."
[[ "$MAIN_URL" =~ ^https?://[A-Za-z0-9.:-]+/?$ ]] || die "Usage: setup.sh https://primary.example.com <code>"
command -v curl >/dev/null 2>&1 || die "curl is needed (apt-get install curl)."
if [ -z "$CODE" ]; then
    [ -r /dev/tty ] || die "No pairing code given."
    read -r -s -p "Pairing code from the main server: " CODE </dev/tty
    echo
fi
[[ "$CODE" =~ ^[A-Za-z0-9_-]{20,64}$ ]] || die "That doesn't look like a pairing code."

# 1. Docker -------------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
    ask "Docker is not installed. Install it with Docker's official script (get.docker.com)?" y \
        || die "Install Docker, then run this again."
    say "Installing Docker"
    curl -fsSL https://get.docker.com | sh
fi
docker compose version >/dev/null 2>&1 \
    || die "Docker Compose v2 is missing ('docker compose'). Install the docker-compose-plugin package."
systemctl enable --now docker >/dev/null 2>&1 || true

# 2. Swap ---------------------------------------------------------------------
mem_kb=$(awk '/^MemTotal/{print $2}' /proc/meminfo)
swap_kb=$(awk '/^SwapTotal/{print $2}' /proc/meminfo)
if [ "$mem_kb" -lt 1600000 ] && [ "$swap_kb" -lt 1000000 ] && [ ! -e /swapfile ]; then
    if ask "This machine has $((mem_kb / 1024)) MB of memory and no swap. Add a 2 GB swap file (recommended)?" y; then
        say "Adding 2 GB of swap"
        fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
        chmod 600 /swapfile
        mkswap /swapfile >/dev/null
        swapon /swapfile
        grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi
fi

# 3. Time ---------------------------------------------------------------------
timedatectl set-ntp true >/dev/null 2>&1 || warn "Could not turn on time sync; make sure the clock is right."

# 4. Settings -----------------------------------------------------------------
# Another Roamly on this machine (a main server, or a backup set up by hand)
# uses the same container names; check before the one-time code is spent.
for name in roamly_web roamly_db roamly_redis; do
    owner=$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$name" 2>/dev/null || true)
    if [ -n "$owner" ] && [ "$owner" != "$DIR" ]; then
        die "This machine already runs Roamly from $owner (container $name). A backup server needs a machine of its own, or set ROAMLY_BACKUP_DIR=$owner to turn that one into this backup (its data is replaced)."
    fi
done
mkdir -p "$DIR"
chmod 700 "$DIR"
say "Downloading Roamly $ROAMLY_VERSION"
docker pull -q "$IMAGE" >/dev/null \
    || die "Could not download $IMAGE. A backup server runs the published image of the main server's exact version."
say "Collecting the settings from $MAIN_URL"
export ROAMLY_PAIR_CODE="$CODE"
SUMMARY=$(docker run --rm -e ROAMLY_PAIR_CODE -v "$DIR:/out" --entrypoint python "$IMAGE" \
          /app/tracker/ha/pairclient.py "$MAIN_URL" /out) || die "Pairing failed (see above)."
unset ROAMLY_PAIR_CODE CODE
chmod 600 "$DIR/.env"

# 5. Start and copy -----------------------------------------------------------
cd "$DIR"
say "Starting the backup server"
docker compose up -d --remove-orphans
say "Waiting for it to come up (the first start applies the database schema)"
up=""
for _ in $(seq 1 120); do
    if docker compose exec -T web python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz/', timeout=5).status == 200 else 1)" >/dev/null 2>&1; then
        up=1
        break
    fi
    sleep 5
done
[ -n "$up" ] || die "Roamly did not start. See: cd $DIR && sudo docker compose logs web --tail=50"
say "Copying your data from the main server (a few minutes per million points)"
say "If this stops or your connection drops, create a new setup command on the main server and run it here: it starts over safely."
docker compose exec -T web python manage.py ha_standby_init /app/data/ha/node.json --bootstrap \
    || die "Setup stopped (see above). Fix it, then run a new setup command from the main server; it starts over safely."

# 6. Self-updater -------------------------------------------------------------
say "Installing the self-updater"
cat > /usr/local/sbin/roamly-backup-update <<UPDATER
#!/bin/sh
# Keeps this Roamly backup server on the main server's version (installed by
# the setup script). The web container writes the main server's version, read
# from its authenticated status answer, to data/ha/want_version; this pulls
# that release of the official image and restarts. Run every 15 minutes by
# roamly-backup-update.timer.
set -eu
DIR="$DIR"
WANT_FILE="\$DIR/data/ha/want_version"
STATUS="\$DIR/data/ha/update_status"
[ -f "\$WANT_FILE" ] || exit 0
WANT=\$(tr -d ' \r\n' < "\$WANT_FILE")
echo "\$WANT" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\$' || { echo "ignoring bad version '\$WANT'" >&2; exit 1; }
CUR=\$(sed -n "s/^ROAMLY_VERSION=//p" "\$DIR/.env" | tr -d "'\"")
[ "\$WANT" = "\$CUR" ] && exit 0
cd "\$DIR"
NOW=\$(date -u +%Y-%m-%dT%H:%M:%SZ)
if docker pull -q "waxn/roamly:\$WANT" >/dev/null 2>&1; then
    sed -i "s/^ROAMLY_VERSION=.*/ROAMLY_VERSION=\$WANT/" .env
    docker compose up -d --remove-orphans
    docker image prune -f >/dev/null 2>&1 || true
    printf 'ok %s %s\n' "\$WANT" "\$NOW" > "\$STATUS"
else
    printf 'failed %s %s\n' "\$WANT" "\$NOW" > "\$STATUS"
    exit 1
fi
UPDATER
chmod 755 /usr/local/sbin/roamly-backup-update
cat > /etc/systemd/system/roamly-backup-update.service <<'UNIT'
[Unit]
Description=Keep the Roamly backup server on the main server's version
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/roamly-backup-update
UNIT
cat > /etc/systemd/system/roamly-backup-update.timer <<'UNIT'
[Unit]
Description=Check the Roamly backup server's version every 15 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=15min
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now roamly-backup-update.timer >/dev/null 2>&1 \
    || warn "Could not enable the update timer (no systemd?). Run /usr/local/sbin/roamly-backup-update from cron instead."

# 7. OS security updates ------------------------------------------------------
if command -v apt-get >/dev/null 2>&1 && ! dpkg -s unattended-upgrades >/dev/null 2>&1; then
    if ask "Install automatic security updates for the operating system (recommended)?" y; then
        say "Turning on automatic security updates"
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq unattended-upgrades >/dev/null
        dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null 2>&1 || true
    fi
fi

say "Done."
echo
echo "  The backup server is running in $DIR and follows your main server."
echo "  Settings: $SUMMARY"
echo "  Its admin panel: sign in with your usual account on the backup's address,"
echo "  then open Admin panel -> Backup server. Press \"Send a test alert\" there."
echo "  Photos and other media copy over in the background during the next minutes."
echo
echo "  Nothing needs to stay open: it restarts with the machine and updates itself."
