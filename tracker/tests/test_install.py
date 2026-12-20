"""Install-time behaviour of the Docker image and the files that set it up.

None of this runs inside Docker here: the entrypoint is a POSIX shell script
(run under /bin/sh, which is dash in CI and in the image), the settings guard is
checked by importing settings in a fresh interpreter, and the gunicorn config is
plain Python.
"""
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parents[2]


def _repo_file(*parts):
    """A file from the repository, or skip when it is not there.

    .dockerignore keeps `.env.*` and `docker-compose.*.yml` out of the image, so
    a test run inside the container (TESTING.md) has no .env.example or
    docker-compose.standby.yml.
    """
    path = BASE_DIR.joinpath(*parts)
    if not path.exists():
        pytest.skip(f"{path.name} is not in the image's build context")
    return path.read_text()


def _clean_env(**extra):
    """The parent environment minus everything the code under test reads."""
    env = {k: v for k, v in os.environ.items()
           if k not in ('DATABASE_URL', 'ROAMLY_IN_CONTAINER', 'ROAMLY_SKIP_MIGRATE',
                        'DJANGO_SETTINGS_MODULE', 'WEB_WORKERS', 'WEB_THREADS')}
    env.update(extra)
    return env


# ── settings guard ──────────────────────────────────────────────────────────

def _import_settings(**env):
    return subprocess.run(
        [sys.executable, '-c', 'import roamly.settings'],
        cwd=BASE_DIR, env=_clean_env(SECRET_KEY='test-only', **env),
        capture_output=True, text=True, timeout=60,
    )


def test_settings_refuse_sqlite_inside_the_image():
    r = _import_settings(ROAMLY_IN_CONTAINER='1')
    assert r.returncode != 0
    assert 'ImproperlyConfigured' in r.stderr
    assert 'docs/upgrading.md' in r.stderr


def test_settings_accept_postgis_inside_the_image():
    r = _import_settings(ROAMLY_IN_CONTAINER='1',
                         DATABASE_URL='postgis://u:p@db:5432/roamly')
    assert r.returncode == 0, r.stderr


def test_settings_keep_sqlite_for_local_development():
    r = _import_settings()
    assert r.returncode == 0, r.stderr


# ── docker/entrypoint.sh ────────────────────────────────────────────────────

ENTRYPOINT = BASE_DIR / 'docker' / 'entrypoint.sh'
POSTGIS_URL = 'postgis://roamly:pw@db:5432/roamly'


