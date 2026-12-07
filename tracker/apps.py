import logging
import os
import sys

from django.apps import AppConfig

logger = logging.getLogger(__name__)


def _is_server_process(argv, modules):
    """Whether this process serves the app, as opposed to running a command.

    ready() also runs for migrate, collectstatic, shell and pytest. Schedulers
    started there can claim a backup or an email in a process that exits
    seconds later, leaving the job half done.
    """
    if 'pytest' in modules:
        return False
    program = argv[0] if argv else ''
    is_django_cli = (os.path.basename(program) in ('manage.py', 'django-admin')
                     or program.endswith(os.path.join('django', '__main__.py')))
    return not is_django_cli or argv[1:2] == ['runserver']


class TrackerConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'tracker'

    def ready(self):
        # Registers the system checks. First, before the guard below: they
        # matter most in `manage.py migrate`, which is not a server process.
        from . import checks  # noqa: F401
        if not _is_server_process(sys.argv, sys.modules):
            return
        # Only start the scheduler in the main process (avoid double-start with dev reloader)
        if os.environ.get('RUN_MAIN') == 'true' or not os.environ.get('RUN_MAIN'):
            # The HA loop runs on both HA roles, so it starts before the switch.
            try:
                from .ha.scheduler import start_ha_scheduler
                start_ha_scheduler()
            except Exception:
                logger.exception('Could not start the HA scheduler')
            # One switch for every scheduler below: ROAMLY_SCHEDULERS=off, or an
            # HA standby (their advisory locks live on each node's own DB, so
            # they could not stop a second node repeating the nightly jobs).
            from .ha.config import schedulers_enabled
            if not schedulers_enabled():
                return
            # Every worker: it only warms this process's release cache, which
            # is per worker when there is no Redis (LocMemCache).
            try:
                from .mobile_release_tasks import start_mobile_release_scheduler
                start_mobile_release_scheduler()
            except Exception:
                logger.exception('Could not start the mobile release refresher')
            # The rest in one worker only: see scheduler_leader.
            from .scheduler_leader import run_schedulers_once
            run_schedulers_once(start_schedulers)


# (module, starter) for every scheduler that runs in the leader process.
SCHEDULERS = [
    ('backup_tasks', 'start_backup_scheduler'),
    ('stats_tasks', 'start_stats_scheduler'),
    ('summary_email_tasks', 'start_summary_email_scheduler'),
    ('alert_tasks', 'start_alert_scheduler'),
    ('log_cleanup_tasks', 'start_log_cleanup_scheduler'),
    ('auto_download_tasks', 'start_auto_download_scheduler'),
    ('zepp_tasks', 'start_zepp_scheduler'),
    ('family_tasks', 'start_family_scheduler'),
    ('overlap_tasks', 'start_overlap_scheduler'),
    ('gapfill_tasks', 'start_gapfill_scheduler'),
    ('achievement_tasks', 'start_achievement_scheduler'),
    ('opensky', 'start_opensky_scheduler'),
    ('video_tasks', 'start_trip_video_scheduler'),
    ('trip_digest_tasks', 'start_trip_digest_scheduler'),
    ('year_ago_tasks', 'start_year_ago_scheduler'),
    ('journal_title_tasks', 'start_journal_title_scheduler'),
]


def start_schedulers():
    """Start every scheduler; one that fails to start is logged, not fatal.

    These used to sit in ``except Exception: pass``, so a scheduler that failed
    to import or start was simply never running, with nothing in any log.
    """
    import importlib
    for module, starter in SCHEDULERS:
        try:
            getattr(importlib.import_module(f'tracker.{module}'), starter)()
        except Exception:
            logger.exception('Could not start %s.%s', module, starter)
