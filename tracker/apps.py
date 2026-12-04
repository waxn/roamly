import os
import sys

from django.apps import AppConfig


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
        if not _is_server_process(sys.argv, sys.modules):
            return
        # Only start the scheduler in the main process (avoid double-start with dev reloader)
        if os.environ.get('RUN_MAIN') == 'true' or not os.environ.get('RUN_MAIN'):
            # The HA loop runs on both HA roles, so it starts before the switch.
            try:
                from .ha.scheduler import start_ha_scheduler
                start_ha_scheduler()
            except Exception:
                pass
            # One switch for every scheduler below: ROAMLY_SCHEDULERS=off, or an
            # HA standby (their advisory locks live on each node's own DB, so
            # they could not stop a second node repeating the nightly jobs).
            from .ha.config import schedulers_enabled
            if not schedulers_enabled():
                return
            try:
                from .backup_tasks import start_backup_scheduler
                start_backup_scheduler()
            except Exception:
                pass
            try:
                from .stats_tasks import start_stats_scheduler
                start_stats_scheduler()
            except Exception:
                pass
            try:
                from .mobile_release_tasks import start_mobile_release_scheduler
                start_mobile_release_scheduler()
            except Exception:
                pass
            try:
                from .summary_email_tasks import start_summary_email_scheduler
                start_summary_email_scheduler()
            except Exception:
                pass
            try:
                from .alert_tasks import start_alert_scheduler
                start_alert_scheduler()
            except Exception:
                pass
            try:
                from .log_cleanup_tasks import start_log_cleanup_scheduler
                start_log_cleanup_scheduler()
            except Exception:
                pass
            try:
                from .auto_download_tasks import start_auto_download_scheduler
                start_auto_download_scheduler()
            except Exception:
                pass
            try:
                from .zepp_tasks import start_zepp_scheduler
                start_zepp_scheduler()
            except Exception:
                pass
            try:
                from .family_tasks import start_family_scheduler
                start_family_scheduler()
            except Exception:
                pass
            try:
                from .overlap_tasks import start_overlap_scheduler
                start_overlap_scheduler()
            except Exception:
                pass
            try:
                from .gapfill_tasks import start_gapfill_scheduler
                start_gapfill_scheduler()
            except Exception:
                pass
            try:
                from .achievement_tasks import start_achievement_scheduler
                start_achievement_scheduler()
            except Exception:
                pass
            try:
                from .opensky import start_opensky_scheduler
                start_opensky_scheduler()
            except Exception:
                pass
            try:
                from .video_tasks import start_trip_video_scheduler
                start_trip_video_scheduler()
            except Exception:
                pass
            try:
                from .trip_digest_tasks import start_trip_digest_scheduler
                start_trip_digest_scheduler()
            except Exception:
                pass
            try:
                from .year_ago_tasks import start_year_ago_scheduler
                start_year_ago_scheduler()
            except Exception:
                pass
            try:
                from .journal_title_tasks import start_journal_title_scheduler
                start_journal_title_scheduler()
            except Exception:
                pass
