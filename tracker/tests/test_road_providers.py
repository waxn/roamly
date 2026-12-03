"""Mapbox/OSRM map matching for Trip Lines: request shape and response handling."""
from types import SimpleNamespace

import pytest

from tracker import roads


@pytest.fixture(autouse=True)
def _fresh_cache():
    # match_line remembers a server's TooBig size in the cache.
    from django.core.cache import cache
    cache.clear()
    yield
    cache.clear()


def tp(lng, m, w):
    return {'location': [lng, 44.401], 'matchings_index': m, 'waypoint_index': w}


def leg(*coords):
    return {'steps': [{'geometry': {'type': 'LineString', 'coordinates': [list(c) for c in coords]}}]}


def test_radius_stays_within_mapbox_limit():
    assert roads._match_radius(None) == 20
    assert roads._match_radius(5) == 20
    assert roads._match_radius(30) == 45
    assert roads._match_radius(100) == 50          # Mapbox rejects anything above 50


def test_legs_follow_waypoints_within_one_matching_only():
    data = {
        'code': 'Ok',
        'tracepoints': [tp(-69.0, 0, 0), tp(-69.001, 0, 1), None, tp(-69.003, 1, 0), tp(-69.004, 1, 1)],
        'matchings': [
            {'legs': [leg((-69.0, 44.401), (-69.0005, 44.4012), (-69.001, 44.401))]},
            {'legs': [leg((-69.003, 44.401), (-69.004, 44.401))]},
        ],
    }
    positions, legs = [None] * 5, []
    roads._apply_matching(data, [0, 1, 2, 3, 4], positions, legs)
    assert positions[2] is None and positions[0] == (-69.0, 44.401)
    # 0->1 in matching 0 and 3->4 in matching 1; nothing across the split or the null.
    assert [(i, j) for i, j, _c in legs] == [(0, 1), (3, 4)]
    assert legs[0][2] == [(-69.0, 44.401), (-69.0005, 44.4012), (-69.001, 44.401)]


def test_no_match_answer_draws_nothing():
    positions, legs = [None] * 2, []
    roads._apply_matching({'code': 'NoMatch'}, [0, 1], positions, legs)
    assert positions == [None, None] and legs == []


def test_a_loop_round_the_block_is_rejected():
    data = {'code': 'Ok', 'tracepoints': [tp(-69.0, 0, 0), tp(-69.0001, 0, 1)],
            'matchings': [{'legs': [leg((-69.0, 44.401), (-69.0, 44.405), (-68.996, 44.405), (-69.0001, 44.401))]}]}
    positions, legs = [None] * 2, []
    roads._apply_matching(data, [0, 1], positions, legs)
    assert legs == []


def test_request_carries_steps_timestamps_and_clamped_radii(monkeypatch):
    seen = {}

    def fake_get(url, params, ok_codes=()):
        seen.update(url=url, params=params, ok_codes=ok_codes)
        return {'code': 'Ok', 'tracepoints': [], 'matchings': []}
    monkeypatch.setattr(roads, '_get_json', fake_get)
    profile = SimpleNamespace(mapbox_token='pk.test', osrm_url='')
    chunk = [(-69.0, 44.4, 5, 1000.4), (-69.001, 44.4, 80, 1000.9), (-69.002, 44.4, None, 1011.0)]
    roads._match_request(profile, 'mapbox', chunk, '')
    assert seen['url'].startswith('https://api.mapbox.com/matching/v5/mapbox/driving/')
    p = seen['params']
    assert p['steps'] == 'true' and p['geometries'] == 'geojson' and p['access_token'] == 'pk.test'
    assert p['radiuses'] == '20;50;20'
    assert p['timestamps'] == '1000;1001;1011'            # strictly increasing
    assert 'NoMatch' in seen['ok_codes']


def test_osrm_no_match_400_is_an_answer(monkeypatch):
    class Resp:
        status_code = 400

        def json(self):
            return {'code': 'NoMatch', 'message': 'Could not match the trace.'}
    monkeypatch.setattr(roads, 'validate_outbound_url', lambda url, label='': None)
    monkeypatch.setattr(roads.requests, 'get', lambda *a, **k: Resp())
    assert roads._get_json('http://osrm.test/match', {}, ok_codes=('NoMatch',))['code'] == 'NoMatch'
    with pytest.raises(roads.RoadProviderError):
        roads._get_json('http://osrm.test/match', {})


def test_match_line_skips_ineligible_fixes_and_respects_the_budget(monkeypatch):
    chunks = []

    def fake(profile, provider, chunk, mode):
        chunks.append(len(chunk))
        return {'code': 'Ok',
                'tracepoints': [tp(p[0], 0, w) for w, p in enumerate(chunk)],
                'matchings': [{'legs': [leg((a[0], 44.401), (b[0], 44.401)) for a, b in zip(chunk, chunk[1:])]}]}
    monkeypatch.setattr(roads, '_match_request', fake)
    pts = [(-69.0 - 0.0002 * i, 44.4, 5, 1000.0 + 10 * i) for i in range(6)]
    eligible = [True, True, True, False, True, True]
    positions, legs, info = roads.match_line(None, 'osrm', pts, eligible, '', [5])
    assert chunks == [3, 2]                              # the walk at fix 3 splits the requests
    assert [(i, j) for i, j, _c in legs] == [(0, 1), (1, 2), (4, 5)]
    assert positions[3] is None and info == {'calls': 2, 'budget': 0, 'errors': 0}

    chunks.clear()
    _p, legs, info = roads.match_line(None, 'osrm', pts, eligible, '', [1])
    assert chunks == [3] and info['budget'] == 1 and len(legs) == 2


def test_too_big_shrinks_requests_and_remembers_the_size(monkeypatch):
    """An OSRM server smaller than 100 answers TooBig; later requests use the smaller size."""
    sizes = []

    def fake(profile, provider, chunk, mode):
        sizes.append(len(chunk))
        if len(chunk) > 30:
            return {'code': 'TooBig'}
        return {'code': 'Ok',
                'tracepoints': [tp(p[0], 0, w) for w, p in enumerate(chunk)],
                'matchings': [{'legs': [leg((a[0], 44.401), (b[0], 44.401)) for a, b in zip(chunk, chunk[1:])]}]}
    monkeypatch.setattr(roads, '_match_request', fake)
    profile = SimpleNamespace(osrm_url='http://small.osrm', mapbox_token='')
    pts = [(-69.0 - 0.0002 * i, 44.4, 5, 1000.0 + 10 * i) for i in range(120)]
    positions, legs, info = roads.match_line(profile, 'osrm', pts, [True] * 120, '', [40])
    assert sizes[:3] == [100, 50, 25]
    assert all(n <= 25 for n in sizes[2:])
    assert len(legs) == 119 and info['errors'] == 0          # every step covered, none lost at a seam
    # The next load starts at the learned size: no TooBig round trip.
    sizes.clear()
    roads.match_line(profile, 'osrm', pts, [True] * 120, '', [40])
    assert sizes[0] == 25 and max(sizes) == 25
