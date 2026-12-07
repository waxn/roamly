"""The stale-migrations-mount check (tracker.checks)."""
import pytest
from django.core.management import call_command
from django.db.migrations.loader import MigrationLoader

from tracker import checks


def test_expected_latest_migration_is_the_newest_one():
    """Bump checks.EXPECTED_LATEST_MIGRATION with every new migration."""
    loader = MigrationLoader(None, ignore_no_migrations=True)
    assert loader.graph.leaf_nodes('tracker') == [('tracker', checks.EXPECTED_LATEST_MIGRATION)]


def test_the_shipped_folder_passes():
    assert checks.check_migrations_folder() == []
    call_command('check')   # registered, and raises SystemCheckError on an Error


def test_a_folder_without_the_newest_migration_is_an_error(tmp_path):
    (tmp_path / '__init__.py').write_text('')
    (tmp_path / '0001_initial.py').write_text('')
    errors = checks.check_migrations_folder(folder=str(tmp_path))
    assert [e.id for e in errors] == ['tracker.E001']
    assert 'docs/upgrading.md' in errors[0].hint
    (tmp_path / f'{checks.EXPECTED_LATEST_MIGRATION}.py').write_text('')
    assert checks.check_migrations_folder(folder=str(tmp_path)) == []


@pytest.mark.django_db
def test_a_stale_folder_stops_migrate(monkeypatch, tmp_path):
    from django.core.management.base import SystemCheckError
    monkeypatch.setattr(checks, '_migrations_dir', lambda: str(tmp_path))
    with pytest.raises(SystemCheckError, match='tracker.E001'):
        call_command('check')
    # What the entrypoint runs. skip_checks=False is the command line's
    # default (call_command's is True).
    with pytest.raises(SystemCheckError, match='tracker.E001'):
        call_command('migrate', '--noinput', skip_checks=False)
