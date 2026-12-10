"""Ask trip-planning tools: weather, nearby places, and routed custom maps."""
import datetime

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache

from tracker import ask_plan, ask_tools
from tracker.models import UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user():
    u = User.objects.create_user('pia', password='pw-ask-plan-1')
    UserProfile.objects.get_or_create(user=u)
    return u


PORTLAND = {'name': 'Portland', 'latitude': 43.6591, 'longitude': -70.2568, 'category': 'food', 'day': 1}
BAR_HARBOR = {'name': 'Bar Harbor', 'latitude': 44.3876, 'longitude': -68.2039, 'category': 'nature', 'day': 2}


def test_pins_keep_category_and_day_and_drop_junk():
    card = ask_tools.clean_pins([BAR_HARBOR, dict(PORTLAND, category='lasers', day=999)], connect=True,
                                travel='drive')
    assert [p['name'] for p in card['pins']] == ['Bar Harbor', 'Portland']   # day 999 clamps to 60, so sorts last
    assert card['pins'][0]['category'] == 'nature' and 'category' not in card['pins'][1]
    assert card['travel'] == 'drive'
    assert 'travel' not in ask_tools.clean_pins([PORTLAND, BAR_HARBOR], connect=False, travel='drive')


def test_a_routed_map_without_a_road_provider_is_an_honest_estimate(user):
    out = ask_tools.show_places(user, places=[PORTLAND, BAR_HARBOR], connect=True, travel='drive', title='Coast')
    card = out['_card']
    assert card['route']['estimated'] and card['route']['coords'] is None
    leg = out['legs'][0]
    assert leg['from'] == 'Portland' and leg['to'] == 'Bar Harbor'
    assert 200 < leg['km'] < 260 and 180 < leg['minutes'] < 260    # ~180 km straight, x1.3 at 65 km/h
    assert 'estimates' in out['note']


def test_a_provider_route_is_used_and_cached(user, monkeypatch):
    calls = []

    def fake(profile, provider, pts, travel):
        calls.append(travel)
        return [(250000.0, 3 * 3600.0)], [[-70.25, 43.66], [-69.0, 44.0], [-68.2, 44.39]]
    monkeypatch.setattr(type(user.profile), 'road_provider_resolved', property(lambda s: 'osrm'))
    monkeypatch.setattr(ask_plan, '_multi_stop', fake)
    for _ in range(2):
        out = ask_tools.show_places(user, places=[PORTLAND, BAR_HARBOR], connect=True, travel='drive')
    assert calls == ['drive']
    assert out['legs'][0]['km'] == 250.0 and out['legs'][0]['minutes'] == 180
    assert out['_card']['route']['coords'][1] == [-69.0, 44.0] and 'note' not in out


def test_nearby_places_are_named_deduped_and_nearest_first(user, monkeypatch):
    seen = []
    monkeypatch.setattr(ask_plan, '_overpass', lambda q: seen.append(q) or {'elements': [
        {'type': 'node', 'lat': 43.66, 'lon': -70.25, 'tags': {'name': 'Far Cafe', 'amenity': 'cafe'}},
        {'type': 'way', 'center': {'lat': 43.6592, 'lon': -70.2567},
         'tags': {'name': 'Near Diner', 'amenity': 'restaurant', 'cuisine': 'diner', 'opening_hours': 'Mo-Su 07:00-14:00'}},
        {'type': 'node', 'lat': 43.6592, 'lon': -70.2567, 'tags': {'name': 'Near Diner', 'amenity': 'restaurant'}},
        {'type': 'node', 'lat': 43.659, 'lon': -70.256, 'tags': {'amenity': 'cafe'}},
    ]})
    out = ask_plan.find_places_nearby(user, latitude=43.6591, longitude=-70.2568, category='food',
                                      name_contains='din"er];out;')
    assert [p['name'] for p in out['places']] == ['Near Diner', 'Far Cafe']
    assert out['places'][0]['hours'] == 'Mo-Su 07:00-14:00' and out['places'][0]['cuisine'] == 'diner'
    assert '"];out;' not in seen[0]     # the name filter can't break out of the query
    assert 'category must be' in ask_plan.find_places_nearby(user, latitude=1, longitude=1, category='x')['error']


def test_weather_is_a_forecast_soon_and_last_year_further_out(user, monkeypatch):
    asked = []

    def fake(url, lat, lon, start, end, extra=''):
        asked.append((url, start, end))
        return [{'date': start.isoformat(), 'sky': 'Clear', 'high_c': 20, 'low_c': 10, 'rain_mm': 0}]
    monkeypatch.setattr(ask_plan, '_daily', fake)
    today = datetime.date.today()
    soon = ask_plan.get_weather_forecast(user, latitude=43.66, longitude=-70.26,
                                         start_date=(today + datetime.timedelta(days=3)).isoformat())
    assert soon['kind'] == 'forecast' and asked[-1][0] == ask_plan.FORECAST_URL
    later = today + datetime.timedelta(days=60)
    far = ask_plan.get_weather_forecast(user, latitude=43.66, longitude=-70.26, start_date=later.isoformat(),
                                        end_date=(later + datetime.timedelta(days=40)).isoformat())
    assert far['kind'] == 'last_year' and asked[-1][0] == ask_plan.ARCHIVE_URL
    assert asked[-1][1].year == later.year - 1 and (asked[-1][2] - asked[-1][1]).days == 13
    assert 'past' in ask_plan.get_weather_forecast(user, latitude=1, longitude=1, start_date='2001-01-01')['error']


def test_long_legs_skip_local_routing(monkeypatch):
    from tracker import roads
    monkeypatch.setattr(roads, '_local_route', lambda *a, **k: pytest.fail('local A* on a 900 km leg'))

    class P:
        road_provider_resolved = 'local'
    out = ask_plan.route(P(), [(43.66, -70.26), (40.71, -74.0), (38.9, -77.04)], 'drive')
    assert out['estimated'] and len(out['legs']) == 2
