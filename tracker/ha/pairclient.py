"""Collect a backup server's settings from the main server (pairing.py).

Run by scripts/setup-backup-server.sh on the new VPS, inside the Roamly image
but before any Roamly configuration exists, so it uses neither Django nor any
other Roamly module except crypto.py (imported from its own folder):

    ROAMLY_PAIR_CODE=<code> python /app/tracker/ha/pairclient.py https://primary.example.com /out

The code comes from the environment, not argv, so ``ps`` never shows it. It
asks the main server for the sealed bundle by the code's lookup id, opens it
with the code, and writes into /out (the install folder, mounted):

    .env                         every setting, mode 600; an existing
                                 POSTGRES_PASSWORD is kept (the database
                                 folder was created with it)
    docker-compose.yml           the main server's example compose file
    docker-compose.standby.yml   the backup override
    data/ha/node.json            this node's HA settings, applied by
                                 `manage.py ha_standby_init`
"""

import json
import os
import secrets
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crypto  # noqa: E402  (this folder, not the package: no Django here)


def _fail(msg, code=1):
    print(f"pairing: {msg}", file=sys.stderr)
    sys.exit(code)


def fetch(main_url, code):
    lookup, _ = crypto.pairing_keys(code)
    req = urllib.request.Request(
        main_url.rstrip('/') + '/api/ha/pair/',
        data=json.dumps({'id': lookup}).encode(),
        headers={'Content-Type': 'application/json', 'User-Agent': 'roamly-backup-setup'},
        method='POST')
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            _fail('the main server has no setup waiting for this code. It is valid for 30 minutes '
                  'and works once: create a new command in Admin panel -> Backup server.')
        if e.code == 429:
            _fail('too many attempts; wait an hour or create a new command.')
        _fail(f'the main server answered HTTP {e.code}.')
    except (urllib.error.URLError, OSError, ValueError) as e:
        _fail(f'could not reach {main_url}: {e}')
    import base64
    try:
        return json.loads(crypto.open_bundle(code, base64.b64decode(body['blob'])))
    except (crypto.DecryptError, KeyError, ValueError) as e:
        _fail(f'the settings could not be opened: {e}')


def _read_env(path):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


_PLAIN = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.,:/@+=%')


def _env_line(k, v):
    """One .env line. Compose interpolates ``$`` in unquoted and double-quoted
    values, so anything beyond plain characters is single-quoted (literal)."""
    v = str(v)
    if any(c in v for c in '\n\r'):
        _fail(f'refusing a multi-line value for {k}')
    if all(c in _PLAIN for c in v):
        return f"{k}={v}"
    if "'" in v:
        _fail(f"{k} contains a single quote, which a .env file can't hold together with other "
              "special characters; change it on the main server first")
    return f"{k}='{v}'"


def write(out_dir, bundle):
    if bundle.get('format') != 1:
        _fail('this setup script is older than the main server; download it again')
    env_path = os.path.join(out_dir, '.env')
    old = _read_env(env_path)
    env = dict(bundle['env'])
    env['POSTGRES_PASSWORD'] = old.get('POSTGRES_PASSWORD') or secrets.token_hex(24)
    env.setdefault('ROAMLY_BIND', '127.0.0.1')
    lines = ['# Roamly backup server. Written by the setup command from the main server;',
             '# re-running the setup command rewrites it. Keep it private (mode 600).']
    lines += [_env_line(k, v) for k, v in sorted(env.items())]
    tmp = env_path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    os.replace(tmp, env_path)
    os.chmod(env_path, 0o600)
    for name, text in bundle['files'].items():
        if name not in ('docker-compose.yml', 'docker-compose.standby.yml'):
            continue
        with open(os.path.join(out_dir, name), 'w') as f:
            f.write(text)
    ha_dir = os.path.join(out_dir, 'data', 'ha')
    os.makedirs(ha_dir, exist_ok=True)
    with open(os.path.join(ha_dir, 'node.json'), 'w') as f:
        json.dump(bundle['node'], f, indent=2)
    return env


def main(argv):
    if len(argv) != 3:
        _fail('usage: ROAMLY_PAIR_CODE=<code> pairclient.py <main-server-url> <out-dir>', 64)
    code = (os.environ.get('ROAMLY_PAIR_CODE') or '').strip()
    if not code:
        _fail('ROAMLY_PAIR_CODE is not set', 64)
    bundle = fetch(argv[1], code)
    env = write(argv[2], bundle)
    print(json.dumps({'version': bundle['version'], 'mode': bundle['node']['failover_mode'],
                      'backup_url': bundle.get('backup_url'), 'main_url': bundle.get('main_url'),
                      'profiles': env.get('COMPOSE_PROFILES', ''),
                      'email': bool(env.get('EMAIL_HOST'))}))


if __name__ == '__main__':
    main(sys.argv)
