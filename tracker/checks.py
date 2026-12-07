"""System checks for the deployed install (they run before `migrate` applies
anything, so the image's entrypoint stops with the message below).

Up to 0.x the example compose file bind-mounted ./tracker/migrations over
/app/tracker/migrations. 1.0 drops that mount; an install that keeps it runs
the image's code against whatever old migration files sit in that folder, so
`migrate` silently applies nothing new and the code then queries columns the
database does not have.
"""
import os

from django.core import checks

# The newest tracker migration this code ships. Bump it in the same commit
# as every new migration file; tests/test_checks.py fails until it matches.
EXPECTED_LATEST_MIGRATION = '0128_backupconfig_consecutive_failures'


def _migrations_dir():
    from django.apps import apps
    return os.path.join(apps.get_app_config('tracker').path, 'migrations')


@checks.register()
def check_migrations_folder(app_configs=None, folder=None, **kwargs):
    if app_configs is not None and not any(c.name == 'tracker' for c in app_configs):
        return []
    folder = folder or _migrations_dir()
    if os.path.isfile(os.path.join(folder, f'{EXPECTED_LATEST_MIGRATION}.py')):
        return []
    return [checks.Error(
        f'{folder} does not contain {EXPECTED_LATEST_MIGRATION}.py, the newest '
        'migration this version of Roamly ships. Something is mounted over the '
        "image's migrations folder (an old compose file's "
        '"./tracker/migrations:/app/tracker/migrations" volume), so migrate '
        'would apply none of the new migrations.',
        hint='Remove that volume from docker-compose.yml and start the container '
             'again. Before removing it, check that the folder holds no migration '
             'of your own: docs/upgrading.md, step 0, "Check for local migrations".',
        id='tracker.E001',
    )]
