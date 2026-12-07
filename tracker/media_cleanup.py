"""Uploaded files whose rows are gone.

Deleting a row, cascaded or not, leaves its file in MEDIA_ROOT, where anyone
who has the URL can still fetch it.
"""
import logging

from django.apps import apps
from django.core.files.storage import default_storage
from django.db.models import FileField, Q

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


def name_referenced(name, exclude=None):
    """Whether any row other than ``exclude`` (a model instance) names this file.

    A backup restore can point rows of two accounts at one file, so a file is
    only ever removed once nothing else still uses it.
    """
    if not name:
        return False
    for model, fields in file_fields():
        q = Q()
        for f in fields:
            q |= Q(**{f: name})
        qs = model._base_manager.filter(q)
        if exclude is not None and isinstance(exclude, model) and exclude.pk is not None:
            qs = qs.exclude(pk=exclude.pk)
        if qs.exists():
            return True
    return False


def delete_file(fieldfile):
    """Remove a FieldFile's file unless another row still names it.

    The field is cleared either way, as ``FieldFile.delete(save=False)`` does;
    the caller saves the row. Use this, never ``.delete()``, for a file a user
    replaces or removes.
    """
    if not fieldfile or not fieldfile.name:
        return
    if name_referenced(fieldfile.name, exclude=fieldfile.instance):
        fieldfile.name = None
        setattr(fieldfile.instance, fieldfile.field.attname, None)
        return
    fieldfile.delete(save=False)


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