def _fake_bin(tmp_path, fail_migrate=False):
    """A PATH directory whose `python` and `gunicorn` only log their arguments."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    log = tmp_path / 'calls.log'
    python = '#!/bin/sh\necho "python $*" >> "$CALLS"\n'
    if fail_migrate:
        python += 'case "$*" in *migrate*) exit 3 ;; esac\n'
    (bin_dir / 'python').write_text(python)
    (bin_dir / 'gunicorn').write_text('#!/bin/sh\necho "gunicorn $*" >> "$CALLS"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return bin_dir, log


def _run_entrypoint(tmp_path, *args, fail_migrate=False, **env):
    bin_dir, log = _fake_bin(tmp_path, fail_migrate)
    r = subprocess.run(
        ['/bin/sh', str(ENTRYPOINT), *args], cwd=tmp_path,
        env=_clean_env(PATH=f'{bin_dir}:/usr/bin:/bin', CALLS=str(log), **env),
        capture_output=True, text=True, timeout=30,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return r, calls


def test_entrypoint_refuses_to_start_without_a_database_url(tmp_path):
    r, calls = _run_entrypoint(tmp_path, 'gunicorn')
    assert r.returncode == 64
    assert 'docs/upgrading.md' in r.stderr
    assert calls == []


def test_entrypoint_refuses_a_sqlite_database_url(tmp_path):
    r, calls = _run_entrypoint(tmp_path, 'gunicorn', DATABASE_URL='sqlite:////app/db.sqlite3')
    assert r.returncode == 64
    assert calls == []


def test_entrypoint_migrates_and_collects_static_before_gunicorn(tmp_path):
    r, calls = _run_entrypoint(tmp_path, 'gunicorn', '--config', 'x.py', 'roamly.wsgi:application',
                               DATABASE_URL=POSTGIS_URL)
    assert r.returncode == 0, r.stderr
    manage = str(BASE_DIR / 'manage.py')
    assert calls == [
        f'python {manage} migrate --noinput',
        f'python {manage} collectstatic --noinput',
        'gunicorn --config x.py roamly.wsgi:application',
    ]


def test_entrypoint_does_not_start_gunicorn_when_migrate_fails(tmp_path):
    r, calls = _run_entrypoint(tmp_path, 'gunicorn', DATABASE_URL=POSTGIS_URL, fail_migrate=True)
    assert r.returncode == 3
    assert not any(c.startswith('gunicorn') for c in calls)


def test_entrypoint_skip_migrate(tmp_path):
    r, calls = _run_entrypoint(tmp_path, 'gunicorn', DATABASE_URL=POSTGIS_URL, ROAMLY_SKIP_MIGRATE='1')
    assert r.returncode == 0, r.stderr
    assert calls == ['gunicorn ']


def test_entrypoint_passes_other_commands_through_untouched(tmp_path):
    # An older compose file's `command: sh -c "migrate && ... && gunicorn"`
    # must keep working exactly as before, without a second migrate.
    r, calls = _run_entrypoint(tmp_path, 'sh', '-c', 'echo hi "$0"', 'there',
                               DATABASE_URL='postgres://u:p@db/roamly')
    assert r.returncode == 0, r.stderr
    assert r.stdout == 'hi there\n'
    assert calls == []


# ── docker/gunicorn.conf.py ─────────────────────────────────────────────────

def _gunicorn_conf(monkeypatch, **env):
    for name in ('WEB_WORKERS', 'WEB_THREADS'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return runpy.run_path(str(BASE_DIR / 'docker' / 'gunicorn.conf.py'))


def test_gunicorn_conf_matches_the_old_compose_command(monkeypatch):
    conf = _gunicorn_conf(monkeypatch)
    assert conf['bind'] == '0.0.0.0:8000'
    assert conf['worker_class'] == 'gthread'
    assert (conf['workers'], conf['threads']) == (3, 8)
    assert (conf['timeout'], conf['graceful_timeout']) == (120, 30)
    assert (conf['max_requests'], conf['max_requests_jitter']) == (10000, 500)
    assert conf['preload_app'] is False


def test_gunicorn_conf_reads_the_worker_counts(monkeypatch):
    conf = _gunicorn_conf(monkeypatch, WEB_WORKERS='1', WEB_THREADS=' 4 ')
    assert (conf['workers'], conf['threads']) == (1, 4)


def test_gunicorn_conf_rejects_a_bad_worker_count(monkeypatch):
    with pytest.raises(SystemExit, match='WEB_WORKERS'):
        _gunicorn_conf(monkeypatch, WEB_WORKERS='three')
    with pytest.raises(SystemExit, match='WEB_THREADS'):
        _gunicorn_conf(monkeypatch, WEB_THREADS='0')


def test_host_lists_ignore_spaces_and_empty_items():
    r = subprocess.run(
        [sys.executable, '-c',
         'import roamly.settings as s; print(s.ALLOWED_HOSTS); print(s.CSRF_TRUSTED_ORIGINS)'],
        cwd=BASE_DIR, capture_output=True, text=True, timeout=60,
        env=_clean_env(SECRET_KEY='test-only',
                       ALLOWED_HOSTS='example.com, www.example.com ,',
                       CSRF_TRUSTED_ORIGINS=' https://example.com,https://www.example.com'),
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [
        "['example.com', 'www.example.com']",
        "['https://example.com', 'https://www.example.com']",
    ]


# ── docker-compose.yml.example ──────────────────────────────────────────────
# The file the README tells people to download into an empty folder. No YAML
# parser in the dependencies, so these read it as text, by service block.

def _example():
    return _repo_file('docker-compose.yml.example')


def _service(text, name):
    block = text.split(f'\n  {name}:\n', 1)[1]
    return re.split(r'\n  [a-z]+:\n', block, maxsplit=1)[0]


def _settings(block):
    """The block's lines with comments dropped."""
    return [line for line in block.splitlines() if not line.strip().startswith('#')]


