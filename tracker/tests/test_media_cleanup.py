"""Deleting an account removes its files, and only its files."""
import json
import os
import time
from datetime import date

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from tracker.management.commands.orphan_media import find_orphans
from tracker.models import JournalEntry, JournalPhoto

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    cache.clear()


def _photo(user, name):
    entry, _ = JournalEntry.objects.get_or_create(user=user, date=date(2026, 1, 1))
    path = default_storage.save(f'journals/{name}', ContentFile(b'x'))
    return JournalPhoto.objects.create(entry=entry, image=path).image.name


def test_account_deletion_removes_only_unshared_files(client, django_user_model):
    leaver = django_user_model.objects.create_user('leaver', password='pw-123456')
    stayer = django_user_model.objects.create_user('stayer', password='pw-123456')
    gone = _photo(leaver, 'mine.jpg')
    shared = _photo(leaver, 'shared.jpg')
    entry = JournalEntry.objects.create(user=stayer, date=date(2026, 1, 2))
    JournalPhoto.objects.create(entry=entry, image=shared)

    client.force_login(leaver)
    r = client.post('/api/account/delete/', content_type='application/json',
                    data=json.dumps({'password': 'pw-123456', 'confirm_text': 'leaver'}))
    assert r.status_code == 200, r.content
    assert not default_storage.exists(gone)
    assert default_storage.exists(shared)


def test_orphan_listing_skips_referenced_and_fresh_files(django_user_model):
    user = django_user_model.objects.create_user('owner', password='pw-123456')
    kept = _photo(user, 'kept.jpg')
    orphan = default_storage.save('journals/orphan.jpg', ContentFile(b'x'))
    assert find_orphans() == []
    assert find_orphans(now=time.time() + 7200) == [orphan]
    assert os.path.exists(default_storage.path(kept))
