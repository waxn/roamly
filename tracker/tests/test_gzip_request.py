"""GzipRequestMiddleware: compressed upload bodies from the Android app."""
import gzip
import json

from django.http import HttpResponse, JsonResponse
from django.test import RequestFactory, override_settings

from tracker.middleware import GzipRequestMiddleware


def _echo(request):
    # What a view sees: the decoded body and its declared length.
    return JsonResponse({
        'body': request.body.decode('utf-8'),
        'length': request.META.get('CONTENT_LENGTH'),
        'encoding': request.META.get('HTTP_CONTENT_ENCODING'),
    })


def _post(body, encoding='gzip', path='/api/push/batch/'):
    extra = {'HTTP_CONTENT_ENCODING': encoding} if encoding else {}
    return RequestFactory().post(path, data=body, content_type='application/json', **extra)


def test_gzip_body_reaches_the_view_decoded():
    payload = json.dumps([{'lat': 1.5, 'lon': 2.5}] * 50)
    resp = GzipRequestMiddleware(_echo)(_post(gzip.compress(payload.encode())))
    out = json.loads(resp.content)
    assert out['body'] == payload
    assert out['length'] == str(len(payload.encode()))
    assert out['encoding'] is None


def test_plain_body_is_untouched():
    payload = json.dumps({'lat': 1.5})
    resp = GzipRequestMiddleware(_echo)(_post(payload.encode(), encoding=None))
    assert json.loads(resp.content)['body'] == payload


def test_invalid_gzip_is_415_so_the_app_retries_rather_than_drops():
    resp = GzipRequestMiddleware(_echo)(_post(b'{"not": "gzip"}'))
    assert resp.status_code == 415


def test_truncated_gzip_is_415():
    whole = gzip.compress(json.dumps({'lat': 1.5}).encode() * 200)
    resp = GzipRequestMiddleware(_echo)(_post(whole[: len(whole) // 2]))
    assert resp.status_code == 415


@override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1024)
def test_decompressed_size_is_capped():
    bomb = gzip.compress(b'0' * 100_000)  # ~100 bytes on the wire
    assert len(bomb) < 1024
    resp = GzipRequestMiddleware(_echo)(_post(bomb))
    assert resp.status_code == 413


def test_api_responses_advertise_gzip_uploads():
    mw = GzipRequestMiddleware(lambda r: HttpResponse('ok'))
    api = mw(RequestFactory().get('/api/track/'))
    page = mw(RequestFactory().get('/map/'))
    assert api[GzipRequestMiddleware.ADVERTISE_HEADER] == 'gzip'
    assert GzipRequestMiddleware.ADVERTISE_HEADER not in page


def test_refusals_still_advertise():
    # The app reads the header off its own refused request to tell "this server
    # takes gzip but the body was bad" from "this server does not take gzip".
    resp = GzipRequestMiddleware(_echo)(_post(b'nope'))
    assert resp[GzipRequestMiddleware.ADVERTISE_HEADER] == 'gzip'
