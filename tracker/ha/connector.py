"""Connector failover: the backup runs a second connector of the main tunnel.

For tunnels made in the Cloudflare dashboard. Nothing in DNS changes: the
public name keeps pointing at the main server's tunnel, and during an outage
the backup server starts a second ``cloudflared`` connector of that same tunnel
(with its token, ``ROAMLY_MAIN_TUNNEL_TOKEN``). Cloudflare sends each request to
a connected replica, so with the main server gone every request reaches the
backup. Nothing needs a Cloudflare API token.

This module runs in its own small container (``python manage.py ha_connector``,
the ``ha-connector`` service of docker-compose.standby.yml) that shares the web
container's network, so the tunnel's routes reach gunicorn the way they do on
the main server. Only that container ever sees the tunnel token. It does one
thing: every few seconds it reads this node's HA state from the database, runs
the connector while the node is ACTIVE, stops it otherwise, and reports back on
``HANodeConfig.connector_state`` / ``connector_seen_at``. The web container
decides; this container obeys and reports, so a crash here can't promote
anything.

Routes: the tunnel's routes are configured in the dashboard for the main
server, e.g. ``http://localhost:8001`` or ``http://web:8000``. cloudflared logs
the configuration it receives; the runner reads the service addresses from it
and, for ``localhost`` / ``127.0.0.1`` on a port other than gunicorn's 8000,
listens on that port and forwards to gunicorn. Other hosts (``web``, the
container's name) are checked for a TCP answer. A route the backup can't reach
is reported on ``connector_state['routes']`` and emailed by the web side
(health.check_connector). cloudflared only receives its routes once connected,
so they are learned during the first takeover; the admin panel's "Test
takeover" runs the connector for a minute to learn them before you need them.
"""

import json
import logging
import os
import re
import select
import signal
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

POLL_S = 5
HEARTBEAT_S = 15
STOP_GRACE_S = 15
RESTART_BACKOFF_S = 10
GUNICORN = ('127.0.0.1', 8000)
TOKEN_ENV = 'ROAMLY_MAIN_TUNNEL_TOKEN'
CLOUDFLARED = os.environ.get('ROAMLY_CLOUDFLARED', '/usr/local/bin/cloudflared')

_REGISTERED = re.compile(r'Registered tunnel connection')
_UNREGISTERED = re.compile(r'(Unregistered tunnel connection|Connection terminated)')
_CONFIG = re.compile(r'Updated to new configuration config="?(.*?)"?\s+version=', re.S)
_SERVICE = re.compile(r'"service"\s*:\s*"([^"]+)"')


def token():
    return (os.environ.get(TOKEN_ENV) or '').strip()


def services_from_log(line):
    """The origin service URLs in a cloudflared 'Updated to new configuration'
    line (the JSON is escaped inside a quoted logfmt value)."""
    m = _CONFIG.search(line)
    text = m.group(1) if m else line
    text = text.replace('\\"', '"').replace('\\\\', '\\')
    out = []
    for svc in _SERVICE.findall(text):
        if svc.startswith(('http://', 'https://')) and svc not in out:
            out.append(svc)
    return out


# ── port forwarding for localhost routes ──────────────────────────────────────

class _Forwarder(threading.Thread):
    """127.0.0.1:<port> → gunicorn, for a route like http://localhost:8001."""

    def __init__(self, port):
        super().__init__(daemon=True, name=f'ha-fwd-{port}')
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', port))
        self.sock.listen(64)
        self._stop = False

    def run(self):
        while not self._stop:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._pipe, args=(client,), daemon=True).start()

    @staticmethod
    def _pipe(client):
        try:
            upstream = socket.create_connection(GUNICORN, timeout=10)
        except OSError:
            client.close()
            return
        socks = [client, upstream]
        try:
            while True:
                readable, _, _ = select.select(socks, [], [], 300)
                if not readable:
                    return
                for s in readable:
                    data = s.recv(65536)
                    if not data:
                        return
                    (upstream if s is client else client).sendall(data)
        except OSError:
            return
        finally:
            client.close()
            upstream.close()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


def _reachable(host, port):
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def check_routes(services, forwarders):
    """Make each route reachable from here, if it can be. Returns
    {service: 'ok' | reason}."""
    result = {}
    for svc in services:
        u = urlsplit(svc)
        host = (u.hostname or '').lower()
        port = u.port or (443 if u.scheme == 'https' else 80)
        if host in ('localhost', '127.0.0.1', '::1'):
            if u.scheme == 'https':
                result[svc] = 'https to localhost is not supported on the backup; use http://'
                continue
            if port == GUNICORN[1]:
                result[svc] = 'ok'
                continue
            if port not in forwarders:
                try:
                    fwd = _Forwarder(port)
                    fwd.start()
                    forwarders[port] = fwd
                except OSError as e:
                    result[svc] = f'could not listen on port {port}: {e}'
                    continue
            result[svc] = 'ok'
            continue
        result[svc] = 'ok' if _reachable(host, port) else (
            f"{host}:{port} can't be reached from the backup server. Point this route at "
            "http://localhost:<port> or http://web:8000 in the dashboard")
    return result


# ── the runner ────────────────────────────────────────────────────────────────

