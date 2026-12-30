"""Roamly Wrapped (tracker/wrapped.py): the yearly story page, its data API,
the shelf of years, when it is announced, the trips and photos behind the map,
and the link the yearly recap email carries to it."""
from datetime import date, datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import email_utils, tz_utils, wrapped
from tracker.models import Device, Flight, JournalEntry, JournalPhoto, Location, UserProfile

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


def _at(monkeypatch, *when):
    monkeypatch.setattr(timezone, 'now', lambda: datetime(*when, tzinfo=dt_timezone.utc))
    cache.clear()


def test_the_shelf_lists_the_years_with_points(client, user):
    _walk(user, datetime(2023, 5, 1, 12, tzinfo=dt_timezone.utc))
    _walk(user, datetime(2025, 5, 1, 12, tzinfo=dt_timezone.utc))
    _walk(user, datetime(2026, 5, 1, 12, tzinfo=dt_timezone.utc))
    r = client.get('/wrapped/')
    assert r.status_code == 200
    # 2024 has nothing in it, and 2026 is not over: it joins in December.
    assert r.context['latest']['year'] == 2025
    assert [y['year'] for y in r.context['earlier']] == [2023]
    assert b'/wrapped/2025/' in r.content and b'/wrapped/2023/' in r.content


def test_the_shelf_counts_one_missing_year_a_visit(client, user, monkeypatch):
    started = []
    monkeypatch.setattr(wrapped, '_spawn', lambda uid, year: started.append(year))
    for y in (2023, 2024, 2025):
        _walk(user, datetime(y, 5, 1, 12, tzinfo=dt_timezone.utc))
    client.get('/wrapped/')
    assert started == [2025]


def test_an_empty_shelf_says_what_to_do(client):
    r = client.get('/wrapped/')
    assert r.status_code == 200 and b'No years yet' in r.content


@pytest.mark.parametrize('layout', ['classic', 'chronicle', 'atlas', 'hearth'])
def test_every_layout_links_to_wrapped(client, user, monkeypatch, layout):
    _walk(user, datetime(2026, 5, 1, 12, tzinfo=dt_timezone.utc))
    assert b'href="/wrapped/"' in client.get(f'/stats/?rly_layout={layout}').content
    _at(monkeypatch, 2026, 12, 3)
    client.force_login(user)   # the session from June has lapsed
    body = client.get(f'/stats/?rly_layout={layout}').content
    assert b'href="/wrapped/"' in body and b'id="wrp-banner"' in body and b'/wrapped/2026/' in body


def test_it_is_announced_in_december_and_january_only(user, monkeypatch):
    _walk(user, datetime(2026, 5, 1, 12, tzinfo=dt_timezone.utc))
    assert wrapped.nav_state(user) is None   # June
    _at(monkeypatch, 2026, 12, 3)
    assert wrapped.nav_state(user) == {'year': 2026}
    _at(monkeypatch, 2027, 1, 20)
    assert wrapped.nav_state(user) == {'year': 2026}
    _at(monkeypatch, 2027, 2, 2)
    assert wrapped.nav_state(user) is None


def test_nobody_without_points_is_told_about_it(user, monkeypatch):
    _at(monkeypatch, 2026, 12, 3)
    assert wrapped.nav_state(user) is None


def test_an_old_count_is_served_while_a_new_one_runs(client, user, monkeypatch):
    _walk(user, datetime(2025, 5, 1, 12, tzinfo=dt_timezone.utc))
    client.get('/api/wrapped/2025/')
    key = wrapped._key(user.id, 2025)
    cache.set(key, dict(cache.get(key), at=0), 600)
    started = []
    monkeypatch.setattr(wrapped, '_spawn', lambda uid, year: started.append(year))
    r = client.get('/api/wrapped/2025/')
    assert r.status_code == 200 and r.json()['points'] == 6
    assert started == [2025]


def _stay(user, day, nights, lat, lon, city, country='Norway'):
    """A fix every hour for a few days in one place."""
    dev, _ = Device.objects.get_or_create(user=user, device_id='phone', defaults={'name': 'Phone'})
    Location.objects.bulk_create([
        Location(device=dev, latitude=lat + (h % 5) * 1e-4, longitude=lon, accuracy=5.0, city=city, country=country,
                 timestamp=day + timedelta(hours=h)) for h in range(24 * nights)])