def test_example_runs_the_published_image_without_a_command():
    web = '\n'.join(_settings(_service(_example(), 'web')))
    assert 'image: waxn/roamly:${ROAMLY_VERSION:-' in web
    # The entrypoint migrates; a `command:` would only duplicate or skip it.
    assert 'command:' not in web
    # Host-specific build and DNS settings belong in an override file.
    assert 'build:' not in web and 'dns:' not in web


def test_example_does_not_mount_over_the_images_code():
    # An empty host folder mounted onto tracker/migrations hides the image's
    # own migrations, and migrate then creates no tables.
    text = '\n'.join(_settings(_example()))
    assert 'tracker/migrations' not in text
    assert ':/app/tracker' not in text
    assert './media:/app/media' in text


def test_example_publishes_the_app_on_loopback_by_default():
    web = _service(_example(), 'web')
    ports = re.findall(r'^\s+- "(.*:8000)"$', web, re.M)
    assert ports == ['${ROAMLY_BIND:-127.0.0.1}:${ROAMLY_PORT:-8001}:8000']
    db = _service(_example(), 'db')
    assert re.findall(r'^\s+- "(.*:5432)"$', db, re.M) == ['127.0.0.1:5433:5432']


def test_example_waits_for_a_healthy_database():
    web = _service(_example(), 'web')
    assert re.search(r'db:\n(\s+#.*\n)*\s+condition: service_healthy', web)


def test_example_needs_only_the_secret_key_and_database_password():
    # Every ${VAR} without a default (bare, or :? required) must be one the
    # quick start writes into .env.
    text = '\n'.join(_settings(_example()))
    required = set(re.findall(r'\$\{([A-Z_]+)(?:\}|:\?)', text))
    assert required == {'POSTGRES_PASSWORD', 'SECRET_KEY'}
    assert 'DATABASE_URL=${DATABASE_URL:-postgis://roamly:${POSTGRES_PASSWORD}@db:5432/roamly}' in text


def test_example_passes_the_new_container_settings_through():
    # The environment list names every variable; one set only in .env never
    # reaches the container.
    web = _service(_example(), 'web')
    for name in ('WEB_WORKERS', 'WEB_THREADS', 'ROAMLY_SKIP_MIGRATE'):
        assert f'- {name}=${{{name}:-' in web, name


def test_standby_override_starts_gunicorn_small_and_still_migrates():
    standby = _repo_file('docker-compose.standby.yml')
    web = _service(standby, 'web')
    # A gunicorn command: it replaces a base file's own `command:` (3 x 8), and
    # the entrypoint migrates before any command that starts with gunicorn.
    assert 'command: ["gunicorn", "--config", "/app/docker/gunicorn.conf.py"' in web
    assert '- WEB_WORKERS=1' in web and '- WEB_THREADS=4' in web
    assert '- ROAMLY_HA_ROLE=standby' in web