class Runner:
    def __init__(self):
        self.proc = None
        self.lines = []
        self.connections = 0
        self.services = []
        self.routes = {}
        self.forwarders = {}
        self.started_at = None
        self.last_exit = None
        self.next_start = 0.0
        self._lock = threading.Lock()

    # cloudflared's output
    def _reader(self, proc):
        for raw in iter(proc.stdout.readline, b''):
            line = raw.decode('utf-8', 'replace').rstrip()
            with self._lock:
                self.lines = (self.lines + [line[:400]])[-20:]
                if _REGISTERED.search(line):
                    self.connections += 1
                elif _UNREGISTERED.search(line) and self.connections > 0:
                    self.connections -= 1
                if 'Updated to new configuration' in line:
                    svcs = services_from_log(line)
                    if svcs:
                        self.services = svcs
                        self.routes = check_routes(svcs, self.forwarders)

    def start(self):
        env = {k: v for k, v in os.environ.items() if k != TOKEN_ENV}
        env['TUNNEL_TOKEN'] = token()          # via the environment, never argv (ps shows argv)
        env['NO_AUTOUPDATE'] = 'true'
        self.connections = 0
        self.proc = subprocess.Popen(
            [CLOUDFLARED, 'tunnel', '--no-autoupdate', '--grace-period', '5s', '--loglevel', 'info', 'run'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        self.started_at = time.time()
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        logger.info('ha_connector: started cloudflared (pid %s)', self.proc.pid)

    def stop(self):
        p = self.proc
        if p is None:
            return
        p.send_signal(signal.SIGTERM)
        try:
            p.wait(STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(5)
        logger.info('ha_connector: stopped cloudflared')
        self.proc = None
        self.connections = 0
        self.started_at = None

    def state(self, want, error=''):
        with self._lock:
            return {
                'want': want,
                'running': self.proc is not None and self.proc.poll() is None,
                'connections': self.connections,
                'since': self.started_at,
                'services': self.services,
                'routes': self.routes,
                'token': bool(token()),
                'binary': os.path.exists(CLOUDFLARED),
                'last_exit': self.last_exit,
                'error': error,
                'log': self.lines[-8:],
            }

    def step(self, want):
        error = ''
        if self.proc is not None and self.proc.poll() is not None:
            self.last_exit = {'code': self.proc.returncode, 'at': time.time()}
            logger.warning('ha_connector: cloudflared exited with %s', self.proc.returncode)
            self.proc = None
            self.connections = 0
            self.next_start = time.time() + RESTART_BACKOFF_S
        if want and self.proc is None:
            if not token():
                error = f'{TOKEN_ENV} is not set in this container'
            elif not os.path.exists(CLOUDFLARED):
                error = f'{CLOUDFLARED} is missing from the image'
            elif time.time() >= self.next_start:
                try:
                    self.start()
                except OSError as e:
                    error = f'could not start cloudflared: {e}'
                    self.next_start = time.time() + RESTART_BACKOFF_S
        elif not want and self.proc is not None:
            self.stop()
        if want and not token():
            error = error or f'{TOKEN_ENV} is not set in this container'
        return error


def desired():
    """Run the connector? On a connector-mode standby that is ACTIVE, or
    during a "Test takeover"."""
    from django.utils import timezone
    from ..models import HANodeConfig
    from .config import ACTIVE, STANDBY, role
    cfg = HANodeConfig.objects.filter(pk=1).values('state', 'failover_mode', 'connector_test_until').first() or {}
    if role() != STANDBY or cfg.get('failover_mode') != 'connector':
        return False
    test = cfg.get('connector_test_until')
    return cfg.get('state') == ACTIVE or bool(test and test > timezone.now())


def report(state):
    from django.utils import timezone
    from ..models import HANodeConfig
    HANodeConfig.load()
    HANodeConfig.objects.filter(pk=1).update(connector_state=json.loads(json.dumps(state, default=str)),
                                             connector_seen_at=timezone.now())


DB_DOWN_EXIT_S = 120


def run_forever():
    from django.db import close_old_connections
    runner = Runner()
    stopping = {'flag': False}

    def on_term(signum, frame):
        stopping['flag'] = True
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    last_report = 0.0
    last_want = None
    db_down_since = None
    while not stopping['flag']:
        want = False
        error = ''
        try:
            close_old_connections()
            want = desired()
            db_down_since = None
        except Exception as e:
            # Database unreachable: keep whatever is running; a standby that
            # lost its own database can't decide anything new.
            error = f'database: {e.__class__.__name__}'
            want = last_want if last_want is not None else False
            db_down_since = db_down_since or time.time()
            if time.time() - db_down_since > DB_DOWN_EXIT_S:
                # This container shares the web container's network
                # (network_mode: service:web). When web restarts, that network
                # is gone and nothing here can reach anything again; exiting
                # lets Docker's restart policy start it in the new one.
                logger.error('ha_connector: database unreachable for %ss; exiting so Docker restarts '
                             'this container in the web container\'s current network', DB_DOWN_EXIT_S)
                break
        try:
            error = runner.step(want) or error
        except Exception as e:
            logger.exception('ha_connector step failed')
            error = f'{e.__class__.__name__}: {e}'
        now = time.time()
        if want != last_want or now - last_report >= HEARTBEAT_S:
            try:
                report(runner.state(want, error))
                last_report = now
            except Exception:
                logger.warning('ha_connector: could not report state', exc_info=True)
        last_want = want
        time.sleep(POLL_S)
    runner.stop()
    for f in runner.forwarders.values():
        f.close()
    if not stopping['flag']:
        raise SystemExit(1)
