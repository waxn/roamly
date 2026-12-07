"""Location imports: bad rows are skipped and counted, counts are honest."""
import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from tracker.models import Location

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user('importer', password='pw-123456')


def _post(client, user, kind, name, content):
    client.force_login(user)
    return client.post(f'/api/import/{kind}/', {'file': SimpleUploadedFile(name, content.encode())})


CSV = """latitude,longitude,timestamp
50.1,8.1,2024-05-01T10:00:00Z
50.2,8.2,
50.3,8.3,not-a-time
nan,8.4,2024-05-01T10:03:00Z
95,8.5,2024-05-01T10:04:00Z
50.6,inf,2024-05-01T10:05:00Z
50.7,8.7,2024-05-01T10:06:00Z
"""


def test_csv_skips_and_counts_bad_rows_and_never_invents_a_time(client, user, monkeypatch):
    calls = []
    monkeypatch.setattr('tracker.views.ensure_auto_geocode', lambda uid: calls.append(('geo', uid)))
    monkeypatch.setattr('tracker.views._bust_user_cache', lambda uid: calls.append(('bust', uid)))
    r = _post(client, user, 'csv', 'a.csv', CSV)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body['imported'] == 2 and body['errors'] == 5
    assert Location.objects.count() == 2
    assert ('geo', user.id) in calls and ('bust', user.id) in calls

    # The same file again adds nothing, and says so.
    body = _post(client, user, 'csv', 'a.csv', CSV).json()
    assert body['imported'] == 0 and Location.objects.count() == 2


def test_gpx_point_without_time_is_an_error(client, user):
    gpx = ('<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
           '<trkpt lat="1" lon="2"><time>2024-05-01T10:00:00Z</time></trkpt>'
           '<trkpt lat="1.1" lon="2.1"></trkpt>'
           '</trkseg></trk></gpx>')
    body = _post(client, user, 'gpx', 'a.gpx', gpx).json()
    assert body['imported'] == 1 and body['errors'] == 1


def test_takeout_bad_values_are_errors_not_500(client, user):
    doc = {'locations': [
        {'latitudeE7': 501000000, 'longitudeE7': 81000000, 'timestamp': '2024-05-01T10:00:00Z'},
        {'latitudeE7': 'abc', 'longitudeE7': 81000000, 'timestamp': '2024-05-01T10:01:00Z'},
        'not-a-dict',
        {'latitudeE7': 502000000, 'longitudeE7': 82000000},
    ]}
    r = _post(client, user, 'json', 'a.json', json.dumps(doc))
    assert r.status_code == 200, r.content
    assert r.json()['imported'] == 1 and r.json()['errors'] == 3


def test_a_refused_chunk_costs_only_its_bad_rows(client, user, monkeypatch):
    from tracker import views
    real = Location.objects.bulk_create

    def picky(rows, **kw):
        if any(r.latitude == 50.2 for r in rows):
            raise views.DataError('bad row')
        return real(rows, **kw)

    monkeypatch.setattr(Location.objects, 'bulk_create', picky)
    csv = "latitude,longitude,timestamp\n50.1,8.1,2024-05-01T10:00:00Z\n50.2,8.2,2024-05-01T10:01:00Z\n"
    r = _post(client, user, 'csv', 'a.csv', csv)
    assert r.status_code == 200 and r.json()['imported'] == 1 and r.json()['errors'] == 1
