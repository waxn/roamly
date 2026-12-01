"""Points that came from a flight are not ground visits.

A single imported flight fix used to register its county as a visit: the
Achievements flight filter needed a run of fast fixes with displacement to
corroborate one, so a lone fix (or one with no speed at all) was credited, and
the Visits / overview aggregates read every stored label whatever device it
came from. The rules under test:

* a lone fix at cruise Doppler, or a fast one above any road, is flown;
* a fix inside a logged flight's own times is flown, whatever it reads;
* a 100 m/s train run is still credited, and one glitched Doppler reading in a
  longer run still does not cost a train ride;
* the imported-flight-tracks device is out of the visits payload, the overview
  place counts and the visited-cell fog, and out of the Achievements scan;
* a Flightradar24 KML through the generic importer lands under that device.
"""
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from tracker import achievement_tasks as at
from tracker.flight_points import FLIGHT_KML_DEVICE


def _feed(track, logged=None):
    """Run ``(seconds, lat, lon, speed[, alt])`` fixes through the filter; returns
    the fixes credited, in order."""
    got = []
    air = at._FlightFilter(got.append, logged)
    for row in track:
        t, lat, lon, spd = row[:4]
        alt = row[4] if len(row) > 4 else None
        air.add((t, lat), lat, lon, float(t), spd, alt)
    air.close()
    return [fix[0] for fix in got]


# ── The filter, no database ──────────────────────────────────────────────────

def test_a_lone_cruise_fix_is_not_a_visit():
    # Nothing before it and nothing after: no displacement to check, but nothing on
    # the ground reads 230 m/s on Doppler.
    assert _feed([(0, 44.8, -68.8, 230.0)]) == []


def test_a_lone_fix_after_a_long_gap_is_not_a_visit():
    ground = [(0, 44.0, -70.0, 0.0), (60, 44.0, -70.0, 0.0)]
    lone = [(20000, 46.0, -70.0, 240.0)]
    assert _feed(ground + lone) == [0, 60]


def test_a_fast_fix_above_any_road_is_flown():
    # 70 m/s alone is a train's speed, but not at 9,000 m.
    assert _feed([(0, 44.8, -68.8, 70.0, 9000.0)]) == []
    assert _feed([(0, 44.8, -68.8, 70.0, 80.0)]) == [0]


def test_a_slow_lone_fix_is_still_a_visit():
    # The filter is for flown fixes: a stationary one is a place you were.
    assert _feed([(0, 44.8, -68.8, 0.0)]) == [0]


def test_a_100ms_train_keeps_its_credit():
    track = [(60 * i, 44.0 + 0.054 * i, -70.0, 100.0) for i in range(30)]
    assert _feed(track) == [t for t, *_ in track]


def test_a_glitch_in_a_longer_run_does_not_cost_a_train_ride():
    track = [(60 * i, 44.0 + 0.03 * i, -70.0, 60.0) for i in range(10)]
    track[5] = (300, track[5][1], track[5][2], 180.0)
    assert _feed(track) == [t for t, *_ in track]


def test_a_fix_the_classifier_proved_was_flown_is_not_credited():
    # A small plane's 55 m/s is a fast car's: only the label (written on proof by
    # flight_evidence) says it was flown, and that is enough.
    got = []
    air = at._FlightFilter(got.append)
    air.add((0, 44.0), 44.0, -70.0, 0.0, 55.0, None, 'plane')
    air.add((60, 44.0), 44.0, -70.0, 60.0, 0.0, None, '')
    air.close()
    assert [f[0] for f in got] == [60]


def test_a_fix_inside_a_logged_flight_is_not_credited_whatever_it_reads():
    # No speed at all, as an imported CSV with only lat/lon/time would be.
    logged = ([1000.0], [5000.0])
    track = [(500, 44.0, -70.0, None), (2000, 45.0, -70.0, None), (3000, 46.0, -70.0, None),
             (6000, 47.0, -70.0, None)]
    assert _feed(track, logged) == [500, 6000]


