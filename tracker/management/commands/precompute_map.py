"""Build or refresh the all-time map precompute (heatmap cells + month track chunks).

    python manage.py precompute_map                # every account, incremental where possible
    python manage.py precompute_map --user linus   # one account
    python manage.py precompute_map --full         # rebuild from scratch

The nightly stats run already does this per account; run it once after
deploying so the first wide-range map view doesn't wait for the night. See
``tracker/map_precompute.py``. PostgreSQL only (a no-op on SQLite).
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from tracker import map_precompute


class Command(BaseCommand):
    help = "Build or refresh the all-time map precompute (heatmap cells and track chunks)."

    def add_arguments(self, parser):
        parser.add_argument('--user', help='Only this username')
        parser.add_argument('--full', action='store_true', help='Rebuild from scratch')

    def handle(self, *args, **opts):
        if not map_precompute.enabled():
            raise CommandError('The map precompute needs PostgreSQL.')
        if opts['user']:
            try:
                user = User.objects.get(username=opts['user'])
            except User.DoesNotExist:
                raise CommandError(f"No user {opts['user']!r}")
            map_precompute.run(user.id, full=opts['full'])
            self.stdout.write(f"{user.username}: done")
            return
        map_precompute.precompute_all(full=opts['full'], stdout=self.stdout)
