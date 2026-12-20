"""Run the backup server's connector runner (tracker/ha/connector.py).

The ``ha-connector`` service of docker-compose.standby.yml runs this; it is the
only process that holds the main tunnel's token."""
import logging

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Run a second connector of the main server's tunnel while this backup server is live."

    def handle(self, *args, **options):
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
        from tracker.ha.connector import run_forever
        self.stdout.write('ha_connector: watching this node\'s HA state')
        run_forever()
