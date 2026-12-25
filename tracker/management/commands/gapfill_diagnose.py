"""Say why missed fixes on an account are or are not being filled in.

    python manage.py gapfill_diagnose linus             # the last 7 days
    python manage.py gapfill_diagnose linus --days 30

Read-only: runs the hourly pass's own steps (``gapfill_tasks.device_rows`` and
``fill_window``) over the window, writes nothing, and prints what became of each
gap of ``GAP_MIN_S``–``GAP_MAX_S`` seconds, with a few example times per outcome.
Snapping may call the account's road provider, like viewing the map does.
"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Max
from django.utils import timezone

from tracker import gapfill_tasks
from tracker.models import Device, Location, UserProfile


class Command(BaseCommand):
    help = "Show why missed GPS fixes on an account are or are not being filled in (read-only)."

    def add_arguments(self, parser):
        parser.add_argument('username')
        parser.add_argument('--days', type=int, default=7, help='How far back to look (default 7)')

    def handle(self, *args, **opts):
        user = User.objects.filter(username=opts['username']).first()
        if not user:
            raise CommandError(f"No user '{opts['username']}'")
        profile = UserProfile.objects.filter(user=user).first()
        if profile is None:
            raise CommandError('That account has no profile yet')
        out = self.stdout.write

        out(f"fill_missed_fixes:   {getattr(profile, 'fill_missed_fixes', 'n/a')}")
        out(f"snap_to_roads:       {profile.snap_to_roads}")
        out(f"road provider:       {profile.road_provider_resolved or '(none usable)'}")
        devices = list(Device.objects.filter(user=user))
        hi = Location.objects.filter(device__in=devices).aggregate(m=Max('id'))['m']
        cursor = profile.gapfill_scan_last_id
        if cursor is None:
            out("scan cursor:         never scanned")
        else:
            at = (Location.objects.filter(device__in=devices, id__lte=cursor)
                  .order_by('-id').values_list('timestamp', flat=True).first())
            out(f"scan cursor:         id {cursor} of {hi} (scanned up to a fix from {at})")

        end = timezone.now()
        start = end - timedelta(days=opts['days'])
        reasons = gapfill_tasks.Reasons()
        would_add = dropped = 0
        for dev in devices:
            rows, d = gapfill_tasks.device_rows(dev.id, start, end)
            dropped += d
            if len(rows) < 2:
                continue
            existing = gapfill_tasks.existing_fill_times(dev.id, start, end)
            if profile.road_provider_resolved:
                would_add += len(gapfill_tasks.fill_window(profile, rows, existing, reasons))
            else:
                gapfill_tasks.find_candidates(rows, reasons)

        out('')
        out(f"Last {opts['days']} days: {dropped} fix(es) left out as suspect or over "
            f"{gapfill_tasks.MAX_ACCURACY_M} m accuracy.")
        if not profile.road_provider_resolved:
            out("No usable road provider, so no gap gets past the road check.")
        if not reasons.counts:
            out(f"No gaps of {gapfill_tasks.GAP_MIN_S}-{gapfill_tasks.GAP_MAX_S} s found.")
            return
        out(f"Gaps of {gapfill_tasks.GAP_MIN_S}-{gapfill_tasks.GAP_MAX_S} s, by outcome:")
        for key, n in sorted(reasons.counts.items(), key=lambda kv: -kv[1]):
            out(f"  {n:6d}  {key}")
            for a, b in reasons.samples[key]:
                out(f"            e.g. {timezone.localtime(a):%Y-%m-%d %H:%M:%S} -> "
                    f"{timezone.localtime(b):%H:%M:%S}")
        out(f"Points a pass would add now (not counting gaps already filled): {would_add}")
