"""Public links to one activity.

The token is the credential, as with LocationShare: whoever holds the link sees
that activity and nothing else of the account. Three rules keep it that way:

* Every public view starts from ``_active_share(token)`` and reaches data only
  through ``share.activity``. No id in a URL or query picks an activity.
* ``public_payload`` names each field it sends. Never hand a viewer the owner's
  payload with keys removed: a field added there later would leak.
* Photos have their own route, which checks that the photo belongs to the shared
  activity. A viewer never gets a /media/ URL, signed or not, because one would
  outlive the link.

Left out on purpose: notes, steps and calories, the clock times, the device,
what was cut or cropped away, earlier versions, and whose activity it is.
"""
import json
import logging
import re
import secrets
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_safe

from . import views
from .models import Activity, ActivityPhoto, ActivityShare
from .tz_utils import timezone_for_user, zone_name_for_point

logger = logging.getLogger(__name__)

EXPIRY_DAYS = (1, 7, 30)
_TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{43}')      # secrets.token_urlsafe(32)


# ── Owner ───────────────────────────────────────────────────────────────────

def _live(act):
    now = timezone.now()
    return next((s for s in act.shares.filter(revoked_at__isnull=True)
                 if s.expires_at is None or s.expires_at > now), None)


def _owner_payload(request, share):
    if share is None:
        return None
    return {
        'url': request.build_absolute_uri(f'/share/activity/{share.token}/'),
        'expires_at': share.expires_at.isoformat() if share.expires_at else None,
        'created_at': share.created_at.isoformat(),
    }


@login_required
@csrf_exempt
@require_http_methods(['GET', 'POST'])
def activity_share_api(request, activity_id):
    """GET: the activity's live link, or null. POST: make one, or change when the
    live one ends (``expires_in_days`` 1, 7, 30, or null for no end)."""
    act = views._get_activity(request, activity_id)
    if request.method == 'GET':
        if not act:
            return JsonResponse({'error': 'Not found'}, status=404)
        return JsonResponse({'share': _owner_payload(request, _live(act))})
    err = views._require_api_intent(request) or views._require_json(request)
    if err:
        return err
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        data = None
    days = data.get('expires_in_days') if isinstance(data, dict) else 'bad'
    if days is not None and (isinstance(days, bool) or days not in EXPIRY_DAYS):
        return JsonResponse({'error': 'Pick 1, 7 or 30 days, or no end date.'}, status=400)
    expires = timezone.now() + timedelta(days=days) if days else None
    with transaction.atomic():
        # One live link per activity, also when two requests arrive together.
        Activity.objects.select_for_update().get(pk=act.pk)
        share = _live(act)
        if share is None:
            share = ActivityShare.objects.create(
                activity=act, token=secrets.token_urlsafe(32), expires_at=expires)
        else:
            share.expires_at = expires
            share.save(update_fields=['expires_at'])
    return JsonResponse({'status': 'ok', 'share': _owner_payload(request, share)})


@login_required
@csrf_exempt
@require_http_methods(['POST'])
def activity_share_revoke_api(request, activity_id):
    """Turn the link off for good. Sharing again makes a different one."""
    err = views._require_api_intent(request)
    if err:
        return err
    act = views._get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    act.shares.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
    return JsonResponse({'status': 'ok', 'share': None})


# ── Public ──────────────────────────────────────────────────────────────────

def _active_share(token):
    # Nothing else is a token, and Postgres refuses to compare a NUL byte.
    if not _TOKEN_RE.fullmatch(token):
        return None
    share = (ActivityShare.objects.filter(token=token)
             .select_related('activity__device', 'activity__user').first())
    return share if share is not None and share.is_active else None


def _sealed(resp):
    """Not stored anywhere, so turning a link off takes effect at once; not
    indexed; and the token never travels in a Referer."""
    resp['Cache-Control'] = 'private, no-store'
    resp['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    resp['Referrer-Policy'] = 'no-referrer'
    return resp


def _gone():
    return _sealed(JsonResponse({'error': 'This link is no longer active.'}, status=404))


def _local_date(act, first):
    """The day it happened where it happened. ``first`` is ``[lon, lat]`` or None."""
    from zoneinfo import ZoneInfo
    try:
        name = zone_name_for_point(first[1], first[0]) if first else ''
        tz = ZoneInfo(name) if name else timezone_for_user(act.user_id)
    except Exception:
        tz = timezone_for_user(act.user_id)
    return act.start_time.astimezone(tz).date().isoformat()


def _relative(rows, t0):
    return [[None if t is None else t - t0 for t in seg] for seg in rows]


def public_payload(share):
    """Everything a viewer gets. Each field is named here, see the module docstring."""
    act = share.activity
    track = views._activity_track_payload(act)
    chart = track.get('chart') or {}
    t0 = int(act.start_time.timestamp())
    return {
        'activity': {
            'kind': act.kind,
            'title': act.title,
            'date': _local_date(act, track.get('start')),
            'elapsed_seconds': act.elapsed_seconds,
            'moving_seconds': act.moving_seconds,
            'distance_km': views._jf(act.distance_km),
            'avg_speed_kmh': views._jf(act.avg_speed_kmh),
            'max_speed_kmh': views._jf(act.max_speed_kmh),
            'elevation_gain_m': views._jf(act.elevation_gain_m),
            'ready': act.stats_computed_at is not None,
        },
        'track': {
            'segments': track.get('segments') or [],
            'speeds': track.get('speeds') or [],
            'elevations': track.get('elevations') or [],
            # Seconds from the start, so the clock times stay private.
            'times': _relative(track.get('times') or [], t0),
            'start': track.get('start'),
            'end': track.get('end'),
            'chart': {
                'times': _relative(chart.get('times') or [], t0),
                'speeds': chart.get('speeds') or [],
                'elevations': chart.get('elevations') or [],
                'coords': chart.get('coords') or [],
            },
        },
        'photos': [
            {
                'url': f'/share/activity/{share.token}/photo/{p.id}/full/',
                'thumbnail': f'/share/activity/{share.token}/photo/{p.id}/thumb/',
                'caption': p.caption,
            }
            for p in act.photos.all()
        ],
    }


@require_safe
def activity_share_view(request, token):
    """The public page: a shell that loads the payload below."""
    share = _active_share(token)
    return _sealed(render(request, 'tracker/activity_share.html',
                          {'invalid': share is None, 'token': token if share else ''},
                          status=200 if share else 404))


@require_safe
def activity_share_data_api(request, token):
    if views._rate_limited(request, 'actshare_data', 120, 300):
        return _sealed(JsonResponse({'error': 'Too many requests. Try again in a few minutes.'}, status=429))
    share = _active_share(token)
    if share is None:
        return _gone()
    return _sealed(JsonResponse(public_payload(share)))


@require_safe
def activity_share_photo(request, token, photo_id, size):
    if views._rate_limited(request, 'actshare_photo', 600, 300):
        return _sealed(HttpResponse(status=429))
    share = _active_share(token)
    if share is None:
        return _gone()
    photo = ActivityPhoto.objects.filter(pk=photo_id, activity_id=share.activity_id).first()
    f = photo and (photo.image if size == 'full' else photo.thumbnail or photo.image)
    if not f:
        return _gone()
    try:
        # Always JPEG: every stored photo was re-encoded as one.
        resp = FileResponse(f.storage.open(f.name, 'rb'), content_type='image/jpeg')
    except OSError:
        logger.warning('shared activity photo %s has no file', photo_id)
        return _gone()
    resp['X-Content-Type-Options'] = 'nosniff'
    return _sealed(resp)
