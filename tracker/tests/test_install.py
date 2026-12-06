"""Install-time behaviour of the Docker image and the files that set it up.

None of this runs inside Docker here: the entrypoint is a POSIX shell script
(run under /bin/sh, which is dash in CI and in the image), the settings guard is
checked by importing settings in a fresh interpreter, and the gunicorn config is
plain Python.
"""
import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]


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