def test_logged_flight_windows_merge_and_ignore_date_only_flights(django_user_model):
    from tracker.models import Flight
    user = django_user_model.objects.create_user('fw', password='pw-123456')
    base = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    assert at._logged_flight_windows(user) is None
    Flight.objects.create(user=user, date=base.date(), dep_iata='BGR', arr_iata='JFK',
                          dep_lat=44.8, dep_lon=-68.8, arr_lat=40.6, arr_lon=-73.8)
    assert at._logged_flight_windows(user) is None            # a date alone proves nothing
    Flight.objects.create(user=user, date=base.date(), dep_iata='BGR', arr_iata='JFK',
                          dep_lat=44.8, dep_lon=-68.8, arr_lat=40.6, arr_lon=-73.8,
                          actual_dep=base, actual_arr=base + timedelta(hours=1))
    Flight.objects.create(user=user, date=base.date(), dep_iata='JFK', arr_iata='LAX',
                          dep_lat=40.6, dep_lon=-73.8, arr_lat=33.9, arr_lon=-118.4,
                          actual_dep=base + timedelta(minutes=30), actual_arr=base + timedelta(hours=5))
    starts, ends = at._logged_flight_windows(user)
    assert starts == [base.timestamp()]
    assert ends == [(base + timedelta(hours=5)).timestamp()]


# ── Aggregates and the scan ──────────────────────────────────────────────────

def _fix(dev, lat, lon, ts, city, state, spd=None, alt=None):
    from tracker.models import Location
    loc = Location(device=dev, latitude=lat, longitude=lon, timestamp=ts)
    loc.speed, loc.altitude, loc.accuracy = spd, alt, 10.0
    loc.city, loc.state, loc.country, loc.country_code = city, state, 'United States', 'US'
    loc.save()      # not bulk_create: that leaves the PostGIS point NULL
    return loc


@pytest.mark.django_db
def test_visits_overview_and_fog_skip_the_imported_flight_device(django_user_model):
    from tracker.models import Device, Location
    from tracker import views

    user = django_user_model.objects.create_user('fv', password='pw-123456')
    phone = Device.objects.create(user=user, device_id='phone', name='Phone')
    flown = Device.objects.create(user=user, device_id=FLIGHT_KML_DEVICE, name='Imported flight tracks')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    _fix(phone, 44.5, -69.1, t, 'Waldo', 'Maine')
    _fix(flown, 41.0, -80.0, t + timedelta(hours=2), 'Ashtabula', 'Ohio', spd=230.0, alt=10000.0)

    qs = Location.objects.filter(device__user=user).exclude(city='')
    out = views._compute_visits_from_qs(qs)
    assert [c['city'] for c in out['cities']] == ['Waldo']
    assert [s['state'] for s in out['states']] == ['Maine']

    ov = views._compute_overview_from_qs(Location.objects.filter(device__user=user), user)
    assert ov['cities'] == 1 and ov['states'] == 1
    assert ov['total_points'] == 2          # the points are still the user's data

    cells = views._visited_cells(user)['cells']
    assert len(cells) // 3 == 1


@pytest.mark.django_db
def test_scan_credits_no_town_for_an_imported_flight_fix_or_a_logged_flight_fix(django_user_model):
    from tracker.models import AchievementSnapshot, Device, Flight

    user = django_user_model.objects.create_user('fs', password='pw-123456')
    phone = Device.objects.create(user=user, device_id='phone', name='Phone')
    flown = Device.objects.create(user=user, device_id=FLIGHT_KML_DEVICE, name='Imported flight tracks')
    t0 = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    # Home, for days.
    for d in range(3):
        for k in range(4):
            _fix(phone, 44.45, -69.10, t0 + timedelta(days=d, minutes=10 * k), 'Waldo', 'Maine', spd=0.0)
    # One imported flight fix over Ohio.
    _fix(flown, 41.0, -80.0, t0 + timedelta(days=1, hours=3), 'Ashtabula', 'Ohio', spd=230.0, alt=10000.0)
    # A phone fix over Kansas inside a logged flight, no speed on it.
    dep = t0 + timedelta(days=2, hours=2)
    Flight.objects.create(user=user, date=dep.date(), dep_iata='BGR', arr_iata='LAX',
                          dep_lat=44.8, dep_lon=-68.8, arr_lat=33.9, arr_lon=-118.4,
                          actual_dep=dep, actual_arr=dep + timedelta(hours=6))
    _fix(phone, 38.5, -98.0, dep + timedelta(hours=3), 'Salina', 'Kansas')

    at.compute_achievements(user.id)
    snap = AchievementSnapshot.objects.get(user=user)
    assert snap.status == 'done', snap.error
    assert snap.payload_json['metrics']['towns'] == 1
    assert snap.payload_json['metrics']['us_states'] == 1


