"""One-command backup-server setup: the main server's side of pairing.

An admin on the main server fills in a short form (Admin Panel -> Backup
server). The main server then builds a *bundle*: every setting the backup
needs, secrets included (HA_SYNC_SECRET, SECRET_KEY, the SMTP login so the
backup can email alerts on its own, the tunnel tokens or the Cloudflare DNS
token), plus both compose files from this exact version. It seals the bundle
with a key derived from a fresh random pairing code (AES-GCM, crypto.py),
stores only the sealed bundle and a lookup id derived from the code, and
shows the admin one command with the code in it:

    curl -fsSL https://primary.example.com/ha/setup.sh | sudo bash -s -- https://primary.example.com <code>

On the VPS the script asks the main server for the sealed bundle by lookup id
and opens it with the code (pairclient.py). So:

* the code never reaches the main server's database or logs, and the database
  alone can't open the bundle;
* whatever sits on the path (Cloudflare, a proxy) sees only the lookup id and
  ciphertext;
* the bundle can be fetched once, within 30 minutes; then it is deleted. A
  shell history that keeps the command afterwards holds a dead code.
"""

import base64
import json
import logging
import os
import secrets
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone

from . import config, crypto

logger = logging.getLogger(__name__)

TTL = timedelta(minutes=30)
MIN_SECRET_LEN = 32

# Copied from the main server so the backup behaves the same. Never the
# database URL, ports or anything machine-specific.
_COPY_ENV = (
    'SECRET_KEY', 'HA_SYNC_SECRET',
    'EMAIL_HOST', 'EMAIL_PORT', 'EMAIL_HOST_USER', 'EMAIL_HOST_PASSWORD', 'EMAIL_USE_TLS',
    'EMAIL_USE_SSL', 'DEFAULT_FROM_EMAIL', 'EMAIL_TIMEOUT',
    'TRUSTED_PROXY_COUNT', 'HSTS_SECONDS', 'HSTS_INCLUDE_SUBDOMAINS', 'HSTS_PRELOAD', 'SSL_REDIRECT',
    'CSP_ENFORCE', 'CSP_EXTRA_HOSTS', 'ROAMLY_HOSTED', 'LEGAL_OPERATOR_NAME', 'LEGAL_GOVERNING_LAW',
    'MOBILE_UPDATE_REPO',
)
_DNS_ENV = ('CLOUDFLARE_API_TOKEN', 'CLOUDFLARE_ZONE_ID', 'CLOUDFLARE_RECORD_ID')


class PairingError(Exception):
    pass


_SUGGESTED_KEY = 'ha_suggested_secret'


def suggested_secret(session):
    """A secret for the admin to paste into .env, kept in their session: the
    page polls, and a number that changed under them every ten seconds looked
    like the setup was not working."""
    if not session.get(_SUGGESTED_KEY):
        session[_SUGGESTED_KEY] = secrets.token_hex(32)
    return session[_SUGGESTED_KEY]


def _env_state(name):
    """'absent' when the container was never given the variable, 'empty' when it
    was given a blank one. The two need different fixes: our compose files pass
    ``NAME=${NAME:-}``, so a value missing from .env arrives blank, while a
    compose file from before the setting existed doesn't pass it at all and
    editing .env alone can never help."""
    if name not in os.environ:
        return 'absent'
    return 'set' if os.environ[name].strip() else 'empty'


def env_check():
    """What this server received of the two settings a main server needs:
    ``role`` is ok, absent, empty or wrong; ``secret`` is ok, absent, empty or
    short. Never includes the secret itself."""
    role, secret = _env_state('ROAMLY_HA_ROLE'), _env_state('HA_SYNC_SECRET')
    if role == 'set':
        role = 'ok' if config.role() == config.PRIMARY else 'wrong'
    if secret == 'set':
        secret = 'ok' if len(config.sync_secret()) >= MIN_SECRET_LEN else 'short'
    return {'role': role, 'secret': secret}


def secret_problem():
    """Why this node can't pair yet, or ''."""
    if config.role() != config.PRIMARY:
        return 'This server is not set up as the main server: add ROAMLY_HA_ROLE=primary to its .env.'
    s = config.sync_secret()
    if not s:
        return 'HA_SYNC_SECRET is not set in this server\'s .env.'
    if len(s) < MIN_SECRET_LEN:
        return f'HA_SYNC_SECRET is too short ({len(s)} characters); use at least {MIN_SECRET_LEN} (openssl rand -hex 32).'
    return ''


