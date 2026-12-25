"""Window / middle / aisle guessed from the seat letter and the aircraft type."""
import json

import pytest
from django.contrib.auth.models import User

from tracker.seat_layout import seat_type


@pytest.mark.parametrize('seat, model, cls, want', [
    ('12A', 'Boeing 737-800', '', 'window'),
    ('12B', 'Boeing 737 MAX 8', 'economy', 'middle'),
    ('12C', 'Airbus A320neo', '', 'aisle'),
    ('030F', 'Airbus A321XLR', '', 'window'),       # boarding passes pad the row
    ('8C', 'Airbus A220-300', '', 'aisle'),
    ('8B', 'Airbus A220-300', '', ''),              # no B on an A220: layout doesn't fit
    ('15F', 'Embraer ERJ-175', '', 'window'),
    ('40E', 'Boeing 787-9 Dreamliner', '', 'middle'),
    ('40G', 'B789', '', 'aisle'),
    ('50K', 'Airbus A350-900', '', 'window'),
    ('31E', 'Airbus A330-300', '', 'middle'),
    ('31H', 'Airbus A330-900neo', '', 'aisle'),
    ('44J', 'Boeing 777-300ER', '', 'middle'),
    ('60G', 'Airbus A380-800', '', 'aisle'),
    ('2F', 'Boeing 737-800', 'first', 'window'),
    ('2C', 'Boeing 737-800', 'first', 'aisle'),
    ('5L', 'Boeing 787-9', 'business', 'window'),
    ('22C', 'Boeing 787-9', 'premium', ''),          # premium economy varies too much
    ('12A', 'Boeing 767-300', '', ''),               # no dependable layout
    ('12A', '', '', ''),
    ('', 'Boeing 737-800', '', ''),
])
def test_guess(seat, model, cls, want):
    assert seat_type(seat, model, cls) == want


FLIGHT = {'flight_number': 'UA123', 'date': '2026-12-20', 'dep_iata': 'SFO', 'arr_iata': 'DEN',
          'seat': '12A', 'aircraft_model': 'Boeing 737-800'}


def _post(client, url, body):
    return client.post(url, json.dumps(body), content_type='application/json')


@pytest.fixture
def user_client(client):
    client.force_login(User.objects.create_user('seats', password='pw-seats-1'))
    return client


@pytest.mark.django_db
def test_a_saved_flight_gets_its_seat_type(user_client):
    r = _post(user_client, '/api/flights/', FLIGHT)
    assert r.status_code == 200, r.content
    assert r.json()['flight']['seat_type'] == 'window'


@pytest.mark.django_db
def test_a_chosen_seat_type_is_never_overridden(user_client):
    f = _post(user_client, '/api/flights/', {**FLIGHT, 'seat_type': 'aisle'}).json()['flight']
    assert f['seat_type'] == 'aisle'
    f = _post(user_client, f"/api/flights/{f['id']}/update/", {**FLIGHT, 'seat': '14C', 'seat_type': 'aisle'}).json()['flight']
    assert f['seat_type'] == 'aisle'


@pytest.mark.django_db
def test_a_guess_follows_a_changed_seat(user_client):
    f = _post(user_client, '/api/flights/', FLIGHT).json()['flight']
    assert f['seat_type'] == 'window'
    # The form sends the guessed type back with the new seat.
    f = _post(user_client, f"/api/flights/{f['id']}/update/", {**FLIGHT, 'seat': '12B', 'seat_type': 'window'}).json()['flight']
    assert f['seat_type'] == 'middle'