@pytest.mark.django_db
def test_a_flightradar_kml_through_the_generic_importer_is_filed_as_a_flight(client, django_user_model):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from tracker.models import Device, Location

    user = django_user_model.objects.create_user('fk', password='pw-123456')
    client.force_login(user)
    # A KML whose header names the flight, as Flightradar24's does.
    kml = ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           '<name>UA123/UAL123</name><Folder><Placemark><name>2025-07-01T12:00:00Z</name>'
           '<TimeStamp><when>2025-07-01T12:00:00Z</when></TimeStamp>'
           '<Point><coordinates>-80.0,41.0,0</coordinates></Point></Placemark></Folder>'
           '</Document></kml>').encode()
    r = client.post('/api/import/kml/', {'file': SimpleUploadedFile('flight.kml', kml, 'application/vnd.google-earth.kml+xml')})
    assert r.status_code == 200, r.content
    assert r.json()['imported'] == 1
    assert Device.objects.get(user=user).device_id == FLIGHT_KML_DEVICE
    assert Location.objects.filter(device__user=user).count() == 1


@pytest.mark.django_db
def test_visits_overview_and_fog_skip_points_labelled_plane(django_user_model):
    from tracker.models import Device, Location
    from tracker import views

    user = django_user_model.objects.create_user('fp', password='pw-123456')
    phone = Device.objects.create(user=user, device_id='phone', name='Phone')
    t = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    _fix(phone, 44.5, -69.1, t, 'Waldo', 'Maine')
    over = _fix(phone, 41.0, -80.0, t + timedelta(hours=2), 'Ashtabula', 'Ohio', spd=55.0, alt=1500.0)
    Location.objects.filter(pk=over.pk).update(transport_mode='plane')

    qs = Location.objects.filter(device__user=user).exclude(city='')
    out = views._compute_visits_from_qs(qs)
    assert [c['city'] for c in out['cities']] == ['Waldo']
    ov = views._compute_overview_from_qs(Location.objects.filter(device__user=user), user)
    assert ov['cities'] == 1 and ov['total_points'] == 2
    assert len(views._visited_cells(user)['cells']) // 3 == 1


@pytest.mark.django_db
def test_scan_credits_no_town_for_a_fix_labelled_plane(django_user_model):
    from tracker.models import AchievementSnapshot, Device, Location

    user = django_user_model.objects.create_user('fq', password='pw-123456')
    phone = Device.objects.create(user=user, device_id='phone', name='Phone')
    t0 = datetime(2025, 7, 1, 12, 0, tzinfo=dt_timezone.utc)
    for d in range(3):
        for k in range(4):
            _fix(phone, 44.45, -69.10, t0 + timedelta(days=d, minutes=10 * k), 'Waldo', 'Maine', spd=0.0)
    over = _fix(phone, 41.0, -80.0, t0 + timedelta(days=1, hours=3), 'Ashtabula', 'Ohio', spd=40.0)
    Location.objects.filter(pk=over.pk).update(transport_mode='plane')

    at.compute_achievements(user.id)
    snap = AchievementSnapshot.objects.get(user=user)
    assert snap.status == 'done', snap.error
    assert snap.payload_json['metrics']['towns'] == 1
    assert snap.payload_json['metrics']['us_states'] == 1
