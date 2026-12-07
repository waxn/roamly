"""Deleting an account removes every row that belongs to it, and nothing else."""
import json
from datetime import date, datetime, timezone as dt_tz

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.cache import cache

from tracker.models import (
    Adventure, APIKey, CustomPlace, Device, JournalEntry, Location, TOTPBackupCode, UserProfile,
)

WHEN = datetime(2025, 6, 1, 12, tzinfo=dt_tz.utc)


def _populate(user, tag):
    device = Device.objects.create(user=user, device_id=f'dev-{tag}')
    Location.objects.create(device=device, latitude=1, longitude=1, timestamp=WHEN)
    JournalEntry.objects.create(user=user, date=date(2025, 6, 1), title=tag)
    Adventure.objects.create(device=device, name=tag, creator=user, start_time=WHEN, end_time=WHEN)
    APIKey.objects.create(user=user, key=f'key-{tag}', name=tag)
    TOTPBackupCode.objects.create(user=user, code_hash=f'h-{tag}')
    CustomPlace.objects.create(user=user, name=tag, latitude=1, longitude=1)
    UserProfile.objects.get_or_create(user=user)


def _user_rows(user_id):
    """Rows in any tracker model whose FK to User points at ``user_id``."""
    found = {}
    for model in apps.get_app_config('tracker').get_models():
        for field in model._meta.fields:
            if field.is_relation and field.related_model is User:
                n = model.objects.filter(**{field.attname: user_id}).count()
                if n:
                    found[f'{model.__name__}.{field.name}'] = n
    return found


@pytest.mark.django_db
def test_account_deletion_removes_its_rows_and_keeps_others(client, django_user_model):
    cache.clear()
    leaver = django_user_model.objects.create_user('leaver2', password='pw-123456')
    stayer = django_user_model.objects.create_user('stayer2', password='pw-123456')
    _populate(leaver, 'l')
    _populate(stayer, 's')
    leaver_id = leaver.id
    assert _user_rows(leaver_id)

    client.force_login(leaver)
    r = client.post('/api/account/delete/', json.dumps(
        {'password': 'pw-123456', 'confirm_text': 'leaver2'}), content_type='application/json')
    assert r.status_code == 200, r.content

    assert not User.objects.filter(id=leaver_id).exists()
    assert _user_rows(leaver_id) == {}
    assert not Location.objects.filter(device__device_id='dev-l').exists()
    assert Location.objects.filter(device__user=stayer).count() == 1
    assert Adventure.objects.filter(creator=stayer).count() == 1
    # The session is gone with the account.
    assert client.get('/api/devices/').status_code == 302


@pytest.mark.django_db
@pytest.mark.parametrize('body', [
    {'password': 'pw-123456', 'confirm_text': 'someone-else'},
    {'password': 'wrong', 'confirm_text': 'leaver3'},
])
def test_account_deletion_needs_the_password_and_the_username(client, django_user_model, body):
    cache.clear()
    leaver = django_user_model.objects.create_user('leaver3', password='pw-123456')
    _populate(leaver, 'x')
    client.force_login(leaver)
    r = client.post('/api/account/delete/', json.dumps(body), content_type='application/json')
    assert r.status_code in (400, 403)
    assert User.objects.filter(id=leaver.id).exists()
    assert Location.objects.filter(device__user=leaver).count() == 1
