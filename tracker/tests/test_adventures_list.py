"""Adventures list API (/api/trips/): exact point counts, no 30,000 cap."""
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import views
from tracker.models import Adventure, AdventureMember, Device, Location, UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def alice(django_user_model):
    u = django_user_model.objects.create_user('alice', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    return u


def _adventure(user, n_points):
    dev = Device.objects.create(user=user, device_id='phone-a', name='Pixel')
    start = timezone.now() - timedelta(days=10)
    for i in range(n_points):
        Location.objects.create(
            device=dev, latitude=51.5 + i * 0.0001, longitude=-0.12, accuracy=5, battery=80,
            timestamp=start + timedelta(minutes=i))
    adv = Adventure.objects.create(
        device=dev, creator=user, name='Ride', start_time=start - timedelta(hours=1),
        end_time=start + timedelta(days=1))
    AdventureMember.objects.create(adventure=adv, user=user, role='creator',
                                   accepted_at=timezone.now(), share_track=True)
    return adv


def test_location_count_is_exact_not_capped(client, alice, monkeypatch):
    # LOCATION_LIMIT used to cap this figure (30,000 in production); it must not any more.
    monkeypatch.setattr(views, 'LOCATION_LIMIT', 3)
    adv = _adventure(alice, 7)
    client.force_login(alice)
    r = client.get('/api/trips/')
    assert r.status_code == 200
    row = next(t for t in r.json()['trips'] if t['id'] == adv.id)
    assert row['location_count'] == 7
    assert len(row['preview']) >= 2


def test_empty_adventure_has_zero_points(client, alice):
    adv = _adventure(alice, 0)
    client.force_login(alice)
    row = next(t for t in client.get('/api/trips/').json()['trips'] if t['id'] == adv.id)
    assert row['location_count'] == 0
    assert row['preview'] == []


@pytest.mark.parametrize('url,payload', [
    ('/api/trips/{id}/update/', {'name': '   '}),
    ('/api/trips/{id}/body/', {'body': [], 'name': ''}),
])
def test_blank_name_is_refused_and_story_kept(client, alice, url, payload):
    # The editor's title box autosaves on blur; a cleared title must not blank
    # the adventure, and a refused save must not touch the story either.
    adv = _adventure(alice, 1)
    adv.body = [{'type': 'paragraph', 'content': 'kept'}]
    adv.save(update_fields=['body'])
    client.force_login(alice)
    r = client.post(url.format(id=adv.id), payload, content_type='application/json')
    assert r.status_code == 400
    adv.refresh_from_db()
    assert adv.name == 'Ride'
    assert adv.body == [{'type': 'paragraph', 'content': 'kept'}]
