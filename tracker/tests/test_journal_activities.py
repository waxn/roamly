"""Journals show the day's recorded activities, on the user's own calendar day."""
from datetime import date, datetime, timedelta, timezone as dt_tz

import pytest
from django.core.cache import cache

from tracker.models import Activity, Device, JournalEntry, UserProfile
from tracker.tests.test_activity_edits import T0, _ride

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model, client):
    cache.clear()
    u = django_user_model.objects.create_user('ja', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    client.force_login(u)
    return u


def _act(user, start, cid, **kw):
    dev, _ = Device.objects.get_or_create(user=user, device_id=f'd{user.id}')
    return Activity.objects.create(user=user, device=dev, client_id=cid, start_time=start,
                                   end_time=start + timedelta(minutes=5), **kw)


def _ids(client, day, tz=0):
    return [a['id'] for a in client.get(f'/api/journals/{day}/?tz={tz}').json()['activities']]


def test_a_day_without_an_entry_still_shows_its_activity(client, user):
    act = _ride(user, Device.objects.create(user=user, device_id='phone'))
    d = client.get(f'/api/journals/{T0.date()}/').json()
    assert d['entry']['exists'] is False
    (a,) = d['activities']
    assert a['id'] == act.id and a['kind'] == 'run'
    assert a['distance_km'] == pytest.approx(3.0, abs=0.1) and a['thumb'] and a['computed_at']


def test_the_day_is_the_users_own(client, user):
    # 23:30 on 1 June in UTC+2 is 21:30 UTC; 00:30 on 2 June is 22:30 UTC on the 1st.
    late = _act(user, datetime(2025, 6, 1, 21, 30, tzinfo=dt_tz.utc), 'late')
    early = _act(user, datetime(2025, 6, 1, 22, 30, tzinfo=dt_tz.utc), 'early')
    assert _ids(client, '2025-06-01', -120) == [late.id]
    assert _ids(client, '2025-06-02', -120) == [early.id]
    assert _ids(client, '2025-06-01', 0) == [late.id, early.id]


def test_the_feed_line_agrees_with_the_day(client, user):
    for d in (1, 2, 5):
        JournalEntry.objects.create(user=user, date=date(2025, 6, d), title=str(d))
    _act(user, datetime(2025, 6, 1, 22, 30, tzinfo=dt_tz.utc), 'a', kind='walk', distance_km=2.0)
    _act(user, datetime(2025, 6, 4, 22, 0, tzinfo=dt_tz.utc), 'b', kind='ride')
    for tz in (-120, 0, 300):
        feed = {e['date']: [a['kind'] for a in e['activities']] for e in client.get(f'/api/journals/?tz={tz}').json()['entries']}
        for day, kinds in feed.items():
            assert kinds == [a['kind'] for a in client.get(f'/api/journals/{day}/?tz={tz}').json()['activities']], (tz, day)


def test_only_the_users_own(client, user, django_user_model):
    other = django_user_model.objects.create_user('ja2', password='pw-123456')
    _act(other, datetime(2025, 6, 1, 12, tzinfo=dt_tz.utc), 'x')
    JournalEntry.objects.create(user=user, date=date(2025, 6, 1), title='t')
    assert _ids(client, '2025-06-01') == []
    assert client.get('/api/journals/').json()['entries'][0]['activities'] == []
