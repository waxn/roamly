"""List (or delete) uploaded files that no row points at any more."""
import os
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from tracker.media_cleanup import file_fields, referenced_media

# Younger files may belong to an upload whose row is not committed yet.
MIN_AGE_S = 3600


def find_orphans(now=None):
    """Media paths under the upload folders that no row references."""
    now = now or time.time()
    folders = {model._meta.get_field(f).upload_to for model, fields in file_fields() for f in fields}
    referenced = referenced_media()
    orphans = set()
    for folder in folders:
        for root, _dirs, files in os.walk(os.path.join(settings.MEDIA_ROOT, folder)):
            for filename in files:
                path = os.path.join(root, filename)
                name = os.path.relpath(path, settings.MEDIA_ROOT).replace(os.sep, '/')
                if name not in referenced and now - os.path.getmtime(path) > MIN_AGE_S:
                    orphans.add(name)
    return sorted(orphans)


class Command(BaseCommand):
    help = 'List uploaded files that nothing points at. Only deletes with --delete.'

    def add_arguments(self, parser):
        parser.add_argument('--delete', action='store_true', help='delete the listed files')

    def handle(self, *args, **options):
        orphans = find_orphans()
        for name in orphans:
            self.stdout.write(name)
            if options['delete']:
                os.remove(os.path.join(settings.MEDIA_ROOT, name))
        verb = 'Deleted' if options['delete'] else 'Found'
        self.stdout.write(f'{verb} {len(orphans)} orphaned file(s).')
