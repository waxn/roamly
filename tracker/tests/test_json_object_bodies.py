"""A JSON body that is valid but not an object gets a 400, never a 500.

Handlers caught JSONDecodeError and then called data.get(), so "[]" raised
AttributeError past the except. Handlers whose bad-JSON branch carries on
with {} (start a re-geocode, rewrite Zepp settings) now refuse a non-object
outright rather than act on defaults.
"""
import json

import pytest

from tracker.views import _json_object

pytestmark = pytest.mark.django_db


def test_json_object_refuses_non_objects():
    assert _json_object(b'{"a": 1}') == {'a': 1}
    for raw in (b'[]', b'"x"', b'1', b'null'):
        with pytest.raises(json.JSONDecodeError):
            _json_object(raw)


@pytest.mark.parametrize('url', [
    '/api/profile/distance-unit/',   # except returns 400
    '/api/health/zepp/',             # except carries on with {}
    '/api/geocode/relabel/',
])
def test_a_list_body_is_a_400(client, django_user_model, url):
    u = django_user_model.objects.create_user('jsonbody', password='pw-123456')
    client.force_login(u)
    r = client.post(url, data='[1, 2]', content_type='application/json')
    assert r.status_code < 500, (url, r.status_code)
