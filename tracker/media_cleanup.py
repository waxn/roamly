"""Uploaded files whose rows are gone.

Deleting a row, cascaded or not, leaves its file in MEDIA_ROOT, where anyone
who has the URL can still fetch it.
"""
import logging

from django.apps import apps
from django.core.files.storage import default_storage
from django.db.models import FileField

logger = logging.getLogger(__name__)


def file_fields():
    """(model, [file field names]) for every tracker model that stores files."""
    for model in apps.get_app_config('tracker').get_models():
        names = [f.name for f in model._meta.concrete_fields if isinstance(f, FileField)]
        if names:
            yield model, names


def referenced_media():
    """Every media path some row still points at."""
    found = set()
    for model, fields in file_fields():
        for row in model._base_manager.values_list(*fields).iterator(chunk_size=2000):
            found.update(name for name in row if name)
    return found


def delete_user_and_media(user):
    """Delete an account, its rows, and every file only those rows pointed at.

    Compared before and after rather than walking the cascade, so a new
    relation cannot be forgotten, and a file another account's row also names
    (a restored backup can do that) survives.
    """
    before = referenced_media()
    user.delete()
    for name in before - referenced_media():
        try:
            default_storage.delete(name)
        except Exception:
            logger.warning('Could not delete media file %s', name, exc_info=True)