def test_only_the_connector_container_sees_the_main_tunnel_token():
    standby = _repo_file('docker-compose.standby.yml')
    services = re.split(r'\n  ([a-z][a-z-]*):\n', standby.split('\nservices:\n', 1)[1])
    blocks = dict(zip(services[1::2], services[2::2]))
    assert {'web', 'ha-connector', 'tunnel'} <= set(blocks)
    holders = {name for name, block in blocks.items() if 'ROAMLY_MAIN_TUNNEL_TOKEN' in block}
    assert holders == {'ha-connector'}
    conn = blocks['ha-connector']
    assert 'network_mode: "service:web"' in conn and 'profiles: ["connector"]' in conn
    assert 'command: ["python", "manage.py", "ha_connector"]' in conn
    assert 'profiles: ["tunnel"]' in blocks['tunnel']
    # The sidecars run web's image: the same tag and default as the example,
    # and no required variable (Compose reads profile-gated services too).
    default = re.search(r'image: waxn/roamly:\$\{ROAMLY_VERSION:-([0-9.]+)\}', _example()).group(1)
    for name in ('ha-connector', 'tunnel'):
        assert f'image: waxn/roamly:${{ROAMLY_VERSION:-{default}}}' in blocks[name], name
    assert 'ROAMLY_VERSION:?' not in standby


def test_the_image_carries_the_standby_override_for_pairing():
    ignore = _repo_file('.dockerignore')
    assert '!docker-compose.standby.yml' in ignore
    assert ignore.index('docker-compose.*.yml') < ignore.index('!docker-compose.standby.yml')


def test_every_env_example_setting_reaches_the_container():
    # The compose file lists the container's variables one by one, so a
    # variable documented in .env.example but missing there silently does
    # nothing.
    env_example = _repo_file('.env.example')
    names = set(re.findall(r'^#? ?([A-Z][A-Z0-9_]+)=', env_example, re.M))
    compose = _example()
    missing = {n for n in names if f'${{{n}' not in compose and f'- {n}=' not in compose}
    assert not missing


def test_env_example_offers_no_database_option_that_cannot_work():
    env_example = _repo_file('.env.example')
    assert 'supabase' not in env_example.lower()
    assert '--profile' not in env_example
    # Derived from POSTGRES_PASSWORD unless the operator really means another server.
    assert not re.search(r'^DATABASE_URL=', env_example, re.M)


# ── install instructions ────────────────────────────────────────────────────

EXAMPLE_URL = 'https://raw.githubusercontent.com/waxn/roamly/main/docker-compose.yml.example'


def test_readme_quick_start_downloads_the_example_into_an_empty_folder():
    readme = _repo_file('README.md')
    assert f'curl -fsSL {EXAMPLE_URL} -o docker-compose.yml' in readme
    assert 'migrations:/app' not in readme
    assert '</content>' not in readme
    assert 'perfect for trying it out' not in readme
    # The stack versions it names are the ones the example runs.
    example = _example()
    assert 'image: postgis/postgis:16-3.5' in example and 'PostGIS 3.5' in readme
    assert 'image: redis:8.10-alpine' in example and 'Redis 8.10' in readme


@pytest.mark.django_db
def test_docs_page_install_matches_the_example(client):
    page = client.get('/docs/').content.decode()
    assert f'curl -fsSL {EXAMPLE_URL} -o docker-compose.yml' in page
    assert 'tracker/migrations' not in page
    assert 'redis:7' not in page and '16-3.4' not in page
    assert 'curl -O' not in page
    assert 'pg_dump' in page and 'exec db pg_dump' not in page   # always with -T


def test_upgrade_guide_covers_every_step_the_install_changes_need():
    guide = _repo_file('docs', 'upgrading.md')
    for heading in ('## 0. Before you pull anything', '## 1. Back up',
                    '## 2. SQLite in Docker', '## 3. Installs that run the published image',
                    '## 4. Installs built from a source checkout',
                    '## 5. A live server with a backup server', '## 6. Verify', '## 7. Roll back'):
        assert heading in guide, heading
    assert 'git status --porcelain tracker/migrations' in guide
    assert 'exec -T db pg_dump' in guide and 'exec db pg_dump' not in guide
    # The entrypoint's error message sends people here.
    assert 'docs/upgrading.md' in (BASE_DIR / 'docker' / 'entrypoint.sh').read_text()