def _origin(url, field):
    url = (url or '').strip().rstrip('/')
    u = urlsplit(url)
    if u.scheme not in ('http', 'https') or not u.hostname or u.path not in ('', '/') or u.query:
        raise PairingError(f'{field} must be an address like https://name.example.com')
    return f"{u.scheme}://{u.netloc}"


def _host_allowed(host):
    from django.http.request import validate_host
    return validate_host(host, settings.ALLOWED_HOSTS)


def _compose_files():
    base = Path(settings.BASE_DIR)
    out = {}
    for src, dst in (('docker-compose.yml.example', 'docker-compose.yml'),
                     ('docker-compose.standby.yml', 'docker-compose.standby.yml')):
        p = base / src
        if not p.is_file():
            raise PairingError(f'{src} is missing from this installation')
        out[dst] = p.read_text()
    return out


def build_bundle(form):
    """The backup's whole configuration, from the admin's form and this
    server's own environment. Raises PairingError on a bad form."""
    from roamly import __version__
    problem = secret_problem()
    if problem:
        raise PairingError(problem)
    mode = form.get('mode') or config.CONNECTOR
    if mode not in (config.CONNECTOR, config.DNS):
        raise PairingError('Unknown failover method')
    public = _origin(form.get('public_url') or settings.SITE_URL, 'Your site\'s address')
    main = _origin(form.get('main_url'), 'The main server\'s own address')
    backup = _origin(form.get('backup_url'), 'The backup server\'s address')
    hosts = {k: urlsplit(v).hostname for k, v in (('public', public), ('main', main), ('backup', backup))}
    if hosts['backup'] in (hosts['public'], hosts['main']):
        raise PairingError('The backup server needs a hostname of its own (e.g. backup.example.com).')
    # In DNS mode the public name points at the backup after a takeover, so the
    # backup must check the main server under another name. A connector rides
    # the main tunnel itself, so there the public name works as well as any.
    if mode == config.DNS and hosts['main'] == hosts['public']:
        raise PairingError('With the DNS method, the main server needs a hostname of its own '
                           '(e.g. primary.example.com) on its tunnel.')
    main_token = (form.get('main_tunnel_token') or '').strip()
    backup_token = (form.get('backup_tunnel_token') or '').strip()
    if mode == config.CONNECTOR and not main_token:
        raise PairingError('Fill in this server\'s tunnel token (the main tunnel\'s token, starting with eyJ).')
    for name, tok in (('main tunnel token', main_token), ('backup tunnel token', backup_token)):
        if tok and (len(tok) < 40 or not all(c.isalnum() or c in '-_=+/.' for c in tok)):
            raise PairingError(f'The {name} does not look like a Cloudflare tunnel token '
                               '(the long string after --token in the dashboard\'s install command).')
    warnings = []
    if not _host_allowed(urlsplit(main).hostname):
        warnings.append(f"{urlsplit(main).hostname} is not in this server's ALLOWED_HOSTS: add it, "
                        "or the backup server's requests are refused.")
    if not getattr(settings, 'EMAIL_ENABLED', False):
        warnings.append('Email is not set up on this server (EMAIL_HOST), so neither server can send '
                        'alert emails.')

    env = {k: os.environ.get(k, '') for k in _COPY_ENV if os.environ.get(k, '') != ''}
    if mode == config.DNS:
        missing = [k for k in _DNS_ENV if not os.environ.get(k)]
        if missing:
            raise PairingError('The DNS method needs these in this server\'s .env first (and listed in its '
                               'docker-compose.yml): ' + ', '.join(missing))
        env.update({k: os.environ[k] for k in _DNS_ENV})
    pub_host, backup_host, main_host = (urlsplit(x).hostname for x in (public, backup, main))
    env.update({
        'ROAMLY_HA_ROLE': config.STANDBY,
        'ROAMLY_VERSION': __version__,
        'SITE_URL': public,
        # The backup answers for the public name during an outage, for its own
        # name always, and (connector mode) for the main server's name too,
        # which rides the same tunnel.
        'ALLOWED_HOSTS': ','.join(dict.fromkeys([pub_host, backup_host, main_host, 'localhost', '127.0.0.1'])),
        'CSRF_TRUSTED_ORIGINS': ','.join(dict.fromkeys([public, backup, main])),
        'COMPOSE_FILE': 'docker-compose.yml:docker-compose.standby.yml',
        'COMPOSE_PROFILES': ','.join(p for p, on in (('connector', mode == config.CONNECTOR),
                                                     ('tunnel', bool(backup_token))) if on),
    })
    if main_token:
        env['ROAMLY_MAIN_TUNNEL_TOKEN'] = main_token
    if backup_token:
        env['ROAMLY_BACKUP_TUNNEL_TOKEN'] = backup_token

    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    node = {
        'peer_url': main,
        'primary_check_url': '',
        'failover_mode': mode,
        'primary_tunnel_target': cfg.primary_tunnel_target,
        'standby_tunnel_target': (form.get('standby_tunnel_target') or cfg.standby_tunnel_target or '').strip(),
        'auto_failover': True,
        'failover_checks': cfg.failover_checks or 5,
        'media_sync': True,
    }
    bundle = {
        'format': 1,
        'version': __version__,
        'created_at': timezone.now().isoformat(),
        'env': env,
        'node': node,
        'files': _compose_files(),
        'main_url': main,
        'backup_url': backup,
    }
    return bundle, backup, mode, warnings