def _bergen_trip(user):
    _stay(user, datetime(2025, 5, 1, tzinfo=dt_timezone.utc), 10, 59.91, 10.75, 'Oslo')
    _stay(user, datetime(2025, 5, 11, 12, tzinfo=dt_timezone.utc), 3, 60.39, 5.32, 'Bergen')
    _stay(user, datetime(2025, 5, 14, 18, tzinfo=dt_timezone.utc), 10, 59.91, 10.75, 'Oslo')


def test_the_journey_finds_home_and_the_trip_away_from_it(client, user):
    _bergen_trip(user)
    j = client.get('/api/wrapped/2025/').json()['journey']
    assert round(j['home']['lat'], 1) == 59.9
    assert j['trip_count'] == 1 and j['nights_away'] == 3
    trip = j['trips'][0]
    assert trip['title'] == 'Bergen' and trip['nights'] == 3
    assert trip['legs'] and all(len(leg['c']) >= 2 for leg in trip['legs'])
    assert 290 < j['furthest']['km'] < 320


def test_a_flight_with_tracking_off_still_counts(client, user):
    _stay(user, datetime(2025, 5, 1, tzinfo=dt_timezone.utc), 10, 59.91, 10.75, 'Oslo')
    _stay(user, datetime(2025, 5, 20, tzinfo=dt_timezone.utc), 10, 59.91, 10.75, 'Oslo')
    Flight.objects.create(user=user, date=date(2025, 5, 12), dep_iata='OSL', arr_iata='HND', dep_city='Oslo', arr_city='Tokyo',
                          dep_lat=60.19, dep_lon=11.10, arr_lat=35.55, arr_lon=139.78, distance_km=8400,
                          sched_dep=datetime(2025, 5, 12, 10, tzinfo=dt_timezone.utc),
                          sched_arr=datetime(2025, 5, 12, 23, tzinfo=dt_timezone.utc))
    body = client.get('/api/wrapped/2025/').json()
    flown = body['untracked_flown']
    assert flown > 8000 and body['distance'] >= flown
    assert body['modes'][0]['mode'] == 'Flying'
    assert body['months'][4] >= flown
    assert any(leg['m'] == 'plane' for t in body['journey']['trips'] for leg in t['legs'])


def test_a_booked_flight_is_not_flown_yet(client, user):
    _stay(user, datetime(2026, 5, 1, tzinfo=dt_timezone.utc), 5, 59.91, 10.75, 'Oslo')
    Flight.objects.create(user=user, date=date(2026, 9, 1), dep_iata='OSL', arr_iata='HND', distance_km=8400,
                          dep_lat=60.19, dep_lon=11.10, arr_lat=35.55, arr_lon=139.78,
                          sched_dep=datetime(2026, 9, 1, 10, tzinfo=dt_timezone.utc),
                          sched_arr=datetime(2026, 9, 1, 23, tzinfo=dt_timezone.utc))
    body = client.get('/api/wrapped/2026/').json()
    assert body['flights']['count'] == 0 and body['untracked_flown'] == 0
    assert not (body['journey'] or {}).get('trips')


def test_photos_join_their_trip_and_stay_behind_the_journal_lock(client, user, django_user_model, monkeypatch):
    from tracker import journal_lock
    _bergen_trip(user)
    entry = JournalEntry.objects.create(user=user, date=date(2025, 5, 12), title='Fish market', body='x')
    JournalPhoto.objects.create(entry=entry, image='journals/a.jpg')
    other = django_user_model.objects.create_user('other', password='pw-123456')
    JournalPhoto.objects.create(entry=JournalEntry.objects.create(user=other, date=date(2025, 5, 12)), image='journals/b.jpg')

    body = client.get('/api/wrapped/2025/').json()
    assert [p['caption'] for p in body['photos']] == ['Fish market']
    photo = body['photos'][0]
    assert photo['place'] == 'Bergen' and photo['trip'] == 0 and round(photo['lat'], 1) == 60.4

    monkeypatch.setattr(journal_lock, 'is_unlocked', lambda *a, **k: False)
    r = client.get('/api/wrapped/2025/')
    assert r.json()['photos'] == [] and r.json()['photos_locked'] is True
    assert 'Fish market' not in r.content.decode()


def test_driving_is_named():
    # The app stores 'vehicle' and 'cycle', which used to be shown as those bare words.
    assert wrapped._mode_label('vehicle') == 'On the road'
    assert wrapped._mode_label('cycle') == 'Cycling'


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
