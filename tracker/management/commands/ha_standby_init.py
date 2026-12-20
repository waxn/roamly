"""Apply the HA settings the setup script collected, then copy everything over.

Run by scripts/setup-backup-server.sh on a new backup server:

    docker compose exec -T web python manage.py ha_standby_init /app/data/ha/node.json --bootstrap
"""
import json

from django.core.management.base import BaseCommand, CommandError

_FIELDS = ('peer_url', 'primary_check_url', 'failover_mode', 'primary_tunnel_target', 'standby_tunnel_target',
           'auto_failover', 'failover_checks', 'media_sync')


class Command(BaseCommand):
    help = 'Configure this backup server from the pairing settings and bootstrap it.'

    def add_arguments(self, parser):
        parser.add_argument('path')
        parser.add_argument('--bootstrap', action='store_true')

    def handle(self, path, bootstrap=False, **options):
        from tracker.ha import config, health, sync
        from tracker.models import HANodeConfig
        if config.role() != config.STANDBY:
            raise CommandError('ROAMLY_HA_ROLE is not "standby" in this container.')
        try:
            with open(path) as f:
                node = json.load(f)
        except (OSError, ValueError) as e:
            raise CommandError(f'cannot read {path}: {e}')
        HANodeConfig.load()
        HANodeConfig.objects.filter(pk=1).update(**{k: node[k] for k in _FIELDS if k in node})
        cfg = HANodeConfig.load()
        self.stdout.write(f'Settings applied (failover method: {cfg.failover_mode}).')
        result = health.check_primary(cfg)
        for name, v in result.items():
            if v != 'not configured':
                self.stdout.write(f'  main server via {name} path: {v}')
        if not any(v == 'ok' for v in result.values()):
            raise CommandError('This server cannot reach the main server. Check that the main server '
                               'runs the same Roamly version and lists its own hostname in ALLOWED_HOSTS.')
        if not bootstrap:
            return
        if cfg.state != config.NORMAL:
            raise CommandError(f'Not bootstrapping: this node is {cfg.state}.')
        self.stdout.write('Copying everything from the main server (accounts, settings, every point). '
                          'This can take a while…')
        try:
            n = sync.bootstrap()
        except sync.SyncError as e:
            raise CommandError(f'Bootstrap failed: {e}')
        health.log_event(f'Bootstrap finished by the setup script: {n} point(s)')
        self.stdout.write(self.style.SUCCESS(f'Done: {n} location point(s) copied. Photos and other media '
                                             'follow in the background over the next minutes.'))
