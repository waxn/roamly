import pytest

from tracker import intro_outlines as io


def test_outer_ring_takes_the_largest_part_thinned_and_rounded():
    small = [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]
    big = [[[10 + i * 0.001, 0.123456] for i in range(400)] + [[10.5, 5.0], [10, 5.0], [10, 0.123456]]]
    ring = io.outer_ring({'type': 'MultiPolygon', 'coordinates': [small, big]})
    assert len(ring) <= io.RING_POINTS
    assert ring[0] == [10.0, 0.12]
    assert io.outer_ring(None) is None
    assert io.outer_ring({'type': 'Point', 'coordinates': [0, 0]}) is None


def test_places_come_from_the_snapshot_lists():
    payload = {'explorer': {
        'countries': [{'cc': 'FR', 'name': 'France', 'days': 3}, {'cc': 'US', 'name': 'United States', 'days': 300}],
        'us': {'states': ['Vermont', 'Nowhere']},
        'abroad': [],
    }}
    places = io.intro_places(payload)
    assert [p['name'] for p in places] == ['United States', 'France', 'Vermont']
    assert [p['kind'] for p in places] == ['country', 'country', 'state']
    assert all(len(p['ring']) >= 3 for p in places)


@pytest.mark.django_db
def test_api_is_pending_before_a_scan_then_serves_places(client, monkeypatch):
    from django.contrib.auth.models import User
    from django.utils import timezone
    from tracker.models import AchievementSnapshot

    user = User.objects.create_user('intro', password='x')
    client.force_login(user)
    assert client.get('/api/achievements/intro/').json() == {'status': 'pending', 'places': []}

    AchievementSnapshot.objects.create(user=user, computed_at=timezone.now(), payload_json={
        'explorer': {'countries': [{'cc': 'FR', 'name': 'France', 'days': 3}], 'us': {'states': ['Vermont']}}})
    d = client.get('/api/achievements/intro/').json()
    assert d['status'] == 'ready'
    assert {p['name'] for p in d['places']} == {'France', 'Vermont'}
