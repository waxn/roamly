"""Telling a flight from a fast drive or a fast train, from a point's neighbours.

The bug: a flight in a small plane and one in an airliner both crossed roads, and
the fixes over them came out as ground points — counted as county visits and as
the max ground speed. A small plane's 50-70 m/s is a fast car, a train's
80-100 m/s is a slow airliner, and a phone in the air logs sparsely and re-logs
its last position at speed 0, so no single fix or speed can say. The rules:

* speed and being off the roads are not proof (every train is both);
* proof is a logged flight's times, cruise speed on Doppler *and* displacement,
  height above any road, or an altitude hump with climbs and descents plus
  airports at both ends;
* roads can veto the medium evidence (a car in the mountains), never overrule
  the strong;
* a hole in the track and the repeats in it do not end a flight.

No database: `flight_evidence` is plain Python over fixes.
"""
from tracker import flight_evidence as fe

LAT0, LON0 = 44.0, -70.0
M_PER_DEG = 111195.0


def _track(speed, seconds, step=10, alt=None, lat0=LAT0, t0=0, doppler=True):
    """A northbound run: ``(epoch, lat, lon, alt, acc, speed)`` every `step` s.
    `alt(t)` gives the altitude `t` seconds in."""
    out = []
    for k in range(seconds // step + 1):
        t = k * step
        lat = lat0 + speed * t / M_PER_DEG
        out.append((t0 + t, lat, LON0, alt(t) if alt else None, 5.0, speed if doppler else None))
    return out


def _flight_alt(total, climb_s=600, top=1600.0, base=100.0):
    """Up, along, down — the shape a road never makes."""
    def alt(t):
        if t < climb_s:
            return base + (top - base) * t / climb_s
        if t > total - climb_s:
            return base + (top - base) * (total - t) / climb_s
        return top
    return alt


def _airports_at_ends(track):
    ends = {(track[0][1], track[0][2]), (track[-1][1], track[-1][2])}
    return lambda lat, lon: (lat, lon) in ends


def test_a_small_plane_crossing_roads_is_flown():
    # 55 m/s, up to 1,600 m and back, airstrip at both ends, and a road under it
    # now and then: still the plane the user was in.
    tr = _track(55.0, 2400, alt=_flight_alt(2400))
    mask, why = fe.flown_mask(tr, road_check=lambda pts: 0.15, airport_check=_airports_at_ends(tr))
    assert all(mask)
    assert list(why.values())[0] == ['profile', 'airports']


def test_a_small_plane_with_no_altitude_is_not_guessed_at():
    # Speed alone is a fast car on an unlimited road; without an altitude, a
    # logged flight or an airport it stays as it was.
    tr = _track(55.0, 2400)
    mask, _ = fe.flown_mask(tr, road_check=lambda pts: 0.0)
    assert not any(mask)


def test_a_small_plane_in_a_logged_flights_times_is_flown():
    tr = _track(55.0, 1200)
    mask, why = fe.flown_mask(tr, logged_at=lambda ep: 0 <= ep <= 1200)
    assert all(mask) and 'logged' in list(why.values())[0]
    mask, _ = fe.flown_mask(tr, logged_at=lambda ep: False)
    assert not any(mask)


def test_an_airliner_with_a_hole_in_the_track_is_one_flight():
    # 230 m/s, then the phone goes quiet for 20 minutes and re-logs its last
    # position at speed 0, then wakes up still at cruise speed.
    a = _track(230.0, 600)
    last = a[-1]
    quiet = [(last[0] + 60 * k, last[1], last[2], last[3], 5.0, 0.0) for k in range(1, 20)]
    resume_t = last[0] + 20 * 60
    resume_lat = last[1] + 230.0 * 20 * 60 / M_PER_DEG
    b = [(resume_t + 10 * k, resume_lat + 230.0 * 10 * k / M_PER_DEG, LON0, None, 5.0, 230.0)
         for k in range(60)]
    tr = a + quiet + b
    mask, _ = fe.flown_mask(tr)
    assert all(mask), 'the repeats in the hole are in the air too'


def test_a_lone_cruise_fix_is_flown_but_a_lone_fast_one_is_not():
    assert fe.flown_mask([(0, 44.8, -68.8, None, 5.0, 230.0)])[0] == [True]
    assert fe.flown_mask([(0, 44.8, -68.8, 80.0, 5.0, 70.0)])[0] == [False]
    assert fe.flown_mask([(0, 44.8, -68.8, 9000.0, 5.0, 70.0)])[0] == [True]


def test_a_fast_train_off_every_road_is_not_a_flight():
    # 90 m/s for an hour from one airport's station to another's (CDG to Lyon-St
    # Exupéry is exactly this), nothing underneath it on the road network.
    tr = _track(90.0, 3600, alt=lambda t: 200.0 + 0.5 * t / 60)
    mask, _ = fe.flown_mask(tr, road_check=lambda pts: 0.0, airport_check=lambda a, b: True)
    assert not any(mask)


def test_a_car_in_the_mountains_is_vetoed_by_the_road():
    # 42 m/s (150 km/h) up and over a pass: a hump and steep grades, but on a road.
    def alt(t):
        return 400.0 + (1200.0 * t / 600 if t < 600 else 1200.0 * (1200 - t) / 600)
    tr = _track(42.0, 1200, alt=alt)
    mask, _ = fe.flown_mask(tr, road_check=lambda pts: 0.95, airport_check=lambda a, b: False)
    assert not any(mask)
    # With no road data to say so, a hump that fast with plane-rate climbs stands:
    # unknown is not a veto (and is not evidence either, which is why a track with
    # no altitude at all is left alone).
    mask, _ = fe.flown_mask(tr, road_check=lambda pts: None, airport_check=lambda a, b: False)
    assert all(mask)
    # Slower than any road sustains is not enough of a profile.
    slow = _track(34.0, 1200, alt=alt)
    assert not any(fe.flown_mask(slow, road_check=lambda pts: None)[0])


def test_roads_never_overrule_strong_evidence():
    tr = _track(230.0, 600)
    mask, _ = fe.flown_mask(tr, road_check=lambda pts: 1.0)
    assert all(mask)


def test_a_motorway_at_speed_is_not_a_flight():
    tr = _track(36.0, 3600, alt=lambda t: 50.0 + 5.0 * ((t // 60) % 2))
    mask, _ = fe.flown_mask(tr, road_check=lambda pts: 0.97, airport_check=lambda a, b: False)
    assert not any(mask)


def test_the_takeoff_roll_and_landing_rollout_are_part_of_the_flight():
    cruise = _track(60.0, 1200, t0=100, lat0=LAT0 + 0.05)
    roll_up = [(60, LAT0 + 0.040, LON0, None, 5.0, 14.0), (80, LAT0 + 0.043, LON0, None, 5.0, 30.0)]
    taxi = [(0, LAT0, LON0, None, 5.0, 5.0), (30, LAT0 + 0.0003, LON0, None, 5.0, 6.0)]
    tr = taxi + roll_up + cruise
    mask, _ = fe.flown_mask(tr, logged_at=lambda ep: 100 <= ep <= 1300)
    assert mask[:2] == [False, False], 'taxiing is on the ground'
    assert mask[2] and mask[3], 'the roll belongs to the flight'
    assert all(mask[2:])


def test_a_drive_is_untouched():
    tr = _track(22.0, 1800)
    mask, why = fe.flown_mask(tr, logged_at=lambda ep: False, road_check=lambda pts: 0.9)
    assert not any(mask) and why == {}


def test_a_repeat_after_landing_does_not_extend_the_flight():
    # Two identical fixes at speed 0 on the ground, long after the flight.
    tr = _track(230.0, 300) + [(5000, 60.0, LON0, None, 5.0, 0.0), (5060, 60.0, LON0, None, 5.0, 0.0)]
    mask, _ = fe.flown_mask(tr)
    assert all(mask[:-2]) and not any(mask[-2:])


def test_imported_history_with_no_doppler_is_flown_on_displacement():
    tr = _track(230.0, 600, doppler=False)
    assert all(fe.flown_mask(tr)[0])


def test_a_teleport_out_and_back_is_not_a_flight():
    # One glitched fix 150 km away between two honest ones: two fast hops, but the
    # straight line across them goes nowhere.
    tr = [(0, 44.0, -70.0, None, 5.0, None), (10, 45.35, -70.0, None, 5.0, None),
          (20, 44.0001, -70.0, None, 5.0, None), (30, 44.0002, -70.0, None, 5.0, None)]
    assert not any(fe.flown_mask(tr)[0])
