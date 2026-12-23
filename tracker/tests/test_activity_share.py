"""A public activity link opens that one activity and nothing else.

Each test here is one way a link could show more than it should: a field too
many, a place that was cropped or cut away, another activity's photo, a token
used somewhere else, or a link that still works after it was turned off.
"""
import json
import re
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import get_resolver
from django.utils import timezone

from tracker.models import (
    Activity, ActivityShare, APIKey, Device, HealthSample, LocationShare, UserProfile,
)
from tracker.tests.test_activity_edits import DEG_PER_M, SPEED, T0, _history, _lon_at, _ride
from tracker.tests.test_activity_photos import _add, _jpeg

pytestmark = pytest.mark.django_db
APP = {'HTTP_X_ROAMLY_CLIENT': 'app'}


@pytest.fixture(autouse=True)
def _env(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def owner(django_user_model):
    u = django_user_model.objects.create_user('sentinel_owner', password='pw-123456', email='sentinel@example.org')
    UserProfile.objects.get_or_create(user=u)
    return u


@pytest.fixture
def device(owner):
    return Device.objects.create(user=owner, device_id='sentinel-device', name='Sentinel Phone')


@pytest.fixture
def act(owner, device):
    a = _ride(owner, device)
    Activity.objects.filter(pk=a.pk).update(
        client_id='sentinel-client', title='Morning run', notes='sentinel notes')
    return Activity.objects.get(pk=a.pk)


@pytest.fixture
def mine(owner):
    c = Client()
    c.force_login(owner)
    return c


@pytest.fixture
def viewer():
    return Client()


def _post(client, url, body=None):
    return client.post(url, json.dumps(body or {}), content_type='application/json', **APP)


def _share(mine, act, **body):
    r = _post(mine, f'/api/activities/{act.id}/share/', body)
    assert r.status_code == 200, r.content
    return r.json()['share']['url'].rstrip('/').rsplit('/', 1)[1]


def _data(client, token):
    return client.get(f'/api/share/activity/{token}/')


def _coords(d):
    t = d['track']
    pts = [c for seg in t['segments'] for c in seg] + [c for seg in t['chart']['coords'] for c in seg]
    return pts + [t['start'], t['end']]


# ── What a viewer gets ───────────────────────────────────────────────────────

def test_payload_is_exactly_these_fields(mine, viewer, act):
    _add(mine, act, _jpeg())
    d = _data(viewer, _share(mine, act)).json()
    assert set(d) == {'activity', 'track', 'photos'}
    assert set(d['activity']) == {
        'kind', 'title', 'date', 'elapsed_seconds', 'moving_seconds', 'distance_km',
        'avg_speed_kmh', 'max_speed_kmh', 'elevation_gain_m', 'ready'}
    assert set(d['track']) == {'segments', 'speeds', 'elevations', 'times', 'start', 'end', 'chart'}
    assert set(d['track']['chart']) == {'times', 'speeds', 'elevations', 'coords'}
    assert [set(p) for p in d['photos']] == [{'url', 'thumbnail', 'caption'}]
    assert d['activity']['title'] == 'Morning run' and d['activity']['ready'] is True
    assert d['track']['segments'][0]


def test_nothing_of_the_owner_appears_in_the_page_or_the_data(mine, viewer, owner, device, act):
    HealthSample.objects.create(user=owner, kind='steps', start_time=T0, end_time=T0 + timedelta(seconds=600),
                                value=43210, source='sentinel-watch', external_id='sentinel-hc')
    _add(mine, act, _jpeg())
    token = _share(mine, act)
    data = _data(viewer, token).content.decode()
    page = viewer.get(f'/share/activity/{token}/').content.decode()
    for body in (data, page):
        for secret in ('sentinel', 'Sentinel', '43210', '/media/'):
            assert secret not in body, secret
    for key in ('client_id', 'device', 'revision', 'recorded_', 'cuts', 'pauses', 'health', 'notes', 'user'):
        assert key not in data, key
    # No clock time in either form: ISO, or seconds or milliseconds since 1970.
    assert not re.search(r'\d{4}-\d\d-\d\dT', data)
    assert str(int(T0.timestamp()))[:6] not in data
    times = [t for seg in json.loads(data)['track']['times'] for t in seg]
    assert min(times) >= 0 and max(times) <= 600


def test_public_page_has_no_owner_controls_or_scripts(mine, viewer, act):
    token = _share(mine, act)
    # Also for the owner, signed in: it is the viewer's page either way.
    for c in (viewer, mine):
        html = c.get(f'/share/activity/{token}/').content.decode()
        assert 'activity-share' in html
        for owner_only in ('activity-page', 'av-edit', 'av-delete', 'av-share', 'av-photo-add', 'av-light-remove',
                           '/api/activities/', '/gpx/', 'roamly-basemaps', 'data-activity', 'csrfmiddlewaretoken'):
            assert owner_only not in html, owner_only


def test_cropped_and_cut_places_never_appear(mine, viewer, device, act):
    # Ordinary tracking before, during and after, as on a real phone.
    _history(device, -600, 1200)
    at = lambda s: (T0 + timedelta(seconds=s)).isoformat()
    r = _post(mine, f'/api/activities/{act.id}/update/', {
        'start': at(100), 'end': at(500), 'cuts': [{'start': at(250), 'end': at(300)}]})
    assert r.status_code == 200, r.content
    d = _data(viewer, _share(mine, act)).json()
    slack = 3 * SPEED * DEG_PER_M       # smoothing may nudge a point by a little
    kept = [(_lon_at(100) - slack, _lon_at(250) + slack), (_lon_at(300) - slack, _lon_at(500) + slack)]
    lons = [c[0] for c in _coords(d)]
    assert len(lons) > 300
    assert all(any(a <= x <= b for a, b in kept) for x in lons)
    # Not even that there was more: the length is the cropped one.
    assert d['activity']['elapsed_seconds'] <= 400


def test_cropping_after_sharing_applies_to_the_open_link(mine, viewer, act):
    token = _share(mine, act)
    before = _data(viewer, token).json()
    _post(mine, f'/api/activities/{act.id}/update/', {
        'start': (T0 + timedelta(seconds=200)).isoformat(), 'end': act.end_time.isoformat()})
    after = _data(viewer, token).json()
    edge = _lon_at(200) - 3 * SPEED * DEG_PER_M
    assert min(c[0] for c in _coords(before)) < edge <= min(c[0] for c in _coords(after))


def test_history_only_activity_stays_inside_its_window(mine, viewer, owner, device):
    _history(device, -600, 1200)
    a = Activity.objects.create(user=owner, device=device, client_id='h', kind='run',
                                start_time=T0, end_time=T0 + timedelta(seconds=300))
    lons = [c[0] for c in _coords(_data(viewer, _share(mine, a)).json())]
    slack = 3 * SPEED * DEG_PER_M
    assert lons and -slack <= min(lons) and max(lons) <= _lon_at(300) + slack


def test_a_title_cannot_become_script(mine, viewer, act):
    Activity.objects.filter(pk=act.pk).update(title='</script><img src=x onerror=alert(1)>')
    token = _share(mine, act)
    r = _data(viewer, token)
    assert r['Content-Type'].startswith('application/json')
    assert 'onerror' not in viewer.get(f'/share/activity/{token}/').content.decode()


# ── What the token does not open ─────────────────────────────────────────────

def test_photos_of_any_other_activity_are_not_served(mine, viewer, owner, device, act, django_user_model):
    _add(mine, act, _jpeg())
    other = Activity.objects.create(user=owner, device=device, client_id='o', start_time=T0, end_time=T0)
    _add(mine, other, _jpeg())
    stranger = django_user_model.objects.create_user('someone', password='pw-123456')
    sc = Client()
    sc.force_login(stranger)
    theirs = Activity.objects.create(user=stranger, client_id='s', start_time=T0, end_time=T0,
                                     device=Device.objects.create(user=stranger, device_id='s'))
    _add(sc, theirs, _jpeg())
    token = _share(mine, act)
    own = act.photos.get()
    for size in ('full', 'thumb'):
        r = viewer.get(f'/share/activity/{token}/photo/{own.id}/{size}/')
        assert r.status_code == 200 and r['Content-Type'] == 'image/jpeg' and r['X-Content-Type-Options'] == 'nosniff'
        for p in (other.photos.get(), theirs.photos.get()):
            assert viewer.get(f'/share/activity/{token}/photo/{p.id}/{size}/').status_code == 404
    # Nor does having opened the link unlock the file itself.
    assert viewer.get(f'/media/{own.image.name}').status_code == 404
    assert viewer.get(f'/media/{own.thumbnail.name}').status_code == 404


def test_opening_a_link_opens_no_owner_endpoint(mine, viewer, act):
    token = _share(mine, act)
    assert _data(viewer, token).status_code == 200
    viewer.get(f'/share/activity/{token}/')
    assert 'sessionid' not in viewer.cookies
    urls = [f'/api/activities/{act.id}/{x}' for x in ('', 'track/', 'gpx/', 'versions/', 'share/')] + [
        '/api/activities/', '/api/shares/', '/api/journals/', '/activities/', f'/activities/{act.id}/']
    for url in urls:
        for extra in ({}, {'HTTP_AUTHORIZATION': f'Bearer {token}'}):
            r = viewer.get(url, **extra)
            assert r.status_code in (301, 302, 401, 403, 404), (url, r.status_code)
            assert b'Morning run' not in r.content
        assert b'Morning run' not in viewer.get(f'{url}?token={token}').content
    for url in ('update/', 'delete/', 'share/', 'share/revoke/', 'photos/'):
        assert _post(viewer, f'/api/activities/{act.id}/{url}').status_code in (302, 401, 403, 404)
    assert Activity.objects.filter(pk=act.pk, title='Morning run').exists()


def test_the_token_works_on_no_other_token_route(mine, viewer, owner, act):
    """Every URL in the app that takes a token, tried with this one."""
    token = _share(mine, act)
    tried = 0
    for name, (possibilities, _pat, defaults, _conv) in (
            (n, v) for n in get_resolver('tracker.urls').reverse_dict.keys() if isinstance(n, str)
            for v in get_resolver('tracker.urls').reverse_dict.getlist(n)):
        for path, params in possibilities:
            if not any(p in ('token', 'slug', 'key', 'code', 'uidb64') for p in params) or name.startswith('activity_share'):
                continue
            url = '/' + path % {p: token if p in ('token', 'slug', 'key', 'code', 'uidb64') else 1 for p in params}
            tried += 1
            for r in (viewer.get(url), _post(viewer, url)):
                assert b'Morning run' not in r.content and b'segments' not in r.content, url
    assert tried >= 5


def test_location_and_activity_links_are_not_interchangeable(mine, viewer, owner, device, act):
    token = _share(mine, act)
    loc = LocationShare.objects.create(user=owner, token='loc-token-1', device=device)
    assert viewer.get(f'/api/share/{loc.token}/data/').status_code == 200
    assert _data(viewer, loc.token).status_code == 404
    assert viewer.get(f'/share/activity/{loc.token}/').status_code == 404
    assert viewer.get(f'/api/share/{token}/data/').status_code == 404
    assert viewer.get(f'/share/{token}/').status_code == 404


def test_an_api_key_is_not_a_link(mine, viewer, owner, act):
    _share(mine, act)
    key = APIKey.objects.create(user=owner, name='k')
    assert _data(viewer, key.key).status_code == 404


@pytest.mark.parametrize('bad', ['1', 'x' * 43, '%00', '..', "' OR 1=1 --", 'None', 'null'])
def test_guessed_tokens_get_nothing(mine, viewer, act, bad):
    _share(mine, act)
    assert viewer.get(f'/api/share/activity/{bad}/').status_code == 404


def test_viewers_can_only_read(mine, viewer, act):
    _add(mine, act, _jpeg())
    token = _share(mine, act)
    pid = act.photos.get().id
    for url in (f'/share/activity/{token}/', f'/api/share/activity/{token}/',
                f'/share/activity/{token}/photo/{pid}/full/'):
        for method in ('post', 'put', 'patch', 'delete'):
            assert getattr(viewer, method)(url).status_code in (403, 405)


# ── When a link stops ────────────────────────────────────────────────────────

def _everything_is_gone(viewer, token, pid):
    for url in (f'/share/activity/{token}/', f'/api/share/activity/{token}/',
                f'/share/activity/{token}/photo/{pid}/full/', f'/share/activity/{token}/photo/{pid}/thumb/'):
        r = viewer.get(url)
        assert r.status_code == 404 and b'Morning run' not in b''.join(r) and 'no-store' in r['Cache-Control'], url


@pytest.mark.parametrize('how', ['revoke', 'expire', 'deactivate', 'delete'])
def test_a_link_stops_at_once_everywhere(mine, viewer, owner, act, how):
    _add(mine, act, _jpeg())
    pid = act.photos.get().id
    token = _share(mine, act)
    # Warm every cache first.
    assert _data(viewer, token).status_code == 200
    assert viewer.get(f'/share/activity/{token}/photo/{pid}/full/').status_code == 200
    if how == 'revoke':
        assert _post(mine, f'/api/activities/{act.id}/share/revoke/').json()['share'] is None
    elif how == 'expire':
        ActivityShare.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    elif how == 'deactivate':
        owner.is_active = False
        owner.save()
    else:
        assert _post(mine, f'/api/activities/{act.id}/delete/').status_code == 200
    _everything_is_gone(viewer, token, pid)
    if how == 'revoke':
        # Sharing again makes a different link; the old one stays dead.
        assert _share(mine, act) != token
        _everything_is_gone(viewer, token, pid)


def test_a_removed_photo_leaves_the_link(mine, viewer, act):
    _add(mine, act, _jpeg())
    pid = act.photos.get().id
    token = _share(mine, act)
    _post(mine, f'/api/activities/photos/{pid}/delete/')
    assert _data(viewer, token).json()['photos'] == []
    assert viewer.get(f'/share/activity/{token}/photo/{pid}/full/').status_code == 404


def test_responses_are_not_stored_indexed_or_referred(mine, viewer, act):
    _add(mine, act, _jpeg())
    token = _share(mine, act)
    for url in (f'/share/activity/{token}/', f'/api/share/activity/{token}/',
                f'/share/activity/{token}/photo/{act.photos.get().id}/thumb/'):
        r = viewer.get(url)
        assert 'no-store' in r['Cache-Control'] and 'noindex' in r['X-Robots-Tag']
        assert r['Referrer-Policy'] == 'no-referrer'


# ── Making one ───────────────────────────────────────────────────────────────

def test_one_link_per_activity_and_its_end_can_change(mine, act):
    url = f'/api/activities/{act.id}/share/'
    assert mine.get(url).json() == {'share': None}
    token = _share(mine, act)
    assert len(token) >= 43
    assert _share(mine, act, expires_in_days=7) == token
    left = ActivityShare.objects.get().expires_at - timezone.now()
    assert timedelta(days=6, hours=23) < left <= timedelta(days=7)
    _share(mine, act)
    assert ActivityShare.objects.get().expires_at is None
    for bad in (0, -1, 2, True, '7', 1e9, [7]):
        assert _post(mine, url, {'expires_in_days': bad}).status_code == 400


def test_a_stranger_cannot_share_or_unshare(act, mine, django_user_model):
    token = _share(mine, act)
    c = Client()
    c.force_login(django_user_model.objects.create_user('nosy', password='pw-123456'))
    assert c.get(f'/api/activities/{act.id}/share/').status_code == 404
    assert _post(c, f'/api/activities/{act.id}/share/').status_code == 404
    assert _post(c, f'/api/activities/{act.id}/share/revoke/').status_code == 404
    assert _data(Client(), token).status_code == 200


def test_another_site_cannot_create_a_link(mine, act):
    # A cross-site form post carries the cookie but not the app's headers.
    r = mine.post(f'/api/activities/{act.id}/share/', 'x=1', content_type='application/x-www-form-urlencoded')
    assert r.status_code in (400, 403, 415)
    assert not ActivityShare.objects.exists()


def test_links_are_not_in_the_backup(mine, owner, act):
    from tracker.backup_tasks import _build_activities_data
    token = _share(mine, act)
    assert token not in json.dumps(_build_activities_data(owner), default=str)
