"""Health: steps and calories at the top of an activity, the estimated total
burn on the day view, and the same figures offered to the AI."""
from datetime import date, datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache

from tracker import activity_track, ask_tools, views
from tracker.models import Activity, Device, HealthSample, HealthWorkout, UserProfile

pytestmark = pytest.mark.django_db

DAY = date(2025, 6, 10)
T0 = datetime(2025, 6, 10, 10, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('linus', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def client_in(client, user):
    client.force_login(user)
    return client


def _sample(user, kind, value, start, minutes, source='phone'):
    return HealthSample.objects.create(
        user=user, kind=kind, value=value, start_time=start,
        end_time=start + timedelta(minutes=minutes), source=source,
        external_id=f'{kind}:{source}:{start.isoformat()}')


@pytest.fixture
def ride(user):
    dev = Device.objects.create(user=user, device_id='phone', name='Phone')
    return Activity.objects.create(
        user=user, device=dev, client_id='r1', kind='ride', title='Evening ride',
        start_time=T0, end_time=T0 + timedelta(hours=1), elapsed_seconds=3600,
        moving_seconds=3600, distance_km=20.0, avg_speed_kmh=20.0,
        stats_computed_at=T0 + timedelta(hours=2), stats_algo_version=activity_track.ALGO_VERSION)


# ── Activity detail ──────────────────────────────────────────────────────────

def test_activity_detail_carries_steps_and_recorded_calories(client_in, user, ride):
    _sample(user, 'steps', 1200, T0 + timedelta(minutes=5), 20)
    _sample(user, 'calories_active', 410, T0, 60)
    r = client_in.get(f'/api/activities/{ride.id}/').json()
    assert r['activity']['id'] == ride.id
    assert r['activity']['health']['steps'] == 1200
    assert r['activity']['health']['calories_kcal'] == 410
    assert r['activity']['health']['calories_kind'] == 'active'
    assert r['activity']['health']['calories_estimated_kcal'] is None


def test_activity_detail_estimates_calories_when_none_recorded(client_in, ride):
    h = client_in.get(f'/api/activities/{ride.id}/').json()['activity']['health']
    assert h['steps'] is None and h['calories_kcal'] is None
    # 1 h at 20 km/h is 8.0 MET: (8 - 1) * 70 kg (the default weight) * 1 h
    assert h['calories_estimated_kcal'] == 490


def test_activity_detail_total_burn_adds_resting_burn_for_the_activity_time(client_in, ride):
    h = client_in.get(f'/api/activities/{ride.id}/').json()['activity']['health']
    # 1 hour of the default ~1510 kcal/day resting burn (about 63) + the 490 active estimate
    assert h['burn_estimated'] is True
    assert 540 <= h['burn_kcal'] <= 565


def test_activity_detail_recorded_total_is_not_added_to(client_in, user, ride):
    _sample(user, 'calories_total', 700, T0, 60)
    h = client_in.get(f'/api/activities/{ride.id}/').json()['activity']['health']
    assert h['burn_kcal'] == 700 and h['burn_estimated'] is False
    assert h['calories_kind'] == 'total' and h['calories_kcal'] == 700


def test_day_view_with_a_recorded_total_does_not_offer_a_contradicting_estimate(client_in, user):
    _sample(user, 'steps', 8000, T0, 30)
    _sample(user, 'calories_total', 2400, T0, 60)
    b = client_in.get(f'/api/health/day/{DAY}/?tz_offset=0').json()['burn']
    assert b['total_kcal'] == 2400 and b['estimated'] is False and b['total_source'] == 'recorded'


def test_activity_health_is_not_served_stale_from_the_detail_cache(client_in, user, ride):
    assert client_in.get(f'/api/activities/{ride.id}/').json()['activity']['health']['steps'] is None
    _sample(user, 'steps', 500, T0 + timedelta(minutes=5), 10)
    assert client_in.get(f'/api/activities/{ride.id}/').json()['activity']['health']['steps'] == 500


def test_workout_list_marks_estimated_calories(client_in, ride):
    w = client_in.get('/api/health/workouts/?all=1').json()['workouts'][0]
    assert w['calories_kcal'] is None
    assert w['calories_estimated_kcal'] == 490


# ── Day view ─────────────────────────────────────────────────────────────────

def test_day_view_estimates_total_burn_from_steps(client_in, user):
    _sample(user, 'steps', 8000, T0, 30)
    b = client_in.get(f'/api/health/day/{DAY}/?tz_offset=0').json()['burn']
    assert b['estimated'] is True
    assert b['bmr_basis'] == 'default'
    assert 1400 < b['bmr_kcal'] < 1650
    assert b['active_source'] == 'steps'
    assert b['active_kcal'] == 280                      # 8000 * 0.0005 * 70
    assert b['total_kcal'] == b['bmr_kcal'] + b['active_kcal']
    assert b['day_fraction'] == 1.0


def test_day_view_prefers_the_recorded_active_calories(client_in, user):
    _sample(user, 'steps', 8000, T0, 30)
    _sample(user, 'calories_active', 650, T0, 60)
    b = client_in.get(f'/api/health/day/{DAY}/?tz_offset=0').json()['burn']
    assert b['active_source'] == 'recorded' and b['active_kcal'] == 650


def test_day_view_uses_workout_calories_when_larger_than_steps(client_in, user, ride):
    _sample(user, 'steps', 1000, T0, 30)
    b = client_in.get(f'/api/health/day/{DAY}/?tz_offset=0').json()['burn']
    assert b['active_source'] == 'workouts' and b['active_kcal'] == 490


def test_empty_day_still_has_a_resting_estimate(client_in):
    b = client_in.get(f'/api/health/day/{DAY}/?tz_offset=0').json()['burn']
    assert b['active_source'] == 'none' and b['total_kcal'] == b['bmr_kcal'] > 0


def test_day_fraction_for_past_and_future_days():
    assert views._health_day_fraction(date(2000, 1, 1), 0) == 1.0
    assert views._health_day_fraction(date(2999, 1, 1), 0) == 0.0


# ── The AI's view of it ──────────────────────────────────────────────────────

def test_get_health_tool(user, ride):
    _sample(user, 'steps', 9000, T0, 30)
    _sample(user, 'calories_active', 300, T0, 60)
    HealthWorkout.objects.create(
        user=user, external_id='w1', exercise_type=79, exercise_slug='walking', title='Walk',
        start_time=T0 - timedelta(hours=3), end_time=T0 - timedelta(hours=2), duration_s=3600,
        steps=4000, calories_kcal=180)
    out = ask_tools.get_health(user, start_date='2025-06-10')
    assert out['days_with_data'] == 1
    day = out['days'][0]
    assert day['date'] == '2025-06-10'
    assert day['steps'] == 9000
    assert day['active_calories_kcal'] == 300
    assert day['estimated_total_burn_kcal'] == day['estimated_rest_kcal'] + 300
    assert {w['title'] for w in day['workouts']} == {'Walk', 'Evening ride'}
    assert 'estimate' in out['note']
    assert out['total_steps'] == 9000


def test_get_health_tool_validates_and_reports_empty(user):
    assert 'error' in ask_tools.get_health(user, start_date='nope')
    assert 'error' in ask_tools.get_health(user, start_date='2025-01-01', end_date='2025-06-01')
    assert ask_tools.get_health(user, start_date='2025-06-10')['days'] == []


def test_health_summary_totals_only(user):
    _sample(user, 'steps', 5000, T0, 30)
    out = views._health_summary(user, DAY, DAY, 0, include_days=False)
    assert 'days' not in out and out['total_steps'] == 5000
    assert views._health_summary(user, date(2020, 1, 1), date(2020, 1, 2), 0) is None
