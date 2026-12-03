"""Roamly Wrapped (tracker/wrapped.py): the yearly story page, its data API,
and the link the yearly recap email carries to it."""
from datetime import date, datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import email_utils, tz_utils, wrapped
from tracker.models import Device, JournalEntry, Location, UserProfile

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 6, 19, 18, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(timezone, 'now', lambda: NOW)
    monkeypatch.setattr(tz_utils, 'zone_name_for_user', lambda u: 'America/New_York')
    # Count the year inline: a background thread would not see the test's transaction.
    monkeypatch.setattr(wrapped, '_spawn', wrapped._compute)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('linus', password='pw-123456', first_name='Linus')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def client(user, client):
    client.force_login(user)
    return client


def _walk(user, when, country='Norway', city='Oslo', n=6, step=0.01):
    dev, _ = Device.objects.get_or_create(user=user, device_id='phone', defaults={'name': 'Phone'})
    for i in range(n):
        Location.objects.create(device=dev, latitude=59.9 + i * step, longitude=10.7, accuracy=5.0,
                                timestamp=when + timedelta(minutes=5 * i), country=country, city=city)


def test_default_year_is_last_year_until_december():
    assert wrapped.default_year(date(2026, 6, 1)) == 2025
    assert wrapped.default_year(date(2026, 12, 3)) == 2026


def test_bare_wrapped_url_redirects_to_a_year(client):
    r = client.get('/wrapped/')
    assert r.status_code == 302 and r.url.endswith('/wrapped/2025/')


def test_a_cache_miss_answers_pending_while_the_year_is_counted(client, monkeypatch):
    started = []
    monkeypatch.setattr(wrapped, '_spawn', lambda uid, year: started.append((uid, year)))
    r = client.get('/api/wrapped/2025/')
    assert r.status_code == 202 and r.json() == {'pending': True}
    assert client.get('/api/wrapped/2025/').status_code == 202
    assert len(started) == 1   # the second poll does not start a second count


def test_page_and_api_need_login():
    from django.test import Client
    assert Client().get('/wrapped/2025/').status_code in (302, 401, 403)
    assert Client().get('/api/wrapped/2025/').status_code in (302, 401, 403)


def test_future_year_is_not_found(client):
    assert client.get('/wrapped/2031/').status_code == 404
    assert client.get('/api/wrapped/2031/').status_code == 404


def test_page_renders(client):
    r = client.get('/wrapped/2025/')
    assert r.status_code == 200
    assert b'/api/wrapped/2025/' in r.content


def test_a_year_without_points_is_empty(client):
    body = client.get('/api/wrapped/2025/').json()
    assert body['empty'] is True and body['year'] == 2025


def test_year_counts_only_that_year_and_marks_new_countries(client, user, django_user_model):
    _walk(user, datetime(2024, 5, 1, 12, tzinfo=dt_timezone.utc), country='Norway', city='Oslo')
    _walk(user, datetime(2025, 3, 10, 12, tzinfo=dt_timezone.utc), country='Norway', city='Oslo')
    _walk(user, datetime(2025, 8, 2, 12, tzinfo=dt_timezone.utc), country='Sweden', city='Malmo')
    stranger = django_user_model.objects.create_user('other', password='pw-123456')
    _walk(stranger, datetime(2025, 8, 2, 12, tzinfo=dt_timezone.utc), country='Japan', city='Kyoto')
    JournalEntry.objects.create(user=user, date=date(2025, 3, 10), body='a fine day out', mood='🙂')

    body = client.get('/api/wrapped/2025/').json()
    assert body['empty'] is False
    assert body['name'] == 'Linus'
    assert body['points'] == 12
    assert set(body['countries']) == {'Norway', 'Sweden'}
    assert body['new_countries'] == ['Sweden']
    assert body['distance'] > 0 and body['active_days'] == 2
    assert len(body['months']) == 12 and body['months'][2] > 0 and body['months'][7] > 0
    assert body['journal'] == {'entries': 1, 'words': 4, 'favorites': 0, 'mood': '🙂'}


def test_yearly_email_links_to_wrapped():
    _subject, text, html = email_utils.build_summary_email(
        period_label='year', heading='Your year on Roamly', narrative_paras=['A big year.'],
        stat_rows=[('Distance', '10 km')], wrapped_url='https://example.test/wrapped/2025/')
    assert 'https://example.test/wrapped/2025/' in html
    assert 'Watch your year' in html
    assert 'https://example.test/wrapped/2025/' in text


def test_other_recaps_have_no_wrapped_banner():
    _subject, _text, html = email_utils.build_summary_email(
        period_label='week', heading='Your week', narrative_paras=['Ok.'], stat_rows=[])
    assert 'Roamly Wrapped' not in html