def create(form, by=''):
    """Open a pairing: seal the bundle under a fresh code and keep it for
    TTL. Returns (code, warnings). Replaces any earlier open pairing."""
    from ..models import HANodeConfig
    bundle, backup, mode, warnings = build_bundle(form)
    code = secrets.token_urlsafe(24)
    lookup, _ = crypto.pairing_keys(code)
    blob = crypto.seal_bundle(code, json.dumps(bundle).encode())
    cfg = HANodeConfig.load()
    if cfg.peer_url and cfg.peer_url.rstrip('/') != backup:
        warnings.append(f"This server is paired with {cfg.peer_url} now. Once this command is used, it "
                        f"follows {backup} instead; turn the old backup server off.")
    # This node's own peer and method change only when the backup collects
    # its settings (redeem): a cancelled or expired command changes nothing.
    HANodeConfig.objects.filter(pk=1).update(
        pairing={'lookup': lookup, 'blob': base64.b64encode(blob).decode(),
                 'expires': (timezone.now() + TTL).isoformat(), 'by': by,
                 'peer_url': backup, 'mode': mode})
    from .health import log_event
    log_event(f"Backup-server setup command created{f' by {by}' if by else ''}; valid 30 minutes")
    return code, warnings


def cancel():
    from ..models import HANodeConfig
    HANodeConfig.objects.filter(pk=1).update(pairing={})


def status():
    from ..models import HANodeConfig
    from django.utils.dateparse import parse_datetime
    p = HANodeConfig.load().pairing or {}
    exp = parse_datetime(p['expires']) if p.get('expires') else None
    if not exp or exp < timezone.now():
        return None
    return {'expires': exp.isoformat(), 'by': p.get('by', '')}


def redeem(lookup, ip=''):
    """Hand out the sealed bundle once. Returns the blob (bytes) or None."""
    from django.db import transaction
    from django.utils.dateparse import parse_datetime
    from ..models import HANodeConfig
    from . import alerts
    from .health import log_event
    HANodeConfig.load()
    with transaction.atomic():
        cfg = HANodeConfig.objects.select_for_update().get(pk=1)
        p = cfg.pairing or {}
        exp = parse_datetime(p['expires']) if p.get('expires') else None
        if not p.get('lookup') or not exp:
            return None
        if exp < timezone.now():
            HANodeConfig.objects.filter(pk=1).update(pairing={})
            return None
        if not crypto.same(p['lookup'], lookup or ''):
            return None
        changes = {'pairing': {}}
        if p.get('peer_url'):
            changes['peer_url'] = p['peer_url']
        if p.get('mode'):
            changes['failover_mode'] = p['mode']
        HANodeConfig.objects.filter(pk=1).update(**changes)
    log_event(f"Backup-server setup: the settings were collected (from {ip or 'unknown address'})")
    alerts.event('A backup server collected its settings',
                 f"The one-time setup command was used just now (request from {ip or 'an unknown address'}). "
                 "If that wasn't you setting up your backup server, change HA_SYNC_SECRET, SECRET_KEY, "
                 "your email password and the tunnel tokens right away.", key='paired',
                 cooldown=timedelta(0))
    return base64.b64decode(p['blob'])


def setup_script(main_url):
    """scripts/setup-backup-server.sh with this server's version and address in."""
    from roamly import __version__
    text = (Path(settings.BASE_DIR) / 'scripts' / 'setup-backup-server.sh').read_text()
    return text.replace('__ROAMLY_VERSION__', __version__).replace('__MAIN_URL__', main_url)
