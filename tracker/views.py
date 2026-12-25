import base64
import csv
import hashlib
import zlib
import io
import json
import secrets
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
import contextvars
import urllib.parse
import urllib.request

import requests
from .scheduler_utils import db_thread
from .track_thin import thin_points
from collections import defaultdict, Counter
from contextlib import contextmanager
from datetime import datetime, date, time as dt_time, timedelta, timezone as dt_timezone
from itertools import groupby

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.db.models import (
    Count, Min, Max, Avg, Q, Value, F,
    IntegerField, FloatField,
)
from django.db.models.functions import Coalesce, Cast, Round, TruncDate
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404, JsonResponse, HttpResponse, QueryDict, StreamingHttpResponse
from django.template.loader import render_to_string

from .net_utils import client_ip, validate_outbound_url, validate_outbound_host, OutboundURLError
from django.shortcuts import render, redirect, get_object_or_404, resolve_url
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DataError, IntegrityError, connection, transaction
from django.contrib.staticfiles import finders

from .forms import SignUpForm, APIKeyForm
from .models import (
    Device, Location, APIKey, Adventure, POI, BackupConfig,
    UserProfile, ADVENTURE_PLACE_CATEGORIES,
    AdventureMember, AdventureBlurb, AdventureBlurbPhoto, AdventureMilestone, AdventureComment,
    AdventureDayNote, AdventureDayPhoto,
    SiteStat, JournalEntry, JournalPhoto, Visit, CustomPlace, SiteConfig, StatsSnapshot, AchievementSnapshot,
    DismissedSuggestion, PlannedStop, KnownDevice, TOTPBackupCode,
    LocationShare, LocationShareGrant, LocationShareView,
    InferredLocation, EditBatch, TrashedLocation, RoadSegment, Boundary, ROADS_AVAILABLE_CACHE_KEY,
    RailSegment, RailStation, DismissedSubwayGap, SUBWAY_AVAILABLE_CACHE_KEY,
    DownloadedRegion, HealthSample, HealthWorkout, HEALTH_KINDS,
    Activity, ACTIVITY_KINDS, ActivityTrack, ActivityVersion, ActivityPhoto,
    FamilyCircle, FamilyMembership, FamilyPlace, FamilyPlaceAlert,
    CellSample, CELL_RATS, CELL_ROLES,
    HardwareTracker, Flight, FLIGHT_SEAT_CLASSES, FLIGHT_SEAT_TYPES, FLIGHT_REASONS,
)
from .email_utils import email_enabled, gen_code, send_code_email, send_invite_email, send_password_reset_email, send_contact_email
from .dwell_utils import bridges_gap, credit_gap, credit_gap_in_place
from .flight_points import exclude_flight_import, FLIGHT_KML_DEVICE
from .tz_utils import aware_local
from . import cell_utils
from . import json_body
from .journal_lock import journal_unlock_required
from .layouts import layout_templates
from . import activity_track
from . import health_calc
from .image_utils import resize_image, resize_photo
from .media_cleanup import delete_file, delete_user_and_media
from . import geoip_utils
from .geocoding_tasks import start_geocoding, get_status as get_geocoding_status, stop_geocoding, ensure_auto_geocode
from .family_tasks import ensure_family_geofence_check
from .poi_tasks import start_poi_download, get_poi_status, stop_poi_download
from .appearance import sanitize as sanitize_appearance
from .backup_tasks import (
    PROFILE_BACKUP_FLAGS, _build_profile_data,
    test_s3_connection, run_backup_now, get_backup_status, stop_backup_now,
    build_backup_zip, _backup_tmp_dir,
    _build_adventures_data, _build_journals_data, _build_custom_places_data,
    _build_health_workouts_data,
    _build_activities_data,
    _build_family_data,
    _build_trip_blogs_data,
    _build_flights_data,
    _build_edit_batches_data,
    _build_device_overlaps_data,
)

logger = logging.getLogger(__name__)


_CACHE_GEN_TTL = 86400 * 30
# How long the coarse generation is allowed to lag the fine one.
_SLOW_GEN_DEBOUNCE_S = 600


def _bust_user_cache(user_id, force_slow=False):
    """Invalidate this user's cached API responses.

    Two generations, because one number could not serve both jobs.

    ``cache_gen`` is bumped here on **every** GPS push — a phone tracking at 30s
    does that ~2,900 times a day — which is right for point-level responses
    (track, locations, tiles) where a stale answer is a visibly missing dot.

    It was wrong for the aggregates. stats, visits, distance, countries, places,
    yearly and transport all keyed on the same number, so for anyone actively
    tracking their cache **never survived long enough to be hit even once**: every
    request recomputed. StatsSnapshot and fog_api both already sidestep cache_gen
    for exactly this reason, but only the all-time unfiltered views get a
    snapshot — pick any date range or device and you fall through to the
    permanently-cold live path.

    ``cache_gen_slow`` therefore moves at most once every _SLOW_GEN_DEBOUNCE_S.
    A ten-minute-stale aggregate is fine; a permanently cold one is not.
    ``force_slow`` bumps it regardless, for a change no aggregate may lag behind
    (a bulk delete of history).

    The bump is cache.incr under a cache.add, not get-then-set: the old
    read-modify-write meant two devices pushing at once could read the same value
    and write the same increment, losing a bump — and a lost bump is a stale
    response served as fresh. _rate_limited already uses this shape.
    """
    key = f"cache_gen:{user_id}"
    try:
        cache.add(key, 0, _CACHE_GEN_TTL)
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, _CACHE_GEN_TTL)
    except Exception:
        return

    # Coarse generation: bump at most once per debounce window.
    if cache.add(f"cache_gen_slow_lock:{user_id}", 1, _SLOW_GEN_DEBOUNCE_S) or force_slow:
        slow = f"cache_gen_slow:{user_id}"
        try:
            cache.add(slow, 0, _CACHE_GEN_TTL)
            cache.incr(slow)
        except ValueError:
            cache.set(slow, 1, _CACHE_GEN_TTL)
        except Exception:
            pass


def _slow_gen(user_id):
    """Coarse cache generation for whole-history aggregates (see _bust_user_cache)."""
    return cache.get(f"cache_gen_slow:{user_id}", 0)


def _bust_health_cache(user_id):
    """Increment the per-user *health* cache generation.

    Deliberately a separate counter from cache_gen. A phone pushing GPS every 30
    seconds bumps cache_gen constantly, and health data cannot possibly change
    because a location arrived — sharing the counter would mean the health cache
    never survives long enough to hit. The converse matters just as much: a
    health sync must not bump cache_gen either, or it would evict every cached
    track, tile, distance and locations response several times a day for a
    feature that changed none of them. Same reasoning that keeps fog:{user} and
    StatsSnapshot off cache_gen.
    """
    key = f"health_gen:{user_id}"
    val = (cache.get(key) or 0) + 1
    cache.set(key, val, timeout=86400 * 30)


def _bust_activity_cache(user_id):
    """Increment the per-user *activity* cache generation.

    A third counter, for the same reason health has its own. An activity list is
    derived from GPS, so sharing cache_gen looks defensible right up until you
    notice a tracking phone bumps it every 30 seconds — the list would never
    survive long enough to be hit. And the converse: saving a ride must not evict
    every cached track, tile and distance response, none of which it changed.

    Only the list needs a counter at all. The detail and track responses are
    content-addressed on stats_computed_at / stats_point_count, so they
    invalidate themselves when the numbers behind them actually move.
    """
    key = f"activity_gen:{user_id}"
    val = (cache.get(key) or 0) + 1
    cache.set(key, val, timeout=86400 * 30)


def _activity_gen(user_id):
    return cache.get(f"activity_gen:{user_id}", 0)


def _bust_cell_cache(user_id):
    """Increment the per-user *cell coverage* cache generation.

    A fourth counter, for exactly the reasons health and activities have their
    own. Cell samples ride along with GPS fixes, so sharing cache_gen looks
    defensible right up until you notice a tracking phone bumps it every 30
    seconds — the tower aggregation, which is cached for an hour precisely
    because it reads the user's whole cell history, would never survive long
    enough to be hit. And the converse: a cell push must not evict every cached
    track, tile and distance response, none of which it changed.
    """
    key = f"cell_gen:{user_id}"
    val = (cache.get(key) or 0) + 1
    cache.set(key, val, timeout=86400 * 30)


def _cell_gen(user_id):
    return cache.get(f"cell_gen:{user_id}", 0)


def _jf(value):
    """Return None if value is NaN/Infinity — JSON can't represent those floats."""
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


# Check for PostGIS
try:
    from django.contrib.gis.geos import Polygon, Point
    HAS_POSTGIS = True
except Exception:
    HAS_POSTGIS = False
    Polygon = None
    Point = None


# ---------------------------------------------------------------------------
# PWA Service Worker
# ---------------------------------------------------------------------------

def service_worker(request):
    sw_path = finders.find('tracker/sw.js')
    with open(sw_path) as f:
        response = HttpResponse(f.read(), content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response


def healthz(request):
    """Liveness probe for the container healthcheck and any external monitor.

    Public and deliberately cheap — one trivial DB round-trip and one cache
    round-trip, no auth, no queries that scale with anyone's history. Returns
    503 on failure so `restart: unless-stopped` can act on a wedged worker
    rather than leaving it accepting connections it cannot serve.
    """
    checks = {}
    ok = True
    try:
        with connection.cursor() as cur:
            cur.execute('SELECT 1')
            cur.fetchone()
        checks['db'] = 'ok'
    except Exception as e:
        checks['db'] = f'error: {e.__class__.__name__}'
        ok = False
    try:
        cache.set('healthz', 1, 10)
        checks['cache'] = 'ok' if cache.get('healthz') == 1 else 'error: readback'
        ok = ok and checks['cache'] == 'ok'
    except Exception as e:
        checks['cache'] = f'error: {e.__class__.__name__}'
        ok = False
    resp = JsonResponse({'status': 'ok' if ok else 'error', 'checks': checks},
                        status=200 if ok else 503)
    resp['Cache-Control'] = 'no-store'
    return resp


def offline_view(request):
    """Fallback page the service worker serves for a failed navigation.

    Deliberately standalone and dependency-free: it is rendered with no network,
    so it must reference nothing that is not already in the service worker's
    precache. No auth — it has to work when the session cannot be checked.
    """
    return render(request, 'tracker/_offline.html')


# ---------------------------------------------------------------------------
# Location sharing
# ---------------------------------------------------------------------------

_SHARE_MAX_WINDOW_H = 24 * 30      # a month of history is the ceiling
_SHARE_MAX_POINTS = 2000
_SHARE_WINDOW_CHOICES = (0, 1, 6, 24, 72, 168, 720)   # 0 = live position only
_SHARE_STYLES = ('lines', 'dots', 'both')
_SHARE_VIEW_DEDUPE_S = 600


def _share_payload(sh, request):
    return {
        'id': sh.id,
        'token': sh.token,
        # The address the user is on, like the adventure invite links: SITE_URL
        # is for request-less code (emails), and an install that never set it to
        # its real address handed out links to someone else's host.
        'url': request.build_absolute_uri(f'/share/{sh.token}/'),
        'label': sh.label,
        'device_id': sh.device.device_id if sh.device else None,
        'device_name': (sh.device.name or sh.device.device_id) if sh.device else 'All devices',
        'window_hours': sh.window_hours,
        'allowed_windows': sh.allowed_windows or [sh.window_hours],
        'default_window_hours': sh.default_window_hours,
        'view_style': sh.view_style,
        'require_login': sh.require_login,
        'has_pin': sh.has_pin,
        'expires_at': sh.expires_at.isoformat() if sh.expires_at else None,
        'permanent': sh.is_permanent,
        'revoked': bool(sh.revoked_at),
        'active': sh.is_active,
        'created_at': sh.created_at.isoformat(),
        'last_viewed_at': sh.last_viewed_at.isoformat() if sh.last_viewed_at else None,
        'view_count': sh.view_count,
    }


def _share_clean_windows(raw, default):
    """Validate the ticked windows → (sorted unique list, default)."""
    out = set()
    for v in (raw or []):
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v in _SHARE_WINDOW_CHOICES:
            out.add(v)
    if not out:
        out = {0}
    windows = sorted(out)
    try:
        default = int(default)
    except (TypeError, ValueError):
        default = windows[0]
    if default not in out:
        default = windows[0]
    return windows, default


def _share_apply_settings(sh, data, creating=False):
    """Apply the sharer-controlled fields from a JSON body. Returns an error
    string or None. Only keys that are present are touched (partial update)."""
    if creating or 'allowed_windows' in data:
        windows, default = _share_clean_windows(
            data.get('allowed_windows'), data.get('default_window_hours'))
        sh.allowed_windows = windows
        sh.default_window_hours = default
        sh.window_hours = max(max(windows), 1)
    if 'view_style' in data:
        style = str(data.get('view_style') or 'lines')
        sh.view_style = style if style in _SHARE_STYLES else 'lines'
    if 'require_login' in data:
        sh.require_login = bool(data.get('require_login'))
    if 'label' in data:
        sh.label = str(data.get('label') or '')[:120]
    if 'pin' in data:
        pin = str(data.get('pin') or '').strip()
        if pin == '':
            if sh.pin_hash:
                sh.pin_hash = ''
                if sh.pk:
                    sh.grants.all().delete()
        elif re.fullmatch(r'\d{4}', pin):
            from django.contrib.auth.hashers import make_password
            sh.pin_hash = make_password(pin)
            if sh.pk:
                sh.grants.all().delete()   # a new PIN invalidates remembered ones
        else:
            return 'PIN must be exactly 4 digits.'
    return None


@login_required
@require_http_methods(["GET", "POST"])
def location_shares_api(request):
    """List or create this user's share links."""
    if request.method == 'GET':
        shares = (LocationShare.objects.filter(user=request.user)
                  .select_related('device'))
        return JsonResponse({'shares': [_share_payload(s, request) for s in shares]})

    try:
        data = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        data = request.POST
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)

    device = None
    device_id = (data.get('device_id') or '').strip()
    if device_id:
        device = Device.objects.filter(user=request.user, device_id=device_id).first()
        if not device:
            return JsonResponse({'error': 'Device not found'}, status=404)

    expires_at = None
    # expires_in_hours absent or null => permanent. Permanent is a deliberate
    # choice, not a default, so the client has to say so explicitly.
    if data.get('expires_in_hours') not in (None, '', 'never'):
        try:
            hours = max(1, min(int(data['expires_in_hours']), _SHARE_MAX_WINDOW_H))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid expiry'}, status=400)
        expires_at = timezone.now() + timedelta(hours=hours)

    sh = LocationShare(user=request.user, device=device, expires_at=expires_at)
    err = _share_apply_settings(sh, data, creating=True)
    if err:
        return JsonResponse({'error': err}, status=400)
    sh.save()
    _log_action(request, 'share_create',
                description=(f"share={sh.id} windows={sh.allowed_windows} "
                             f"permanent={sh.is_permanent} login={sh.require_login} pin={sh.has_pin}"))
    return JsonResponse({'status': 'ok', 'share': _share_payload(sh, request)})


@login_required
@require_POST
def location_share_update_api(request, share_id):
    """Edit a share's protection, windows, style, label or expiry."""
    sh = LocationShare.objects.filter(user=request.user, id=share_id).select_related('device').first()
    if not sh:
        return JsonResponse({'error': 'Not found'}, status=404)
    try:
        data = _json_object(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    err = _share_apply_settings(sh, data)
    if err:
        return JsonResponse({'error': err}, status=400)
    if 'expires_in_hours' in data:
        if data['expires_in_hours'] in (None, '', 'never'):
            sh.expires_at = None
        else:
            try:
                hours = max(1, min(int(data['expires_in_hours']), _SHARE_MAX_WINDOW_H))
            except (TypeError, ValueError):
                return JsonResponse({'error': 'Invalid expiry'}, status=400)
            sh.expires_at = timezone.now() + timedelta(hours=hours)
    sh.save()
    cache.delete_many([f'sharedata:{sh.id}:{w}' for w in _SHARE_WINDOW_CHOICES])
    return JsonResponse({'status': 'ok', 'share': _share_payload(sh, request)})


@login_required
@require_POST
def location_share_revoke_api(request, share_id):
    """Revoke a share link. Kept rather than deleted, so an accidental revoke is
    diagnosable and the view history is not silently lost."""
    sh = LocationShare.objects.filter(user=request.user, id=share_id).first()
    if not sh:
        return JsonResponse({'error': 'Not found'}, status=404)
    if not sh.revoked_at:
        sh.revoked_at = timezone.now()
        sh.save(update_fields=['revoked_at'])
    _log_action(request, 'share_revoke', description=f"share={sh.id}")
    return JsonResponse({'status': 'ok', 'share': _share_payload(sh, request)})


@login_required
@require_POST
def location_share_delete_api(request, share_id):
    """Remove a link that no longer works (revoked or expired) from the list,
    with its view log. A live link must be revoked first, so a stray click
    cannot cut someone off without the revoke confirmation."""
    sh = LocationShare.objects.filter(user=request.user, id=share_id).first()
    if not sh:
        return JsonResponse({'error': 'Not found'}, status=404)
    if sh.is_active:
        return JsonResponse({'error': 'Revoke the link before removing it.'}, status=400)
    sh.delete()
    return JsonResponse({'status': 'ok'})


@login_required
@require_http_methods(["GET"])
def location_share_views_api(request, share_id):
    """Recent visits to one of the caller's links: time + username (null = not signed in)."""
    sh = LocationShare.objects.filter(user=request.user, id=share_id).first()
    if not sh:
        return JsonResponse({'error': 'Not found'}, status=404)
    rows = sh.views.select_related('user')[:100]
    return JsonResponse({
        'views': [{'at': v.viewed_at.isoformat(),
                   'username': v.user.username if v.user else None} for v in rows],
        'total': sh.view_count,
        'unique_users': sh.views.exclude(user=None).values('user').distinct().count(),
    })


def _get_active_share(token):
    sh = (LocationShare.objects.filter(token=(token or '').strip())
          .select_related('user', 'device').first())
    return sh if (sh and sh.is_active) else None


def _share_pin_marker(sh):
    # Tied to the current PIN hash, so changing the PIN revokes remembered unlocks.
    return f"{sh.id}:{sh.pin_hash[-12:]}"


def _share_gate(request, sh):
    """'ok' | 'login' | 'pin' — what the viewer must still do."""
    u = request.user
    if u.is_authenticated and u.id == sh.user_id:
        return 'ok'                      # the owner always sees their own link
    if sh.require_login and not u.is_authenticated:
        return 'login'
    if sh.has_pin:
        if u.is_authenticated and sh.require_login:
            if LocationShareGrant.objects.filter(share=sh, user=u).exists():
                return 'ok'
        elif _share_pin_marker(sh) in (request.session.get('share_ok') or []):
            return 'ok'
        return 'pin'
    return 'ok'


def _share_log_view(request, sh):
    """Count + log a visit, at most once per viewer per 10 minutes."""
    u = request.user if request.user.is_authenticated else None
    if u and u.id == sh.user_id:
        return                            # the owner previewing their own link
    who = f"u{u.id}" if u else hashlib.sha1(
        f"{_client_ip(request)}|{request.META.get('HTTP_USER_AGENT', '')}".encode()).hexdigest()[:16]
    try:
        if not cache.add(f"shareview:{sh.id}:{who}", 1, _SHARE_VIEW_DEDUPE_S):
            return
    except Exception:
        pass                              # cache outage: log rather than lose it
    LocationShareView.objects.create(share=sh, user=u)
    LocationShare.objects.filter(pk=sh.pk).update(
        last_viewed_at=timezone.now(), view_count=F('view_count') + 1)


def share_view(request, token):
    """Public map for a share link. The token is the credential; the sharer may
    additionally require a sign-in and/or a 4-digit PIN."""
    sh = _get_active_share(token)
    if not sh:
        return render(request, 'tracker/share.html', {'invalid': True}, status=404)
    gate = _share_gate(request, sh)
    if gate == 'login':
        request.session['share_next'] = {'url': request.path, 't': time.time()}
    elif request.session.get('share_next', {}).get('url') == request.path:
        request.session.pop('share_next', None)
    ctx = {
        'token': sh.token, 'standalone': True, 'gate': gate,
        'login_url': f"/login/?next={urllib.parse.quote(request.path)}",
        'signup_url': f"/signup/?next={urllib.parse.quote(request.path)}",
        'label': sh.label,
        'sharer': sh.user.username,
        'pin_login': sh.require_login,
    }
    if gate == 'ok':
        _share_log_view(request, sh)
    resp = render(request, 'tracker/share.html', ctx)
    resp['Cache-Control'] = 'private, no-store'
    return resp


@csrf_exempt
@require_POST
def share_unlock_api(request, token):
    """Check a share's PIN. Public; throttled per IP and per link, locks out on
    repeated failures, honeypot + Turnstile (when the admin enabled it)."""
    bad = _require_json(request)
    if bad:
        return bad
    sh = _get_active_share(token)
    if not sh:
        return JsonResponse({'error': 'This link is no longer active.'}, status=404)
    if _rate_limited(request, 'share_unlock', 20, 900, identifier=f"share{sh.id}"):
        return JsonResponse({'error': 'Too many attempts. Try again later.'}, status=429)
    try:
        data = _json_object(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if data.get('website'):                               # honeypot
        return JsonResponse({'error': 'Incorrect PIN.'}, status=403)
    gate = _share_gate(request, sh)
    if gate == 'login':
        return JsonResponse({'error': 'Sign in first.', 'gate': 'login'}, status=403)
    if gate == 'ok':
        return JsonResponse({'status': 'ok'})

    ip_key = f"sharepinfail:{sh.id}:{_client_ip(request)}"
    all_key = f"sharepinfail_all:{sh.id}"
    if (cache.get(ip_key) or 0) >= 5 or (cache.get(all_key) or 0) >= 30:
        return JsonResponse({'error': 'Too many wrong PINs. Try again in a while.'}, status=429)
    if not _verify_turnstile(request, allow_app=False, token=data.get('cf-turnstile-response', '')):
        return JsonResponse({'error': 'Please complete the verification.', 'captcha': True}, status=400)

    from django.contrib.auth.hashers import check_password
    if not check_password(str(data.get('pin') or ''), sh.pin_hash):
        for k, ttl in ((ip_key, 900), (all_key, 3600)):
            cache.add(k, 0, ttl)
            try:
                cache.incr(k)
            except ValueError:
                cache.set(k, 1, ttl)
        return JsonResponse({'error': 'Incorrect PIN.'}, status=403)

    if sh.require_login and request.user.is_authenticated:
        LocationShareGrant.objects.get_or_create(share=sh, user=request.user)
    else:
        ok = list(request.session.get('share_ok') or [])
        ok.append(_share_pin_marker(sh))
        request.session['share_ok'] = ok[-50:]
    _share_log_view(request, sh)
    return JsonResponse({'status': 'ok'})


def _share_current_fix(sh):
    """Newest fix across the shared device(s). One indexed lookup per device."""
    devices = [sh.device] if sh.device_id else list(Device.objects.filter(user=sh.user))
    best = None
    for d in devices:
        row = (Location.objects.filter(device=d).order_by('-timestamp')
               .values_list('latitude', 'longitude', 'timestamp', 'accuracy').first())
        if row and (best is None or row[2] > best[2]):
            best = row
    return best


def share_data_api(request, token):
    """Live position (+ optional history) for a share. Public, rate-limited and
    deliberately minimal: coordinates and timestamps only — no username, device
    list or city labels."""
    if _rate_limited(request, 'share_track', 120, 300):
        return JsonResponse({'error': 'Too many requests.'}, status=429)
    sh = _get_active_share(token)
    if not sh:
        return JsonResponse({'error': 'This link is no longer active.'}, status=404)
    gate = _share_gate(request, sh)
    if gate != 'ok':
        return JsonResponse({'error': 'Access required.', 'gate': gate}, status=403)

    windows = sh.allowed_windows or [sh.window_hours]
    raw = request.GET.get('window')
    try:
        window = int(raw) if raw not in (None, '') else sh.default_window_hours
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid window'}, status=400)
    if window != 0 and window not in windows:   # 0 = live position, always allowed
        return JsonResponse({'error': 'That history window is not shared.'}, status=400)

    ckey = f"sharedata:{sh.id}:{window}"
    body = cache.get(ckey)
    if body is None:
        cur = _share_current_fix(sh)
        points = []
        if window > 0:
            since = timezone.now() - timedelta(hours=window)
            qs = Location.objects.filter(device__user=sh.user, timestamp__gte=since)
            if sh.device_id:
                qs = qs.filter(device_id=sh.device_id)
            # Newest points win when over budget, then stride-thin evenly.
            rows = list(qs.order_by('-timestamp')
                        .values_list('latitude', 'longitude', 'timestamp')[:_SHARE_MAX_POINTS * 3])
            rows.reverse()
            step = max(1, math.ceil(len(rows) / _SHARE_MAX_POINTS))
            thinned = rows[::step]
            if rows and thinned[-1] is not rows[-1]:
                thinned.append(rows[-1])
            points = [[_jf(lat), _jf(lng), ts.isoformat()] for lat, lng, ts in thinned]
        body = {
            'current': ({'lat': _jf(cur[0]), 'lng': _jf(cur[1]), 'ts': cur[2].isoformat(),
                         'accuracy': _jf(cur[3])} if cur else None),
            'points': points,
            'window': window,
            'windows': windows,
            'default_window': sh.default_window_hours,
            'style': sh.view_style,
            'updated': timezone.now().isoformat(),
        }
        cache.set(ckey, body, 15)
    resp = JsonResponse(body)
    resp['Cache-Control'] = 'private, no-store'
    return resp


# ---------------------------------------------------------------------------
# Media serving
# ---------------------------------------------------------------------------

# Content types we are willing to let a browser render inline from MEDIA_ROOT.
# Everything else is forced to an opaque type and marked as a download.
#
# django.views.static.serve derives Content-Type from the filename extension, so
# any file that lands in MEDIA_ROOT under an attacker-chosen name is served as
# whatever that extension implies — from the app's own origin, with the user's
# session. That was reachable two ways (a spoofed "video" upload, and the media
# entries of a restored backup); both are now filtered at the write side too,
# but the read side must not depend on that holding everywhere forever.
_MEDIA_INLINE_TYPES = {
    'image/jpeg', 'image/png', 'image/webp', 'image/gif',
    'video/mp4', 'video/webm', 'video/quicktime', 'video/ogg',
}


_MEDIA_SIG_TS_SALT = 'roamly.media.t'
# How long a signed /media/ URL works. Long enough for a digest email read
# weeks later or a feed left open; short enough that a URL that leaked, or one
# handed out under a share link that was since revoked, stops working.
MEDIA_SIG_MAX_AGE_S = 90 * 24 * 3600

# The first signed URLs (digest images, invite covers) carried a signature
# with no timestamp, which never expires. They are still honoured so mails
# already sent keep their pictures, but only for the image folders those two
# places ever signed: a never-expiring signature can never open a video, a
# journal photo or a boarding pass.
_MEDIA_SIG_LEGACY_SALT = 'roamly.media'
_MEDIA_SIG_LEGACY_PREFIXES = ('tripblog/photos/thumbs/', 'tripblog/videos/posters/', 'adventures/covers/')


def signed_media_url(name):
    """A /media/ URL that works without a session, for places that cannot send
    one: images in a digest email, a video handed to the phone's own player.
    The signature covers this one path only and expires after
    MEDIA_SIG_MAX_AGE_S."""
    from django.core.signing import TimestampSigner
    from django.utils.encoding import filepath_to_uri
    signed = TimestampSigner(salt=_MEDIA_SIG_TS_SALT).sign(name)   # name:timestamp:signature
    return f"{settings.MEDIA_URL}{filepath_to_uri(name)}?sig={signed[len(name) + 1:]}"


def _media_sig_ok(request, name):
    sig = request.GET.get('sig') or ''
    if not sig:
        return False
    from django.core import signing
    if ':' in sig:
        try:
            signing.TimestampSigner(salt=_MEDIA_SIG_TS_SALT).unsign(
                f'{name}:{sig}', max_age=MEDIA_SIG_MAX_AGE_S)
            return True
        except (signing.BadSignature, ValueError):   # SignatureExpired is a BadSignature
            return False
    if not name.startswith(_MEDIA_SIG_LEGACY_PREFIXES):
        return False
    expected = signing.Signer(salt=_MEDIA_SIG_LEGACY_SALT).signature(name)
    return secrets.compare_digest(sig.encode(), expected.encode())


def _invite_cover_url(trip):
    """The cover for an invite landing, signed: the invitee holds the invite
    token but is not a member yet, so the plain /media/ URL would 404."""
    f = trip.cover_image_thumbnail or trip.cover_image
    return signed_media_url(f.name) if f else ''


def _media_adventure_ok(request, trip):
    user = request.user
    if user.is_authenticated and _is_trip_member(trip, user):
        return True
    return bool(trip.public_slug) and _check_public_pin(request, trip)


def _media_trip_blog_ok(request, blog_id, published=True):
    """A member, or (for a published post or the cover) a browser that entered
    through one of the blog's share links that is still active."""
    from . import trip_blog as tb
    from .models import TripShareUse
    if tb.member_of(blog_id, request.user):
        return True
    if not published:
        return False
    vh = tb.viewer_hash(tb.viewer_raw(request))
    if not vh:
        return False
    uses = TripShareUse.objects.filter(viewer_key=vh, link__blog_id=blog_id).select_related('link')
    return any(u.link.is_active for u in uses)


def _media_q(name, *fields):
    q = Q()
    for f in fields:
        q |= Q(**{f: name})
    return q


def _media_allowed(request, name):
    """May this request read MEDIA_ROOT/name? Resolved through the rows that
    name the file, with the same rules their own pages use; a file no row
    names (or an unknown folder) is nobody's to read."""
    from .models import TripBlog, TripPostMedia
    user = request.user
    if name.startswith('profiles/'):
        # Avatars sit on public adventure pages and trip-blog feeds.
        return True
    if name.startswith('adventures/covers/'):
        return any(_media_adventure_ok(request, a) for a in Adventure.objects.filter(
            _media_q(name, 'cover_image', 'cover_image_thumbnail')).select_related('device'))
    if name.startswith('adventures/blurbs/'):
        photos = AdventureBlurbPhoto.objects.filter(_media_q(name, 'image', 'thumbnail', 'video'))
        return any(_media_adventure_ok(request, a) for a in Adventure.objects.filter(
            blurbs__photos__in=photos).distinct().select_related('device'))
    if name.startswith('adventures/days/'):
        photos = AdventureDayPhoto.objects.filter(_media_q(name, 'image', 'thumbnail', 'video'))
        return any(_media_adventure_ok(request, a) for a in Adventure.objects.filter(
            day_notes__photos__in=photos).distinct().select_related('device'))
    if name.startswith('journals/'):
        return user.is_authenticated and JournalPhoto.objects.filter(
            _media_q(name, 'image', 'thumbnail'), entry__user=user).exists()
    if name.startswith('activities/'):
        # The owner only: a public activity link serves its photos itself.
        return user.is_authenticated and ActivityPhoto.objects.filter(
            _media_q(name, 'image', 'thumbnail'), activity__user=user).exists()
    if name.startswith('boarding_passes/'):
        return user.is_authenticated and Flight.objects.filter(
            boarding_pass_image=name, user=user).exists()
    if name.startswith('tripblog/covers/'):
        return any(_media_trip_blog_ok(request, b.id) for b in TripBlog.objects.filter(
            _media_q(name, 'cover_image', 'cover_thumbnail')).only('id'))
    if name.startswith(('tripblog/photos/', 'tripblog/videos/')):
        rows = TripPostMedia.objects.filter(_media_q(name, 'image', 'thumbnail', 'video', 'poster')
                                            ).select_related('post').only('post__blog_id', 'post__published')
        return any(_media_trip_blog_ok(request, m.post.blog_id, m.post.published) for m in rows)
    # tripblog/uploads/ (chunks being assembled), apk/ (served by its own
    # view) and anything else: not readable through /media/.
    return False


def _media_principal(request):
    """Who is asking, for caching a granted decision briefly."""
    from . import trip_blog as tb
    uid = request.user.id if request.user.is_authenticated else 0
    session_key = getattr(getattr(request, 'session', None), 'session_key', None) or ''
    return f"{uid}:{tb.viewer_raw(request) or ''}:{session_key}"


def _media_allowed_cached(request, name):
    # A feed loads dozens of thumbnails, and the file columns are not indexed;
    # remember a grant for a minute. Refusals are not cached, so entering a
    # PIN or joining takes effect at once.
    key = 'mediaok:' + hashlib.sha256(f"{_media_principal(request)}|{name}".encode()).hexdigest()
    try:
        if cache.get(key):
            return True
    except Exception:
        pass
    ok = _media_allowed(request, name)
    if ok:
        try:
            cache.set(key, 1, 60)
        except Exception:
            pass
    return ok


_RANGE_RE = re.compile(r'^bytes=(\d*)-(\d*)$')


def _parse_byte_range(header, size):
    """(start, end) for a single-range header, 'unsatisfiable', or None to
    ignore it and send the whole file (absent, malformed or multi-range)."""
    m = _RANGE_RE.match((header or '').strip())
    if not m or (m.group(1) == '' and m.group(2) == ''):
        return None
    if m.group(1) == '':
        n = int(m.group(2))
        if n == 0 or size == 0:
            return 'unsatisfiable'
        return max(0, size - n), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size:
        return 'unsatisfiable'
    if end < start:
        return None
    return start, min(end, size - 1)


def _file_chunks(fh, remaining, block=64 * 1024):
    try:
        while remaining > 0:
            chunk = fh.read(min(block, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        fh.close()


def serve_media(request, path):
    """Serve MEDIA_ROOT to the people allowed to see each file.

    Every file used to be public to anyone holding its URL, including journal
    photos, boarding passes and the media of PIN-protected adventures. Access
    is now decided per file by the rows that name it (_media_allowed), with a
    signed URL (signed_media_url) for emails; anything else is a 404, the same
    answer as a missing file. Single byte ranges are honoured (206/416) so
    videos seek, and the content type stays on the small inline allow-list.
    """
    from django.http import Http404
    from django.utils.http import http_date
    from django.views.static import was_modified_since
    import mimetypes
    import posixpath

    if request.method not in ('GET', 'HEAD'):
        return HttpResponse(status=405, headers={'Allow': 'GET, HEAD'})
    root = os.path.realpath(settings.MEDIA_ROOT)
    norm = posixpath.normpath(path).lstrip('/')
    if norm.startswith('..') or '\x00' in norm:
        raise Http404
    full = os.path.realpath(os.path.join(root, norm))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        raise Http404
    name = os.path.relpath(full, root).replace(os.sep, '/')
    public = name.startswith('profiles/')
    signed = not public and _media_sig_ok(request, name)
    if not (public or signed or _media_allowed_cached(request, name)):
        raise Http404
    if name.startswith('journals/') and not signed:
        # A journal photo URL seen before the lock closed must not keep working.
        from . import journal_lock
        if not journal_lock.is_unlocked(request):
            raise Http404

    st = os.stat(full)
    size = st.st_size
    if not was_modified_since(request.META.get('HTTP_IF_MODIFIED_SINCE'), st.st_mtime):
        resp = HttpResponse(status=304)
    else:
        ctype = (mimetypes.guess_type(full)[0] or '').lower()
        inline = ctype in _MEDIA_INLINE_TYPES
        rng = _parse_byte_range(request.META.get('HTTP_RANGE'), size)
        if rng == 'unsatisfiable':
            resp = HttpResponse(status=416)
            resp['Content-Range'] = f'bytes */{size}'
        else:
            start, end = rng if rng else (0, size - 1)
            length = max(0, end - start + 1)
            if request.method == 'HEAD':
                resp = HttpResponse(status=206 if rng else 200)
            else:
                fh = open(full, 'rb')
                fh.seek(start)
                resp = StreamingHttpResponse(_file_chunks(fh, length), status=206 if rng else 200)
            resp['Content-Length'] = str(length)
            if rng:
                resp['Content-Range'] = f'bytes {start}-{end}/{size}'
        resp['Content-Type'] = ctype if inline else 'application/octet-stream'
        if not inline:
            resp['Content-Disposition'] = 'attachment'
    resp['Last-Modified'] = http_date(st.st_mtime)
    resp['Accept-Ranges'] = 'bytes'
    resp['X-Content-Type-Options'] = 'nosniff'
    # Private files must never land in a shared cache (a CDN caches .jpg by
    # extension); the gzip middleware must not touch a byte range.
    resp['Cache-Control'] = 'public, max-age=86400' if public else 'private, max-age=3600'
    resp['Content-Encoding'] = 'identity'
    return resp


# ---------------------------------------------------------------------------
# Error pages — registered as Django error handlers in roamly/urls.py.
# Standalone templates (no nav chrome, no DB/session dependency) so 500 in
# particular still renders when something is actually broken.
# ---------------------------------------------------------------------------

def _error_page(request, code, title, message):
    try:
        authed = request.user.is_authenticated
    except Exception:
        # A 500 can be caused by exactly the kind of DB/session trouble that
        # would also break this check — fall back to the anonymous link.
        authed = False
    home_url = '/map/' if authed else '/'
    home_label = 'back to the map' if authed else 'back home'
    # No request passed to the template: that would run the context processors,
    # which read the session and profile from the database, so a 500 caused by
    # the database raised again inside its own error page and the visitor got a
    # bare connection reset instead. The template needs nothing from them.
    html = render_to_string('tracker/_error.html', {
        'code': code, 'title': title, 'message': message,
        'home_url': home_url, 'home_label': home_label,
    })
    return HttpResponse(html, status=code)


def error_400(request, exception=None):
    return _error_page(request, 400, "that request doesn't look right", "The request couldn't be understood. If you followed a link to get here, it may be broken.")


def error_403(request, exception=None):
    return _error_page(request, 403, "you don't have access to this", "You're signed in, but this page belongs to someone else or requires a different permission.")


def error_404(request, exception=None):
    return _error_page(request, 404, "nothing here", "This page doesn't exist, or the thing you were looking for has been moved or deleted.")


def error_500(request):
    return _error_page(request, 500, "something broke on our end", "This one's on us — the error's been logged. Everything else in the app should still work fine.")


# ---------------------------------------------------------------------------
# Reverse Geocoding
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# API Key Auth
# ---------------------------------------------------------------------------

def get_api_key_user(request, allow_query=False):
    """Extract and validate API key from request.

    ``allow_query`` admits ``?api_key=`` in the URL, which ends up in proxy and
    access logs and browser history. Only /api/push/ sets it: OwnTracks' HTTP
    mode can put the key nowhere else. Everything else takes the Bearer
    header (or a body field).
    """
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        key = auth_header[7:]
    else:
        key = (request.GET.get('api_key') if allow_query else None) or request.POST.get('api_key')
        if not key and request.body:
            try:
                data = json.loads(request.body.decode('utf-8'))
                key = data.get('api_key')
                request._cached_json_body = data
            except Exception:
                pass

    if not key:
        return None

    try:
        api_key = APIKey.objects.select_related('user').get(
            key=key, is_active=True, user__is_active=True)
    except APIKey.DoesNotExist:
        return None
    # At most every 5 minutes, as ApiKeyAuthMiddleware does: a phone pushing
    # every 30 s was an UPDATE on one hot row per point for a display field.
    if cache.add(f'apikey_seen:{api_key.id}', 1, 300):
        APIKey.objects.filter(pk=api_key.id).update(last_used=timezone.now())
    return api_key.user


# ---------------------------------------------------------------------------
# Auth Views
# ---------------------------------------------------------------------------

def _refresh_site_stats():
    if not cache.add('site_stats_refresh_lock', '1', timeout=300):
        return
    try:
        total_points = Location.objects.count()
        total_cities = (
            Location.objects
            .exclude(city__isnull=True).exclude(city='')
            .values('city', 'country_code').distinct().count()
        )
        # PostGIS: per-device LineString from points ordered by timestamp,
        # length on geography returns metres (great-circle). Python sums devices.
        # A window function, not one geometry per device. ST_MakeLine with an
        # ordered aggregate materialises a single geometry holding EVERY point of
        # every device on the instance (a 1M-point device is ~16MB) and then runs
        # Vincenty per segment over it — a multi-minute Postgres memory spike on a
        # large instance, triggered by an anonymous landing-page hit. lag()
        # computes the identical total pairwise, holding two points at a time.
        with connection.cursor() as cur:
            cur.execute("""
                SELECT COALESCE(SUM(seg), 0) FROM (
                    SELECT ST_Distance(
                               location,
                               lag(location) OVER (PARTITION BY device_id ORDER BY timestamp)
                           ) AS seg
                    FROM tracker_location
                    WHERE location IS NOT NULL
                ) s
            """)
            total_meters = int(cur.fetchone()[0] or 0)
        SiteStat.objects.update_or_create(
            pk=1,
            defaults={
                'total_points': total_points,
                'total_cities': total_cities,
                'total_meters': total_meters,
            },
        )
        cache.set('site_stats', {
            'site_total_points': total_points,
            'site_total_cities': total_cities,
            'site_total_meters': total_meters,
        }, 3600)
    finally:
        cache.delete('site_stats_refresh_lock')


def landing_view(request):
    """Landing page - show marketing page for non-authenticated users.

    The marketing copy is identical for everyone; only three hero stats vary
    (refreshed daily). We serve those from the cache so the hot path never
    touches the DB, and let anonymous responses be cached by the browser/CDN.
    """
    stats = cache.get('site_stats')
    if stats is None:
        stat, created = SiteStat.objects.get_or_create(pk=1)
        stale = created or (timezone.now() - stat.updated_at).total_seconds() > 86400
        if stale:
            db_thread(_refresh_site_stats).start()
        stats = {
            'site_total_points': stat.total_points,
            'site_total_cities': stat.total_cities,
            'site_total_meters': stat.total_meters,
        }
        # Short TTL so a freshly refreshed stat shows up within the hour while
        # still keeping the DB out of the request path for the common case.
        cache.set('site_stats', stats, 3600)
    response = render(request, 'tracker/landing.html', stats)
    if not request.user.is_authenticated:
        # Static marketing page — let browsers/proxies serve it instantly and
        # revalidate lazily. Vary on Cookie so logged-in variants never leak.
        response['Cache-Control'] = 'public, max-age=300, stale-while-revalidate=86400'
        response['Vary'] = 'Cookie, Accept-Encoding'
    return response


def docs_view(request):
    """Documentation page - tutorials, setup guides, and API reference."""
    return render(request, 'tracker/docs.html')


def get_view(request):
    """Quickstart and download page: a pasteable docker-compose.yml, the .env
    recipe and the Android APK. Static marketing content, so anonymous
    responses are cacheable exactly like the landing page."""
    response = render(request, 'tracker/get.html', {'nav_current': 'get'})
    if not request.user.is_authenticated:
        response['Cache-Control'] = 'public, max-age=300, stale-while-revalidate=86400'
        response['Vary'] = 'Cookie, Accept-Encoding'
    return response


def _legal_edition():
    """'hosted' on an instance run as a public service, else 'selfhosted'."""
    return 'hosted' if getattr(settings, 'ROAMLY_HOSTED', False) else 'selfhosted'


def terms_view(request):
    return render(request, f'tracker/legal/terms_{_legal_edition()}.html')


def privacy_view(request):
    # The retention figures are read from SiteConfig so the policy always states
    # what this instance actually does rather than a number that can drift.
    from .models import SiteConfig
    cfg = SiteConfig.load()
    return render(request, f'tracker/legal/privacy_{_legal_edition()}.html', {
        'access_log_days': cfg.access_log_retention_days,
        'event_log_days': cfg.event_log_retention_days,
    })


def notices_view(request):
    """Third-party licenses, data sources and required attributions."""
    return render(request, 'tracker/legal/notices.html')


def robots_txt(request):
    site_url = request.build_absolute_uri('/').rstrip('/')
    lines = [
        'User-agent: *',
        'Disallow: /admin/',
        'Disallow: /api/',
        'Disallow: /map/',
        'Disallow: /data/',
        'Disallow: /stats/',
        'Disallow: /visits/',
        'Disallow: /search/',
        'Disallow: /adventures/',
        'Disallow: /settings/',
        'Disallow: /login/',
        'Disallow: /signup/',
        'Disallow: /healthz/',
        # Share links are per-recipient credentials in the URL; they must never
        # be crawled or indexed.
        'Disallow: /share/',
        'Disallow: /t/',
        'Disallow: /trip/',
        '',
        f'Sitemap: {site_url}/sitemap.xml',
    ]
    return HttpResponse('\n'.join(lines), content_type='text/plain')


# ── Email verification helpers (only active when settings.EMAIL_ENABLED) ─────
_CODE_TTL = 900  # 15 minutes
_DEVICE_COOKIE = 'roamly_device'
_DEVICE_COOKIE_AGE = 60 * 60 * 24 * 365 * 2  # 2 years


def _safe_next(request, default='tracker:map'):
    """Return a safe local redirect target from ?next=, else a default."""
    from django.utils.http import url_has_allowed_host_and_scheme
    nxt = request.POST.get('next') or request.GET.get('next') or ''
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return nxt
    # Fallback for a flow that lost ?next= (a cross-link between login and
    # signup, a validation re-render): the share page remembers where it sent
    # the visitor, for 30 minutes.
    pending = request.session.get('share_next')
    if pending and time.time() - pending.get('t', 0) < 1800 and pending.get('url', '').startswith('/share/'):
        return pending['url']
    return default


def _hash_token(token):
    import hashlib
    return hashlib.sha256((token or '').encode()).hexdigest()


def _is_known_device(user, request):
    token = request.COOKIES.get(_DEVICE_COOKIE, '')
    if not token:
        return False
    th = _hash_token(token)
    known = KnownDevice.objects.filter(user=user, token_hash=th).first()
    if not known:
        return False
    # Stamp last_used (auto_now, so any save() sets it). This used to be an
    # .exists() check, which never wrote — so every trusted device showed the
    # date it was created and the "devices" list could not tell a phone in daily
    # use from a laptop sold two years ago. Throttled: this runs on every login,
    # and a once-a-day resolution is all the column is read at.
    if (timezone.now() - known.last_used).total_seconds() > 86400:
        known.save(update_fields=['last_used'])
    return True


def _device_label(ua):
    """A short human label for a user-agent string.

    Deliberately coarse — the point is "which of my devices is this", not
    analytics, and a full UA string in a settings list is unreadable.
    """
    ua = ua or ''
    low = ua.lower()
    if 'roamly' in low or 'okhttp' in low:
        return 'Roamly Android app'
    if 'android' in low:
        browser = 'Chrome' if 'chrome' in low else 'Browser'
        return f'{browser} on Android'
    if 'iphone' in low or 'ipad' in low:
        return 'Safari on iPhone/iPad' if 'safari' in low else 'iPhone/iPad'
    os_name = ('Windows' if 'windows' in low else
               'macOS' if 'mac os' in low or 'macintosh' in low else
               'Linux' if 'linux' in low else 'Unknown device')
    browser = ('Firefox' if 'firefox' in low else
               'Edge' if 'edg/' in low else
               'Chrome' if 'chrome' in low else
               'Safari' if 'safari' in low else 'Browser')
    return f'{browser} on {os_name}'


# Events a user may see about their own account. Deliberately a subset: admin
# actions and server errors are operational and belong in the admin panel, and an
# `error` row carries a traceback.
_OWN_ACTIVITY_ACTIONS = (
    'login', 'logout', 'login_fail', 'signup',
    'api_key_create', 'api_key_delete',
    'totp_enable', 'totp_disable', 'totp_regen_backup',
    'device_revoke', 'delete_data', 'import',
    'trip_invite', 'trip_join',
    'journal_lock_enable', 'journal_lock_disable', 'journal_pin_change',
    'journal_pin_reset', 'journal_pin_reset_request', 'journal_unlock_fail',
    'journal_unlock_password', 'journal_unlock_approve',
    'journal_device_add', 'journal_device_remove',
)

_ACTIVITY_LABELS = {
    'login': 'Signed in',
    'logout': 'Signed out',
    'login_fail': 'Failed sign-in attempt',
    'signup': 'Account created',
    'api_key_create': 'API key created',
    'api_key_delete': 'API key deleted',
    'totp_enable': 'Two-factor authentication enabled',
    'totp_disable': 'Two-factor authentication disabled',
    'totp_regen_backup': 'Backup codes regenerated',
    'device_revoke': 'Trusted device revoked',
    'delete_data': 'Location data deleted',
    'import': 'Data imported',
    'trip_invite': 'Invited someone to an adventure',
    'trip_join': 'Joined an adventure',
    'journal_lock_enable': 'Journal lock turned on',
    'journal_lock_disable': 'Journal lock turned off',
    'journal_pin_change': 'Journal PIN changed',
    'journal_pin_reset': 'Journal PIN reset',
    'journal_pin_reset_request': 'Journal PIN reset link sent',
    'journal_unlock_fail': 'Failed journal unlock',
    'journal_unlock_password': 'Journals unlocked with the password',
    'journal_unlock_approve': 'Journals unlocked from a phone',
    'journal_device_add': 'Phone set up to unlock journals',
    'journal_device_remove': 'Phone removed from the journal lock',
}


@login_required
def profile_activity_api(request):
    """This user's own security-relevant events.

    ActionLog has recorded these all along — logins, failed sign-ins, key
    creation, 2FA changes — and only admins could see them, so the person whose
    account it is had no way to notice a sign-in they did not make.
    """
    from .models import ActionLog
    rows = (ActionLog.objects
            .filter(user=request.user, action__in=_OWN_ACTIVITY_ACTIONS)
            .order_by('-timestamp')[:100]
            .values('action', 'description', 'ip_address', 'timestamp'))
    return JsonResponse({'events': [{
        'action': r['action'],
        'label': _ACTIVITY_LABELS.get(r['action'], r['action']),
        'description': r['description'][:200],
        'ip': r['ip_address'],
        'timestamp': r['timestamp'].isoformat(),
    } for r in rows]})


@login_required
def profile_devices_api(request):
    """Trusted devices + active sessions for the signed-in user.

    KnownDevice rows were written and read and never shown anywhere: a trust
    token was effectively permanent, so a stolen laptop kept skipping the
    new-device email code forever with no way to see or revoke it.
    """
    this_hash = _hash_token(request.COOKIES.get(_DEVICE_COOKIE, ''))
    devices = [{
        'id': d.id,
        'label': _device_label(d.label) or 'Unknown device',
        'user_agent': d.label,
        'created_at': d.created_at.isoformat(),
        'last_used': d.last_used.isoformat(),
        'current': bool(this_hash and d.token_hash == this_hash),
    } for d in KnownDevice.objects.filter(user=request.user).order_by('-last_used')]

    # Active sessions come from the session store rather than a model of our
    # own — django_session is the actual source of truth for "am I signed in
    # here", so anything we mirrored could disagree with it.
    sessions = []
    try:
        from django.contrib.sessions.models import Session
        now = timezone.now()
        uid = str(request.user.id)
        for sess in Session.objects.filter(expire_date__gt=now):
            try:
                data = sess.get_decoded()
            except Exception:
                continue
            if str(data.get('_auth_user_id') or '') != uid:
                continue
            sessions.append({
                'key': sess.session_key,
                'expires': sess.expire_date.isoformat(),
                'current': sess.session_key == request.session.session_key,
            })
    except Exception:
        logger.exception('Could not enumerate sessions')

    return JsonResponse({'devices': devices, 'sessions': sessions})


@login_required
@require_POST
def profile_device_revoke_api(request, device_id):
    """Forget one trusted device — it will need an emailed code again."""
    deleted, _ = KnownDevice.objects.filter(user=request.user, id=device_id).delete()
    if not deleted:
        return JsonResponse({'error': 'Not found'}, status=404)
    _log_action(request, 'device_revoke', description=f'device={device_id}')
    return JsonResponse({'status': 'ok'})


@login_required
@require_POST
def profile_devices_revoke_all_api(request):
    """Forget every trusted device except this one, and end every other session.

    The two halves are separate concepts and both matter: revoking devices
    restores the email challenge, ending sessions logs the other browser out
    right now.
    """
    this_hash = _hash_token(request.COOKIES.get(_DEVICE_COOKIE, ''))
    qs = KnownDevice.objects.filter(user=request.user)
    if this_hash:
        qs = qs.exclude(token_hash=this_hash)
    devices, _ = qs.delete()

    sessions = 0
    try:
        from django.contrib.sessions.models import Session
        uid = str(request.user.id)
        current = request.session.session_key
        for sess in Session.objects.filter(expire_date__gt=timezone.now()):
            if sess.session_key == current:
                continue
            try:
                data = sess.get_decoded()
            except Exception:
                continue
            if str(data.get('_auth_user_id') or '') == uid:
                sess.delete()
                sessions += 1
    except Exception:
        logger.exception('Could not end other sessions')

    _log_action(request, 'device_revoke',
                description=f'revoked all: devices={devices} sessions={sessions}')
    return JsonResponse({'status': 'ok', 'devices': devices, 'sessions': sessions})





def _trust_device(user, request, response):
    """Register this browser/app as a known device and set the cookie on `response`."""
    import secrets as _secrets
    token = request.COOKIES.get(_DEVICE_COOKIE, '') or _secrets.token_urlsafe(32)
    KnownDevice.objects.get_or_create(
        user=user, token_hash=_hash_token(token),
        defaults={'label': request.META.get('HTTP_USER_AGENT', '')[:200]},
    )
    response.set_cookie(_DEVICE_COOKIE, token, max_age=_DEVICE_COOKIE_AGE,
                        httponly=True, samesite='Lax', secure=not settings.DEBUG)
    return response


def _mask_email(email):
    if not email or '@' not in email:
        return email or ''
    name, dom = email.split('@', 1)
    keep = name[0] if name else ''
    return f"{keep}{'•' * max(2, len(name) - 1)}@{dom}"


def _start_verification(request, user, purpose, next_url=''):
    """Generate + email a code, stash pending state in the session."""
    code = gen_code()
    cache.set(f'email_code:{purpose}:{user.id}', code, _CODE_TTL)
    send_code_email(user.email, code, purpose)
    request.session['pending_verify'] = {
        'user_id': user.id, 'purpose': purpose, 'email': user.email, 'next': next_url,
    }


def _generate_totp_backup_codes(user, count=8):
    """Replace this user's backup codes with `count` fresh 10-digit ones.
    Numeric-only (rather than alphanumeric) so the same digit-only code field
    works for both a TOTP code and a backup code, on web and mobile alike.
    Returns the plaintext codes — shown to the user once, at generation time;
    only the hash is persisted."""
    TOTPBackupCode.objects.filter(user=user).delete()
    codes = []
    for _ in range(count):
        code = f'{secrets.randbelow(10 ** 10):010d}'
        codes.append(code)
        TOTPBackupCode.objects.create(user=user, code_hash=_hash_token(code))
    return codes


def _verify_totp_or_backup(profile, code):
    """Check a submitted login code against the TOTP secret, falling back to
    unused backup codes (consuming one on match). Setup/confirm/regenerate
    verify against the secret directly instead — this is only for the login
    challenge, where the user may have lost their authenticator app."""
    import pyotp
    code = (code or '').strip().replace(' ', '')
    if profile.totp_secret and code.isdigit() and len(code) == 6:
        if pyotp.TOTP(profile.totp_secret).verify(code, valid_window=1):
            return True
    if code:
        bc = TOTPBackupCode.objects.filter(
            user=profile.user, code_hash=_hash_token(code), used_at__isnull=True,
        ).first()
        if bc:
            bc.used_at = timezone.now()
            bc.save(update_fields=['used_at'])
            return True
    return False


def _totp_qr_data_uri(secret, user):
    """Render the otpauth:// enrollment URI as a base64 PNG so the settings
    page can <img src> it directly — no client-side QR library needed."""
    import pyotp, qrcode, io, base64
    uri = pyotp.TOTP(secret).provisioning_uri(name=user.email or user.username, issuer_name='Roamly')
    img = qrcode.make(uri, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return uri, f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}"


def _is_app_client(request):
    """True when the request comes from the Roamly mobile app (it sets this header)."""
    return request.META.get('HTTP_X_ROAMLY_CLIENT') == 'app'


# _client_ip lives in net_utils (middleware and the error log need it without
# importing this module); the name stays here for every caller.
_client_ip = client_ip


def _rate_limit_ids(request, identifier='', include_ip=True):
    """The counters an attempt should be charged against.

    An IP alone is not enough even with the header fixed — a botnet has many.
    Counting the account name too means credential stuffing against one login
    is throttled wherever it comes from, and that counter is not something a
    request header can reset.
    """
    ids = [f'ip:{_client_ip(request)}'] if include_ip else []
    ident = (identifier or '').strip().lower()[:150]
    if ident:
        ids.append(f'id:{ident}')
    return ids


def _log_action(request, action, description='', user=None):
    """Queue an ActionLog row for the admin panel via the batched writer.

    Best-effort and non-blocking — a logging failure must never break the flow
    it's recording, so the whole thing is wrapped in try/except."""
    try:
        u = user if user is not None else (request.user if request.user.is_authenticated else None)
        uid = u.id if u else None
        from .log_writer import enqueue_action
        enqueue_action(
            user_id=uid, action=action, description=description,
            ip_address=_client_ip(request), timestamp=timezone.now(),
        )
    except Exception:
        pass


def _rate_limited(request, scope, limit, window_s, identifier='', include_ip=True):
    """Return True if this client has already made `limit` requests to `scope`
    within the trailing `window_s` seconds. IP-keyed, cache-backed (Redis in
    prod, LocMem in dev). Fails **open** — a cache hiccup must never lock users
    out of signing in. Call once per request that should count toward the limit.

    include_ip=False charges only the identifier's counter, for a limit that is
    about the identifier alone (e.g. mail to one recipient) and must not also
    cap everyone behind the same IP at that number."""
    limited = False
    for ident in _rate_limit_ids(request, identifier, include_ip):
        key = f'ratelimit:{scope}:{ident}'
        try:
            cache.add(key, 0, window_s)  # arm the window on the first hit (no-op after)
            count = cache.incr(key)
        except ValueError:
            # Key expired between add and incr — first hit of a new window.
            cache.set(key, 1, window_s)
            count = 1
        except Exception:
            continue  # cache unavailable: don't block legitimate access
        if count > limit:
            limited = True
    return limited


_TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'
_TURNSTILE_TIMEOUT = 10


def _verify_turnstile(request, allow_app=True, token=None):
    """Check the Cloudflare Turnstile CAPTCHA on a login/signup POST, when the
    admin has one configured. Returns True when the request may proceed.

    Mobile app clients never render the widget, so they're exempt regardless
    of the enabled flag — otherwise turning Turnstile on would lock the app
    out entirely. Fails **closed** (unlike _rate_limited's fail-open cache
    handling): unlike a rate-limit counter, a captcha whose verifier can't be
    reached isn't proof of anything, and the admin's escape hatch is the
    enabled toggle itself, not a silent bypass."""
    # The app exemption keys on X-Roamly-Client, a header anyone can send, so it
    # is not proof of anything — but at LOGIN the app genuinely has no credential
    # to prove itself with (the API key is minted after a session exists), and
    # requiring one would lock every app build out of a Turnstile-enabled
    # instance. That case is instead covered by the rate limits, which are now
    # keyed on a trustworthy IP *and* a per-account counter no header can reset.
    #
    # allow_app=False is passed on signup, which has no app path at all
    # (mobile's RoamlyApi declares only login/), so nothing legitimate needs the
    # exemption there and bot signups cannot claim it.
    if allow_app and _is_app_client(request):
        return True
    from .context_processors import get_turnstile_enabled
    if not get_turnstile_enabled():
        return True
    if token is None:
        token = request.POST.get('cf-turnstile-response', '')
    if not token:
        return False
    config = SiteConfig.load()
    try:
        resp = requests.post(
            _TURNSTILE_VERIFY_URL,
            data={
                'secret': config.turnstile_secret_key,
                'response': token,
                'remoteip': _client_ip(request),
            },
            timeout=_TURNSTILE_TIMEOUT,
        )
        return bool(resp.json().get('success'))
    except (requests.exceptions.RequestException, ValueError):
        return False  # Cloudflare unreachable/bad response — not proof of humanity


def login_view(request):
    is_app = _is_app_client(request)
    if request.user.is_authenticated and not is_app:
        return redirect(_safe_next(request))
    if request.method == 'POST':
        if _rate_limited(request, 'login', 10, 300,
                         identifier=request.POST.get('username', '')):
            msg = 'Too many login attempts. Please wait a few minutes and try again.'
            if is_app:
                return JsonResponse({'status': 'error', 'message': msg}, status=429)
            messages.error(request, msg)
            return render(request, 'tracker/login.html', {'email_enabled': email_enabled()}, status=429)
        if not _verify_turnstile(request):
            # Mobile app clients are exempt inside _verify_turnstile itself, so
            # reaching here always means a web submission with no/bad token.
            messages.error(request, 'Please complete the CAPTCHA challenge.')
            return render(request, 'tracker/login.html', {'email_enabled': email_enabled()})
        username = request.POST.get('username')
        password = request.POST.get('password')
        # Allow signing in with an email address. Resolve it to a username
        # BEFORE authenticating, and authenticate exactly once either way.
        #
        # Doing it the other way round — try, fail, resolve, try again — ran the
        # password hasher twice for a registered address and once for an
        # unregistered one. At PBKDF2's default work factor that is a 100-300ms
        # difference, i.e. a timing oracle for "does this email have an account",
        # which is precisely what password_reset_request goes out of its way not
        # to reveal.
        if username and '@' in username:
            from django.contrib.auth.models import User as AuthUser
            # Only when it maps to exactly one active account — legacy duplicate
            # emails stay username-only, never ambiguously logged in.
            matches = list(AuthUser.objects.filter(email__iexact=username.strip(), is_active=True)[:2])
            if len(matches) == 1:
                username = matches[0].username
        user = authenticate(request, username=username, password=password)
        if user:
            next_url = _safe_next(request)
            profile, _ = UserProfile.objects.get_or_create(user=user)
            # TOTP first. It is the stronger factor and, unlike the emailed
            # code, is required on every login rather than only a new device —
            # so an account with 2FA on and an unverified email address must not
            # be able to complete sign-in on the email code alone.
            if profile.totp_enabled:
                # Authenticator-app 2FA — independent of email_enabled(), and
                # checked on every login rather than only new devices. The
                # emailed code stays reachable as a fallback (totp_email_fallback)
                # for a user who can't get at their authenticator right now.
                request.session['pending_totp'] = {'user_id': user.id, 'next': next_url}
                if is_app:
                    return JsonResponse({
                        'status': 'totp_required',
                        'email_available': bool(email_enabled() and user.email),
                        'email': _mask_email(user.email) if email_enabled() else '',
                    })
                return redirect('tracker:totp_verify')
            if email_enabled() and user.email and not profile.email_verified:
                # Signed up but never verified — resume signup verification.
                # Ordered after TOTP so 2FA cannot be sidestepped by an account
                # that simply never confirmed its address.
                _start_verification(request, user, 'signup', next_url)
                if is_app:
                    return JsonResponse({'status': 'verify', 'purpose': 'signup', 'email': _mask_email(user.email)})
                return redirect('tracker:verify')
            if email_enabled() and user.email and not _is_known_device(user, request):
                # New/unrecognized device — challenge with an emailed code.
                _start_verification(request, user, 'login', next_url)
                if is_app:
                    return JsonResponse({'status': 'verify', 'purpose': 'login', 'email': _mask_email(user.email)})
                return redirect('tracker:verify')
            login(request, user)
            _log_action(request, 'login', user=user)
            # Both app and web get a 302 on success — the app already reads the
            # session cookie off the redirect, so older builds keep working; only
            # the new-device *verify* path (below) is app-specific JSON.
            resp = redirect(next_url)
            if email_enabled() and user.email:
                _trust_device(user, request, resp)
            return resp
        _log_action(request, 'login_fail', description=f"username={username or ''}"[:200])
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'Invalid username or password'}, status=401)
        messages.error(request, 'Invalid username or password.')
    return render(request, 'tracker/login.html', {'email_enabled': email_enabled()})


def password_reset_request(request):
    """Send a password-reset link to a submitted email (requires SMTP)."""
    if not email_enabled():
        return render(request, 'tracker/password_reset_request.html', {'disabled': True})
    sent = False
    if request.method == 'POST':
        if _rate_limited(request, 'pwreset', 5, 3600,
                         identifier=request.POST.get('email', '')):
            return render(request, 'tracker/password_reset_request.html', {
                'rate_limited': True,
            }, status=429)
        from django.contrib.auth.models import User as AuthUser
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.http import urlsafe_base64_encode
        from django.utils.encoding import force_bytes
        email = (request.POST.get('email') or '').strip()
        if email:
            for user in AuthUser.objects.filter(email__iexact=email, is_active=True):
                if not user.email:
                    continue
                uid = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)
                url = request.build_absolute_uri(f'/reset/{uid}/{token}/')
                send_password_reset_email(user.email, url, user.username)
        # Always show the same message — never reveal whether an account exists.
        sent = True
    return render(request, 'tracker/password_reset_request.html', {'sent': sent})


def password_reset_confirm(request, uidb64, token):
    """Validate the reset token and let the user choose a new password."""
    from django.contrib.auth.models import User as AuthUser
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.http import urlsafe_base64_decode
    from django.utils.encoding import force_str
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = AuthUser.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, AuthUser.DoesNotExist):
        user = None
    valid = user is not None and default_token_generator.check_token(user, token)
    done = False
    if request.method == 'POST' and _rate_limited(request, 'pwconfirm', 10, 900):
        messages.error(request, 'Too many attempts. Please wait a few minutes and try again.')
        return render(request, 'tracker/password_reset_confirm.html', {'valid': valid, 'done': done}, status=429)
    if request.method == 'POST' and valid:
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError
        p1 = request.POST.get('password1') or ''
        p2 = request.POST.get('password2') or ''
        if p1 != p2:
            messages.error(request, 'The two passwords do not match.')
        else:
            try:
                validate_password(p1, user)
            except ValidationError as exc:
                for m in exc.messages:
                    messages.error(request, m)
            else:
                user.set_password(p1)
                user.save()
                done = True  # token is now invalid (password changed)
    return render(request, 'tracker/password_reset_confirm.html', {'valid': valid, 'done': done})


def _append_flash(url, key):
    """Append ?flash=<key> to a redirect target, preserving any existing query string.

    The target may be a URL pattern name rather than a path — _safe_next falls
    back to 'tracker:map' — so resolve it first. Appending to the bare name
    produced 'tracker:map?flash=welcome', which redirect() then tried (and
    failed) to reverse as a view name: every signup without ?next= 500'd.
    """
    parts = urllib.parse.urlsplit(resolve_url(url))
    query = urllib.parse.parse_qsl(parts.query)
    query.append(('flash', key))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def signup_view(request):
    if request.user.is_authenticated:
        return redirect('tracker:map')
    email_required = email_enabled()
    if request.method == 'POST':
        if _rate_limited(request, 'signup', 5, 3600):
            return render(request, 'tracker/signup.html', {
                'form': SignUpForm(),
                'admin_signup_enabled': bool(getattr(settings, 'ADMIN_SIGNUP_KEY', '')),
                'email_required': email_required,
                'rate_limited': True,
            }, status=429)
        form = SignUpForm(request.POST)
        if email_required and not request.POST.get('email', '').strip():
            form.add_error('email', 'An email address is required.')
        if not _verify_turnstile(request, allow_app=False):
            # No app exemption here: signup has no mobile path (RoamlyApi
            # declares only login/), so nothing legitimate needs one and a bot
            # cannot claim it by sending a header.
            form.add_error(None, 'Please complete the CAPTCHA challenge.')
        # The hosted service binds its users with a clickwrap, not a footer
        # link: an unticked box is a hard stop, and the version they agreed to
        # is written to the signup log below as the record of it.
        terms_ok = bool(request.POST.get('accept_terms'))
        hosted = bool(getattr(settings, 'ROAMLY_HOSTED', False))
        if hosted and not terms_ok:
            form.add_error(None, 'Please confirm you are 18 or older and agree to the '
                                 'Terms of Service and Privacy Policy.')
        if form.is_valid():
            # The very first account on an instance is always an admin. Without
            # this a fresh install has no admin at all and no way to make one:
            # ADMIN_SIGNUP_KEY is the only other route and it is an env var that
            # docker-compose.yml has to enumerate explicitly, so an admin who
            # never set it before the first signup was locked out of
            # /admin-panel/ permanently. Counted before form.save() so the
            # account being created is not itself in the count.
            from django.contrib.auth.models import User as AuthUser
            first_account = not AuthUser.objects.exists()
            terms_note = (f'terms={settings.LEGAL_VERSION}; confirmed 18+'
                          if hosted else '')
            user = form.save()
            # A valid admin key (validated in the form) makes this an admin account.
            # intro_seen=False so the welcome tour auto-triggers once for this
            # brand new profile (the field defaults True everywhere else, so
            # existing accounts are never retroactively interrupted).
            UserProfile.objects.update_or_create(
                user=user,
                defaults={
                    'is_admin': form.is_admin_signup or first_account,
                    'intro_seen': False,
                },
            )
            next_url = _safe_next(request)
            if email_enabled() and user.email:
                # Verify-to-activate: don't sign in until the emailed code is entered.
                UserProfile.objects.filter(user=user).update(email_verified=False)
                _start_verification(request, user, 'signup', next_url)
                if terms_note:
                    # The signup row is only written once the code is entered,
                    # in a later request, so carry the acceptance across.
                    request.session['pending_verify']['terms'] = terms_note
                    request.session.modified = True
                return redirect('tracker:verify')
            login(request, user)
            _log_action(request, 'signup', description=terms_note, user=user)
            return redirect(_append_flash(next_url, 'welcome'))
    else:
        form = SignUpForm()
    return render(request, 'tracker/signup.html', {
        'form': form,
        'admin_signup_enabled': bool(getattr(settings, 'ADMIN_SIGNUP_KEY', '')),
        'email_required': email_required,
        'accept_terms_checked': bool(request.POST.get('accept_terms')) if request.method == 'POST' else False,
    })


def verify_view(request):
    """Enter the emailed code to finish signup activation or new-device login."""
    is_app = _is_app_client(request)
    pv = request.session.get('pending_verify')
    if not pv:
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'No pending verification'}, status=400)
        return redirect('tracker:login')
    from django.contrib.auth.models import User as AuthUser
    user = AuthUser.objects.filter(id=pv['user_id']).first()
    if not user:
        request.session.pop('pending_verify', None)
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'No pending verification'}, status=400)
        return redirect('tracker:login')
    purpose = pv['purpose']
    if request.method == 'POST':
        if _rate_limited(request, 'verify', 10, 900, identifier=str(pv.get('user_id', ''))):
            msg = 'Too many attempts. Please wait a few minutes and try again.'
            if is_app:
                return JsonResponse({'status': 'error', 'message': msg}, status=429)
            messages.error(request, msg)
            return render(request, 'tracker/verify_code.html', {
                'purpose': purpose,
                'email_masked': _mask_email(pv.get('email')),
                'resend_url': '/verify/resend/',
                'from_totp': bool(pv.get('from_totp')),
            }, status=429)
        code = (request.POST.get('code') or '').strip()
        real = cache.get(f'email_code:{purpose}:{user.id}')
        if real and code == real:
            cache.delete(f'email_code:{purpose}:{user.id}')
            if purpose == 'signup':
                UserProfile.objects.filter(user=user).update(email_verified=True)
            login(request, user)
            _log_action(request, 'signup' if purpose == 'signup' else 'login',
                        description=(pv.get('terms', '') if purpose == 'signup' else ''), user=user)
            request.session.pop('pending_verify', None)
            if is_app:
                resp = JsonResponse({'status': 'ok'})
            else:
                target = pv.get('next') or reverse('tracker:map')
                if purpose == 'signup':
                    target = _append_flash(target, 'welcome')
                resp = redirect(target)
            _trust_device(user, request, resp)  # trust the device that just verified
            return resp
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'Invalid or expired code'}, status=400)
        messages.error(request, 'Invalid or expired code. Try again or resend.')
    return render(request, 'tracker/verify_code.html', {
        'purpose': purpose,
        'email_masked': _mask_email(pv.get('email')),
        'resend_url': '/verify/resend/',
        'from_totp': bool(pv.get('from_totp')),
    })


@require_POST
def verify_use_totp(request):
    """Go back to the authenticator-app challenge after choosing the emailed
    code. Only offered when the emailed code *was* reached from the TOTP page
    (`from_totp`), so this can never downgrade a plain new-device challenge —
    it just restores the pending state totp_email_fallback swapped out."""
    is_app = _is_app_client(request)
    pv = request.session.get('pending_verify') or {}
    from django.contrib.auth.models import User as AuthUser
    user = AuthUser.objects.filter(id=pv.get('user_id')).first() if pv.get('from_totp') else None
    profile = UserProfile.objects.filter(user=user).first() if user else None
    if not profile or not profile.totp_enabled:
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'No pending verification'}, status=400)
        return redirect('tracker:verify' if pv else 'tracker:login')
    request.session['pending_totp'] = {'user_id': user.id, 'next': pv.get('next', '')}
    request.session.pop('pending_verify', None)
    if is_app:
        return JsonResponse({'status': 'totp_required'})
    return redirect('tracker:totp_verify')


@require_POST
def verify_resend(request):
    pv = request.session.get('pending_verify')
    if not pv:
        return redirect('tracker:login')
    if _rate_limited(request, 'verify_resend', 4, 900, identifier=str(pv.get('user_id', ''))):
        messages.error(request, 'Too many code requests. Please wait a few minutes and try again.')
        return redirect('tracker:verify')
    from django.contrib.auth.models import User as AuthUser
    user = AuthUser.objects.filter(id=pv['user_id']).first()
    if user:
        _start_verification(request, user, pv['purpose'], pv.get('next', ''))
        messages.error(request, 'A new code is on its way.')
    return redirect('tracker:verify')


def totp_verify_view(request):
    """Enter a code from an authenticator app (or a backup code) to finish a
    login for an account with TOTP enabled. Unlike verify_view's emailed
    code, this runs on every login regardless of email_enabled() or device
    trust — TOTP is the stronger, always-on alternate 2FA method. Mirrors
    verify_view's session-pending pattern otherwise."""
    is_app = _is_app_client(request)
    pv = request.session.get('pending_totp')
    if not pv:
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'No pending verification'}, status=400)
        return redirect('tracker:login')
    from django.contrib.auth.models import User as AuthUser
    user = AuthUser.objects.filter(id=pv['user_id']).first()
    profile = UserProfile.objects.filter(user=user).first() if user else None
    if not user or not profile or not profile.totp_enabled:
        request.session.pop('pending_totp', None)
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'No pending verification'}, status=400)
        return redirect('tracker:login')
    # The emailed code stays available as a fallback for a user who can't reach
    # their authenticator app — offered as a button, never taken automatically.
    ctx = {
        'email_fallback': bool(email_enabled() and user.email),
        'email_masked': _mask_email(user.email),
    }
    if request.method == 'POST':
        if _rate_limited(request, 'totp', 10, 900, identifier=str(pv.get('user_id', ''))):
            msg = 'Too many attempts. Please wait a few minutes and try again.'
            if is_app:
                return JsonResponse({'status': 'error', 'message': msg}, status=429)
            messages.error(request, msg)
            return render(request, 'tracker/totp_verify.html', ctx, status=429)
        code = request.POST.get('code') or ''
        if _verify_totp_or_backup(profile, code):
            login(request, user)
            _log_action(request, 'login', user=user)
            request.session.pop('pending_totp', None)
            resp = JsonResponse({'status': 'ok'}) if is_app else redirect(pv.get('next') or 'tracker:map')
            if email_enabled() and user.email:
                _trust_device(user, request, resp)  # skip the emailed-code flow too, going forward
            return resp
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'Invalid code'}, status=400)
        messages.error(request, 'Invalid code. Try again, or use a backup code.')
    return render(request, 'tracker/totp_verify.html', ctx)


@require_POST
def totp_email_fallback(request):
    """Swap a pending TOTP challenge for an emailed code.

    TOTP is the primary factor once enabled, but an authenticator app can be
    out of reach (phone lost, app not to hand) while the mailbox isn't — so
    the challenge page offers this as a second route rather than dead-ending
    at the backup codes. Requires SMTP and an address on the account; the
    pending state simply moves from `pending_totp` to `pending_verify`, marked
    `from_totp` so the emailed-code page can offer the way back. Shares the
    resend flood budget, since it too sends mail."""
    is_app = _is_app_client(request)
    pv = request.session.get('pending_totp')
    if not pv:
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'No pending verification'}, status=400)
        return redirect('tracker:login')
    from django.contrib.auth.models import User as AuthUser
    user = AuthUser.objects.filter(id=pv['user_id']).first()
    if not user or not email_enabled() or not user.email:
        if is_app:
            return JsonResponse({'status': 'error', 'message': 'Email codes are not available'}, status=400)
        messages.error(request, 'Email codes are not available on this account.')
        return redirect('tracker:totp_verify')
    if _rate_limited(request, 'verify_resend', 4, 900, identifier=str(pv.get('user_id', ''))):
        msg = 'Too many code requests. Please wait a few minutes and try again.'
        if is_app:
            return JsonResponse({'status': 'error', 'message': msg}, status=429)
        messages.error(request, msg)
        return redirect('tracker:totp_verify')
    _start_verification(request, user, 'login', pv.get('next', ''))
    stashed = request.session['pending_verify']
    stashed['from_totp'] = True
    request.session['pending_verify'] = stashed  # reassign: nested edits aren't tracked
    request.session.pop('pending_totp', None)
    if is_app:
        return JsonResponse({'status': 'verify', 'purpose': 'login', 'email': _mask_email(user.email)})
    return redirect('tracker:verify')


def logout_view(request):
    _log_action(request, 'logout')
    logout(request)
    return redirect('tracker:login')


# ---------------------------------------------------------------------------
# Page Views
# ---------------------------------------------------------------------------

@login_required
def map_view(request):
    devices = Device.objects.filter(user=request.user)
    return render(request, layout_templates(request, 'map'), {
        'devices': devices,
        'has_postgis': HAS_POSTGIS,
        'basemaps': _user_basemaps(request),
        'hide_quick_notes': UserProfile.objects.filter(
            user=request.user, hide_quick_notes=True).exists(),
    })


def _user_basemaps(request):
    """The basemap picker list for the map pages (see tracker/basemaps.py),
    rendered into the page with json_script so the first style is known before
    MapLibre starts — no round trip, no flash of the wrong basemap."""
    from . import basemaps
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    return basemaps.resolve_for(profile, basemaps.carto_qs())


@login_required
def data_table(request):
    devices = Device.objects.filter(user=request.user)
    return render(request, layout_templates(request, 'data'), {'devices': devices})


# ---------------------------------------------------------------------------
# Raw data: the other user-owned point tables, behind the /data/ page's selector
# ---------------------------------------------------------------------------
#
# An allow-list, deliberately: each key maps to a queryset factory that scopes
# to the requesting user *inside the factory*, so no request parameter can ever
# widen it. Only tables a person would recognise as their own data belong here.
# Logs, job rows, snapshots, caches, API keys, sessions and the instance-wide
# reference tables (POI / roads / rails / boundaries) are left out on purpose,
# as is Visit, which has its own page. Recorded points (`locations`) keep their
# existing endpoint and are listed only so the selector can offer them.
#
# Column `type` drives client formatting: time / date / num / coord / speed /
# bool / text. `device_fk` None = the rows have no device (no column, and the
# device filter doesn't apply); `windowed` False = the time-range filter doesn't
# apply either (a short history, always shown whole); `open` names a detail
# viewer the page offers per row.


def _recap_email_qs(u):
    from .models import SummaryEmailLog
    return SummaryEmailLog.objects.filter(user=u)


def _year_ago_qs(u):
    from .models import YearAgoRecap
    return YearAgoRecap.objects.filter(user=u)


_RAW_SOURCES = {
    'locations': {
        'label': 'Recorded points',
        'qs': lambda u: Location.objects.filter(device__user=u),
    },
    'generated': {
        'label': 'Generated points (map editor)',
        'qs': lambda u: InferredLocation.objects.filter(device__user=u, batch__undone=False),
        'time': 'timestamp',
        'device_fk': True,
        'fields': [('latitude', 'Latitude', 'coord'), ('longitude', 'Longitude', 'coord'),
                   ('timestamp', 'Timestamp', 'time'), ('created_at', 'Created', 'time')],
    },
    'trash': {
        'label': 'Deleted points (trash)',
        'qs': lambda u: TrashedLocation.objects.filter(user=u, reason='deleted'),
        'time': 'timestamp',
        'device_fk': True,
        'fields': [('latitude', 'Latitude', 'coord'), ('longitude', 'Longitude', 'coord'),
                   ('city', 'City', 'text'), ('accuracy', 'Accuracy (m)', 'num'),
                   ('speed', 'Speed', 'speed'), ('timestamp', 'Timestamp', 'time'),
                   ('deleted_at', 'Deleted', 'time')],
    },
    'hidden': {
        'label': 'Hidden points (device overlap)',
        'qs': lambda u: TrashedLocation.objects.filter(user=u, reason='overlap'),
        'time': 'timestamp',
        'device_fk': True,
        'fields': [('latitude', 'Latitude', 'coord'), ('longitude', 'Longitude', 'coord'),
                   ('city', 'City', 'text'), ('speed', 'Speed', 'speed'),
                   ('timestamp', 'Timestamp', 'time'), ('deleted_at', 'Hidden', 'time')],
    },
    'cells': {
        'label': 'Cell signal readings',
        'qs': lambda u: CellSample.objects.filter(user=u),
        'time': 'timestamp',
        'device_fk': False,
        'fields': [('sim_slot', 'SIM', 'num'), ('carrier', 'Carrier', 'text'),
                   ('rat', 'Network', 'text'), ('role', 'Role', 'text'),
                   ('band', 'Band', 'num'), ('dbm', 'dBm', 'num'), ('level', 'Bars', 'num'),
                   ('latitude', 'Latitude', 'coord'), ('longitude', 'Longitude', 'coord'),
                   ('timestamp', 'Timestamp', 'time')],
    },
    'health': {
        'label': 'Health records',
        'qs': lambda u: HealthSample.objects.filter(user=u),
        'time': 'start_time',
        'device_fk': False,
        'fields': [('kind', 'Metric', 'text'), ('value', 'Value', 'num'),
                   ('source', 'Source', 'text'), ('start_time', 'Start', 'time'),
                   ('end_time', 'End', 'time')],
    },
    'recaps': {
        'label': 'Recap emails',
        'qs': _recap_email_qs,
        'time': 'sent_at',
        'device_fk': None,
        'windowed': False,
        'open': 'recap',
        # Offered before the first one goes out, so an opted-in user sees the
        # empty state (and why older recaps aren't there) rather than nothing.
        'show_empty': lambda u: bool(getattr(UserProfile.objects.filter(user=u).first(),
                                             'summary_any', False)),
        'fields': [('sent_at', 'Sent', 'time'), ('period', 'Period', 'text'),
                   ('period_start', 'From', 'date'), ('period_end', 'To', 'date'),
                   ('subject', 'Subject', 'text'), ('status', 'Status', 'text'),
                   ('is_test', 'Test send', 'bool')],
    },
    'yearago': {
        'label': 'Year ago recaps',
        'qs': _year_ago_qs,
        'time': 'generated_at',
        'device_fk': None,
        'windowed': False,
        'open': 'yearago',
        'show_empty': lambda u: bool(getattr(UserProfile.objects.filter(user=u).first(),
                                             'ai_configured', False)),
        # `hidden` columns ride along in each row for the reader but get no
        # table column.
        'fields': [('day', 'Day', 'date'), ('headline', 'Headline', 'text'),
                   ('distance', 'Distance', 'text'), ('places', 'Places', 'text'),
                   ('journal_used', 'Used journal', 'bool'), ('generated_at', 'Written', 'time'),
                   ('summary', 'Recap', 'hidden')],
    },
}

_RAW_PAGE_SIZE = 200


@login_required
def raw_data_sources_api(request):
    """The sources this user actually has rows in, in selector order."""
    out = []
    for key, src in _RAW_SOURCES.items():
        if (key == 'locations' or src['qs'](request.user).exists()
                or ('show_empty' in src and src['show_empty'](request.user))):
            out.append({'key': key, 'label': src['label'],
                        # Which toolbar filters apply, so the page can hide the rest.
                        'device': src.get('device_fk', True) is not None,
                        'range': src.get('windowed', True)})
    return JsonResponse({'sources': out})


@login_required
def raw_data_source_api(request, key):
    """One page of a non-location raw source, newest first, read-only."""
    src = _RAW_SOURCES.get(key)
    if src is None or key == 'locations':
        return JsonResponse({'error': 'Unknown data source.'}, status=404)

    tf = src['time']
    qs = src['qs'](request.user)

    device = (request.GET.get('device_id') or '').strip()
    if device and src['device_fk'] is not None:
        # Resolve against the user's own devices only. For FK sources that is
        # the filter itself; for the CharField sources the rows are already
        # user-scoped, but an unknown id still answers with nothing rather than
        # being passed through.
        dev = Device.objects.filter(user=request.user, device_id=device).first()
        if dev is None:
            qs = qs.none()
        elif src['device_fk']:
            qs = qs.filter(device=dev)
        else:
            qs = qs.filter(device_id=dev.device_id)

    if request.GET.get('all') != '1' and src.get('windowed', True):
        try:
            hours = _hours_param(request.GET.get('hours', '24'))
        except (TypeError, ValueError):
            hours = 24
        qs = qs.filter(**{f'{tf}__gte': timezone.now() - timedelta(hours=hours)})

    bv = request.GET.get('before_value')
    if bv:
        try:
            bdt = datetime.fromisoformat(bv)
            if timezone.is_naive(bdt):
                bdt = timezone.make_aware(bdt, dt_timezone.utc)
            bid = int(request.GET.get('before_id') or 0)
            qs = qs.filter(Q(**{f'{tf}__lt': bdt}) | Q(**{tf: bdt, 'id__lt': bid}))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Bad cursor.'}, status=400)

    cols = list(src['fields'])
    names = [c[0] for c in cols]
    if src['device_fk']:
        cols = [('device', 'Device', 'text')] + cols
        names = ['device__name', 'device__device_id'] + names
    elif src['device_fk'] is not None:
        cols = [('device_id', 'Device', 'text')] + cols
        names = ['device_id'] + names

    rows = list(qs.order_by(f'-{tf}', '-id').values_list('id', tf, *names)[:_RAW_PAGE_SIZE + 1])
    has_more = len(rows) > _RAW_PAGE_SIZE
    rows = rows[:_RAW_PAGE_SIZE]

    out = []
    for r in rows:
        vals = list(r[2:])
        if src['device_fk']:
            vals = [vals[0] or vals[1]] + vals[2:]
        row = {'id': r[0]}
        for (k, _label, _t), v in zip(cols, vals):
            if isinstance(v, datetime):
                v = v.isoformat()
            elif isinstance(v, float):
                v = _jf(v)
            row[k] = v
        out.append(row)

    payload = {
        'columns': [{'key': k, 'label': lbl, 'type': t} for k, lbl, t in cols],
        'rows': out,
        'has_more': has_more,
        'open': src.get('open'),
    }
    if rows:
        payload['next_before_value'] = rows[-1][1].isoformat()
        payload['next_before_id'] = rows[-1][0]
    return JsonResponse(payload)


@login_required
def raw_recap_email_api(request, pk):
    """One recap email the user was sent, for the Raw data page's reader.

    Scoped by the lookup itself, so another user's id is a 404. The HTML is
    returned as data only: the page renders it in a sandboxed ``srcdoc`` iframe
    (no scripts, opaque origin), never in its own DOM. The inline ``cid:`` logo
    only resolves inside a mail client, so it is pointed at the static file.
    """
    from django.templatetags.static import static
    from .models import SummaryEmailLog
    from . import email_utils
    log = SummaryEmailLog.objects.filter(user=request.user, pk=pk).first()
    if log is None:
        return JsonResponse({'error': 'Not found.'}, status=404)
    try:
        logo = static(email_utils._LOGO_STATIC)
    except ValueError:  # manifest storage without a collectstatic run (tests/CI)
        logo = settings.STATIC_URL + email_utils._LOGO_STATIC
    html = log.body_html.replace(f'cid:{email_utils._LOGO_CID}', logo)
    resp = JsonResponse({
        'id': log.id,
        'period': log.period,
        'period_start': log.period_start.isoformat(),
        'period_end': log.period_end.isoformat(),
        'subject': log.subject,
        'status': log.status,
        'is_test': log.is_test,
        'sent_at': log.sent_at.isoformat(),
        'html': html,
        'text': log.body_text,
    })
    resp['Cache-Control'] = 'private, no-store'
    return resp


@login_required
def stats_view(request):
    return render(request, layout_templates(request, 'stats'))


@login_required
def visits_view(request):
    return render(request, layout_templates(request, 'visits'))


@login_required
def adventures_view(request):
    devices = Device.objects.filter(user=request.user)
    adventures = Adventure.objects.filter(device__user=request.user)
    return render(request, layout_templates(request, 'adventures'), {'devices': devices, 'adventures': adventures, 'basemaps': _user_basemaps(request)})


@login_required
def adventure_edit_view(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    devices = Device.objects.filter(user=request.user)
    is_creator = trip.device.user == request.user or trip.creator == request.user
    breadcrumbs = [
        {'label': 'Adventures', 'url': '/adventures/'},
        {'label': trip.name, 'url': f'/adventures/{trip_id}/plan/'},
        {'label': 'Edit'},
    ]
    return render(request, 'tracker/adventure_edit.html', {
        'trip': trip,
        'trip_id': trip_id,
        'devices': devices,
        'is_creator': is_creator,
        'breadcrumbs': breadcrumbs,
    })


@login_required
def adventure_plan_view(request, trip_id):
    """The trip planning hub: itinerary, people & invites, members map."""
    trip = _get_trip_for_user(trip_id, request.user)
    is_creator = trip.device.user == request.user or trip.creator == request.user
    return render(request, 'tracker/adventure_plan.html', {
        'trip': trip,
        'trip_id': trip_id,
        'is_creator': is_creator,
        'email_enabled': email_enabled(),
    })


@login_required
def places_view(request):
    return render(request, layout_templates(request, 'places'), {'has_postgis': HAS_POSTGIS, 'basemaps': _user_basemaps(request)})


@login_required
def ask_view(request):
    """The AI 'Ask' chat page — only reachable when the user has configured AI."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.ai_configured:
        return redirect('tracker:map')
    return render(request, 'tracker/ask.html', {'ai_models': profile.ai_model_choices()})


@login_required
def style_lab_view(request):
    """The old Style lab URL. The lab now lives in Settings → Appearance."""
    return redirect(reverse('tracker:settings') + '#appearance')


@login_required
def settings_view(request):
    api_keys = APIKey.objects.filter(user=request.user)
    devices = Device.objects.filter(user=request.user)
    form = APIKeyForm()
    backup_config = BackupConfig.objects.filter(user=request.user).first()
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    ctx = {
        'api_keys': api_keys,
        'devices': devices,
        'form': form,
        'has_postgis': HAS_POSTGIS,
        'backup_config': backup_config,
        'is_admin': profile.is_admin,
        # Per-user AI Ask config (key is never sent to the template — only a flag).
        'ai_ask_enabled': profile.ai_ask_enabled,
        'ai_base_url': profile.ai_base_url,
        'ai_model': profile.ai_model,
        'ai_system_prompt': profile.ai_system_prompt,
        'ai_allow_journals': profile.ai_allow_journals,
        'ai_allow_web': profile.ai_allow_web,
        'web_search_available': _web_search_available(),
        'ai_api_key_set': bool(profile.ai_api_key),
        # Summary emails — only usable when SMTP + AI Ask are both configured.
        'summary_available': bool(email_enabled() and profile.ai_configured),
        'email_enabled': email_enabled(),
        'ai_configured': profile.ai_configured,
        'summary_daily': profile.summary_daily,
        'summary_weekly': profile.summary_weekly,
        'summary_monthly': profile.summary_monthly,
        'summary_yearly': profile.summary_yearly,
        # Tracking alerts — need SMTP + an address on the account, but (unlike
        # the recap emails above) no AI provider.
        'alerts_available': bool(email_enabled() and request.user.email),
        'alert_no_data_enabled': profile.alert_no_data_enabled,
        'alert_no_data_hours': profile.alert_no_data_hours,
        'alert_hour_choices': _alert_hour_choices(profile.alert_no_data_hours),
        # TOTP two-factor auth
        'totp_enabled': profile.totp_enabled,
        'totp_backup_remaining': (
            TOTPBackupCode.objects.filter(user=request.user, used_at__isnull=True).count()
            if profile.totp_enabled else 0
        ),
    }
    return render(request, 'tracker/settings.html', ctx)


@login_required
@require_POST
def site_custom_js_api(request):
    """Save the instance-wide custom JS snippet. Admins only."""
    from .context_processors import bust_site_config

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.is_admin:
        return JsonResponse({'error': 'Admin access required.'}, status=403)

    try:
        custom_js = json.loads(request.body).get('custom_js', '')
    except (json.JSONDecodeError, AttributeError):
        custom_js = request.POST.get('custom_js', '')

    config = SiteConfig.load()
    config.custom_js = custom_js or ''
    config.save(update_fields=['custom_js', 'updated_at'])
    bust_site_config()
    _log_action(request, 'custom_js_save')
    return JsonResponse({'ok': True})


@login_required
@require_POST
def site_contact_email_api(request):
    """Save the instance contact address (shown in footers). Admins only."""
    from .context_processors import bust_site_config
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.is_admin:
        return JsonResponse({'error': 'Admin access required.'}, status=403)

    try:
        contact_email = json.loads(request.body).get('contact_email', '')
    except (json.JSONDecodeError, AttributeError):
        contact_email = request.POST.get('contact_email', '')
    contact_email = (contact_email or '').strip()
    if contact_email:
        try:
            validate_email(contact_email)
        except ValidationError:
            return JsonResponse({'error': 'Enter a valid email address.'}, status=400)

    config = SiteConfig.load()
    config.contact_email = contact_email
    config.save(update_fields=['contact_email', 'updated_at'])
    bust_site_config()
    return JsonResponse({'ok': True, 'contact_email': contact_email})


@login_required
@require_POST
def site_turnstile_api(request):
    """Save the instance's Cloudflare Turnstile CAPTCHA config (login/signup).
    Admins only. The secret key is masked on GET/render and only overwritten
    here when the submitted value is non-empty and not the mask — same
    pattern as UserProfile.ai_api_key (see _AI_KEY_MASK)."""
    from .context_processors import bust_site_config

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.is_admin:
        return JsonResponse({'error': 'Admin access required.'}, status=403)

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    config = SiteConfig.load()
    config.turnstile_enabled = bool(data.get('turnstile_enabled'))
    config.turnstile_site_key = (data.get('turnstile_site_key') or '').strip()[:255]

    new_secret = (data.get('turnstile_secret_key') or '').strip()
    if new_secret and new_secret != _AI_KEY_MASK:
        config.turnstile_secret_key = new_secret[:255]

    config.save(update_fields=[
        'turnstile_enabled', 'turnstile_site_key', 'turnstile_secret_key', 'updated_at',
    ])
    bust_site_config()
    return JsonResponse({'ok': True})


@login_required
@require_http_methods(["POST"])
def site_opensky_api(request):
    """Save (or with {"test": true}, try) the OpenSky API client. Admins only.

    OpenSky uses OAuth2 client credentials: the admin creates an API client on
    their OpenSky account page and pastes its client id and secret here; this
    server exchanges them for short-lived tokens itself (opensky.py). The
    secret is masked like turnstile_secret_key and only overwritten when the
    submitted value differs from the mask; a blank one clears it.
    """
    from . import opensky
    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    config = SiteConfig.load()
    if data.get('test'):
        if not opensky.configured(config):
            return JsonResponse({'ok': False, 'error': 'Save a client id and secret first.'})
        try:
            rem = opensky.test(config)
        except opensky.OpenSkyError as e:
            return JsonResponse({'ok': False, 'error': str(e)})
        return JsonResponse({'ok': True, 'usage': rem})
    config.opensky_client_id = (data.get('opensky_client_id') or '').strip()[:200]
    secret = (data.get('opensky_client_secret') or '').strip()
    if secret != _AI_KEY_MASK:
        config.opensky_client_secret = secret[:255]
    config.save(update_fields=['opensky_client_id', 'opensky_client_secret', 'updated_at'])
    cache.delete(opensky.TOKEN_KEY)   # new credentials: don't reuse the old token
    return JsonResponse({'ok': True, 'configured': opensky.configured(config)})


def _web_search_available():
    from . import ask_web
    try:
        return ask_web.configured(SiteConfig.load())
    except Exception:
        return False


@login_required
@require_http_methods(["POST"])
def site_web_search_api(request):
    """Save (or with {"test": true}, try) AI Ask's web search provider. Admins only.

    SearXNG takes a base URL (validated like every configured URL); Brave and
    Tavily take an API key, masked like the other secrets and only overwritten
    when the submitted value differs from the mask. Provider '' turns it off.
    """
    from . import ask_web
    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    config = SiteConfig.load()
    if data.get('test'):
        if not ask_web.configured(config):
            return JsonResponse({'ok': False, 'error': 'Save a provider first.'})
        try:
            rows = ask_web.search(config, 'weather in Paris', n=3)
        except ask_web.WebSearchError as e:
            return JsonResponse({'ok': False, 'error': str(e)})
        return JsonResponse({'ok': True, 'results': len(rows)})
    provider = (data.get('web_search_provider') or '').strip()
    if provider not in ('', 'searxng', 'brave', 'tavily'):
        return JsonResponse({'error': 'Unknown provider.'}, status=400)
    url = (data.get('web_search_url') or '').strip().rstrip('/')[:500]
    if provider == 'searxng':
        if not url:
            return JsonResponse({'error': 'SearXNG needs its URL.'}, status=400)
        try:
            validate_outbound_url(url, label='SearXNG URL')
        except OutboundURLError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    config.web_search_provider = provider
    config.web_search_url = url
    key = (data.get('web_search_key') or '').strip()
    if key != _AI_KEY_MASK:
        config.web_search_key = key[:255]
    config.save(update_fields=['web_search_provider', 'web_search_url', 'web_search_key', 'updated_at'])
    return JsonResponse({'ok': True, 'configured': ask_web.configured(config)})


@login_required
@require_http_methods(["POST"])
def site_aerodatabox_api(request):
    """Save (or, with {"test": true}, try) the AeroDataBox config. Admins only.

    The key is masked on render and only overwritten when the submitted value
    differs from the mask; a blank submission clears it. Same convention as
    turnstile_secret_key.
    """
    from . import flight_lookup
    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    config = SiteConfig.load()
    if data.get('test'):
        if not flight_lookup.configured(config):
            return JsonResponse({'ok': False, 'error': 'Save a key first.'})
        # Any well-known flight will do: what matters is that the key is
        # accepted. "No such flight today" still proves it, so only an error
        # message counts as a failure. Uncached, so this spends one call.
        legs, lerr = flight_lookup.lookup(config, 'BA117', timezone.localdate().isoformat(),
                                          use_cache=False)
        return JsonResponse({'ok': lerr is None, 'error': lerr, 'legs': len(legs)})

    prov = data.get('aerodatabox_provider')
    if prov in flight_lookup.PROVIDERS:
        config.aerodatabox_provider = prov
    key = (data.get('aerodatabox_key') or '').strip()
    if key != _AI_KEY_MASK:
        config.aerodatabox_key = key[:255]
    config.save(update_fields=['aerodatabox_provider', 'aerodatabox_key', 'updated_at'])
    return JsonResponse({'ok': True, 'configured': flight_lookup.configured(config)})


@login_required
@require_http_methods(["POST"])
def site_carto_api(request):
    """Save the instance's CARTO basemap API key. Admins only.

    Deliberately not masked the way turnstile_secret_key is: this key is
    embedded in the tile URL of every map the app draws, so it is already
    public to anyone who opens devtools — exactly like UserProfile.mapbox_token.
    Masking it would only stop the admin from checking what they had typed.
    """
    from .context_processors import bust_site_config

    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    carto_api_key = (data.get('carto_api_key') or '').strip()[:255]

    config = SiteConfig.load()
    config.carto_api_key = carto_api_key
    config.save(update_fields=['carto_api_key', 'updated_at'])
    bust_site_config()
    return JsonResponse({'ok': True, 'carto_api_key': carto_api_key})


@login_required
def site_basemaps_api(request):
    """Admin panel → Basemaps: the basemap catalog with the instance's on/off
    state and provider keys (GET), or a partial update (POST — only the keys
    present change, so each control autosaves alone). Admins only. Like
    carto_api_key the keys are client-side tile keys, so returned in clear."""
    from . import basemaps
    err = _require_admin(request)
    if err:
        return err
    config = SiteConfig.load()
    if request.method == 'POST':
        try:
            data = json.loads(request.body or '{}')
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        cfg = basemaps.sanitize_config(data, config.basemap_config)
        if cfg != (config.basemap_config or {}):
            config.basemap_config = cfg
            config.save(update_fields=['basemap_config', 'updated_at'])
            basemaps.bust_site_cache()
    profile = UserProfile.objects.filter(user=request.user).first()
    return JsonResponse({'ok': True, **basemaps.catalog_for(
        config.basemap_config, basemaps.carto_qs(), admin_profile=profile)})


@login_required
@require_http_methods(["POST"])
def site_fcm_api(request):
    """Save the instance's Firebase Cloud Messaging service-account credentials
    (Family Circle place-alert push notifications). Admins only.

    The JSON blob is a server-signing secret, not a client-embedded key, so
    it's masked on render and only overwritten here when the submitted value
    is non-empty and not the mask — same pattern as turnstile_secret_key.
    """
    from .push_tasks import bust_token_cache

    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    config = SiteConfig.load()
    raw = (data.get('fcm_service_account_json') or '').strip()
    if raw and raw != _AI_KEY_MASK:
        try:
            info = json.loads(raw)
            project_id = info['project_id']
        except (ValueError, KeyError):
            return JsonResponse(
                {'error': 'Not a valid Firebase service-account JSON file '
                          '(missing or malformed project_id).'}, status=400)
        config.fcm_service_account_json = raw
        config.fcm_project_id = project_id
        config.save(update_fields=['fcm_service_account_json', 'fcm_project_id', 'updated_at'])
        bust_token_cache()
    elif not raw:
        # Explicit clear: an empty submission (not the mask) removes the
        # credential outright rather than being ignored like an unchanged one.
        config.fcm_service_account_json = ''
        config.fcm_project_id = ''
        config.save(update_fields=['fcm_service_account_json', 'fcm_project_id', 'updated_at'])
        bust_token_cache()

    return JsonResponse({'ok': True, 'fcm_project_id': config.fcm_project_id,
                          'fcm_configured': bool(config.fcm_service_account_json)})


@login_required
@require_http_methods(["POST"])
def site_auto_download_api(request):
    """Toggle auto-download of new regions for road/subway/POI data.

    Each flag defaults on (see SiteConfig.auto_download_roads/subway/pois)
    — this just lets an admin turn one off, e.g. an instance
    whose Overpass mirror is unreliable and would rather trigger downloads by
    hand. See auto_download_tasks.py for the sweep that reads these.
    """
    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    config = SiteConfig.load()
    fields = ['updated_at']
    # Each flag is applied only when sent, so the Boundaries card (which posts
    # just its own) can't switch the other three off by omission.
    for name in ('auto_download_roads', 'auto_download_subway', 'auto_download_pois',
                 'auto_download_boundaries', 'auto_download_water'):
        if name in data:
            setattr(config, name, bool(data.get(name)))
            fields.append(name)
    config.save(update_fields=fields)
    return JsonResponse({'ok': True})


@login_required
def site_overpass_config_api(request):
    """Get or set the Overpass endpoints the downloads query. Admins only.

    Lives here rather than only in env because docker-compose.yml is gitignored
    and enumerates its env vars explicitly, so adding OVERPASS_URLS to .env
    alone never reaches the container. Blank means "use settings.OVERPASS_URLS",
    which is the built-in pool with the legacy OVERPASS_URL first if set.
    """
    err = _require_admin(request)
    if err:
        return err

    from django.core.cache import cache
    from . import overpass

    config = SiteConfig.load()
    if request.method == 'POST':
        try:
            data = _json_object(request.body or '{}')
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        raw = (data.get('overpass_urls') or '').strip()
        parsed = overpass.parse_endpoint_list(raw)
        if raw and not parsed:
            return JsonResponse(
                {'error': 'No usable endpoints — each line must be a full '
                          'http:// or https:// URL.'}, status=400)
        if len(parsed) > overpass.MAX_ENDPOINTS:
            return JsonResponse(
                {'error': f'Too many endpoints (max {overpass.MAX_ENDPOINTS}). '
                          'Each one is a potential attempt on every request.'}, status=400)
        from .net_utils import OutboundURLError, validate_outbound_url
        for url in parsed:
            try:
                validate_outbound_url(url, label=url)
            except OutboundURLError as exc:
                return JsonResponse({'error': str(exc)}, status=400)
        # Store the admin's text as typed (minus surrounding whitespace) so the
        # textarea round-trips; parsing happens at read time.
        config.overpass_urls = raw[:4000]
        config.save(update_fields=['overpass_urls', 'updated_at'])
        cache.delete(overpass.ENDPOINTS_CACHE_KEY)
        # The remembered endpoint may not be in the new list at all.
        cache.delete(overpass.LAST_GOOD_CACHE_KEY)

    return JsonResponse({
        'overpass_urls': config.overpass_urls,
        # The effective list, which is what the editor renders — so the built-in
        # defaults are reorderable and deletable like anything else rather than
        # being invisible until someone retypes them by hand.
        'resolved': overpass.endpoints(),
        'defaults': overpass.DEFAULT_POOL,
        'source': 'custom' if overpass.parse_endpoint_list(config.overpass_urls) else 'default',
    })


@login_required
@require_POST
def overpass_test_api(request):
    """Probe every configured Overpass endpoint. Admins only.

    Turns "the download says it failed" into a per-endpoint answer — reachable,
    how slow, or exactly which error — without having to read container logs or
    start a real download to find out.
    """
    err = _require_admin(request)
    if err:
        return err
    from . import overpass

    # Probe the list currently on screen when one is supplied, so an admin can
    # test an edit before committing to it. No new capability: an admin can
    # already point the saved config anywhere, and this is the same gate.
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    urls = overpass.parse_endpoint_list('\n'.join(data.get('endpoints') or []))
    results = overpass.probe_endpoints(urls=urls[:overpass.MAX_ENDPOINTS] or None)
    return JsonResponse({'ok': any(r['ok'] for r in results), 'endpoints': results})


@csrf_exempt
def contact_api(request):
    """Public contact form → email the instance contact address.

    Unauthenticated (the landing page is public). CSRF-exempt: the landing page
    is cached per-anonymous-visitor so an embedded token would mismatch, and a
    forged submission only mails the admin — no victim-side state changes. A
    filled ``website`` honeypot field is silently accepted as spam (returns ok
    without sending) so bots get no signal. Requires SMTP + a contact address.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed.'}, status=405)

    # Unauthenticated and it sends mail, so an unthrottled one is an
    # admin-mailbox flood and a fast way to burn the instance's SMTP
    # reputation. The honeypot alone only stops naive bots.
    if _rate_limited(request, 'contact', 5, 3600):
        return JsonResponse({'error': 'Too many messages. Please try again later.'}, status=429)

    from .context_processors import get_contact_email
    contact_to = get_contact_email()
    if not (email_enabled() and contact_to):
        return JsonResponse({'error': 'Contact form is unavailable.'}, status=400)

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, AttributeError):
        payload = request.POST

    # Honeypot — a real user never fills this hidden field.
    if (payload.get('website') or '').strip():
        return JsonResponse({'ok': True})

    name = (payload.get('name') or '').strip()[:120]
    sender_email = (payload.get('email') or '').strip()[:254]
    message = (payload.get('message') or '').strip()[:5000]
    if not sender_email or not message:
        return JsonResponse({'error': 'Email and message are required.'}, status=400)
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    try:
        validate_email(sender_email)
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid email address.'}, status=400)

    sent = send_contact_email(contact_to, name, sender_email, message)
    if not sent:
        return JsonResponse({'error': 'Could not send message. Try again later.'}, status=500)
    return JsonResponse({'ok': True})


# ---------------------------------------------------------------------------
# AI "Ask" — per-user config + chat (see tracker/ai_tasks.py)
# ---------------------------------------------------------------------------

# Shown in place of the real key on GET, and treated as "unchanged" on POST.
_AI_KEY_MASK = '••••••••'


@login_required
def profile_ai_config_api(request):
    """GET: whether AI Ask is enabled/configured for the requesting user (used
    by the mobile app to decide whether to show the Ask tab). POST: save the
    requesting user's own AI Ask config. The API key is only overwritten when
    a new (non-masked) value is supplied — mirrors the BackupConfig.secret_key
    pattern."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method != 'POST':
        return JsonResponse({'ai_ask_enabled': profile.ai_ask_enabled, 'configured': profile.ai_configured})

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    profile.ai_ask_enabled = bool(data.get('ai_ask_enabled'))
    _ai_url = (data.get('ai_base_url') or '').strip().rstrip('/')[:500]
    if _ai_url:
        try:
            validate_outbound_url(_ai_url, label='AI base URL')
        except OutboundURLError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    profile.ai_base_url = _ai_url
    profile.ai_model = (data.get('ai_model') or '').strip()[:200]
    profile.ai_system_prompt = (data.get('ai_system_prompt') or '').strip()
    profile.ai_allow_journals = bool(data.get('ai_allow_journals'))
    if 'ai_allow_web' in data:      # the box only shows when an admin set search up
        profile.ai_allow_web = bool(data.get('ai_allow_web'))

    new_key = (data.get('ai_api_key') or '').strip()
    if new_key and new_key != _AI_KEY_MASK:
        profile.ai_api_key = new_key[:500]

    profile.save(update_fields=[
        'ai_ask_enabled', 'ai_base_url', 'ai_model', 'ai_system_prompt',
        'ai_allow_journals', 'ai_allow_web', 'ai_api_key',
    ])
    return JsonResponse({'ok': True, 'configured': profile.ai_configured})


_SUMMARY_PERIODS = ('daily', 'weekly', 'monthly', 'yearly')
# The ?period= value the tracking-alert email uses for one-click unsubscribe.
# Not a cadence — alerts have no schedule — so it's kept out of _SUMMARY_PERIODS
# rather than bolted onto a tuple that drives summary_* field names.
_ALERTS_PERIOD = 'alerts'


@require_http_methods(["GET", "POST"])
def email_unsubscribe_view(request, token):
    """Unauthenticated recap-email preferences page. The token is the
    credential (same trust model as the password-reset link / trip-invite
    join link) so a logged-out recipient can act on it straight from their
    inbox. ?period=<cadence> on a GET one-click-unsubscribes from just that
    cadence before rendering the full form for further changes."""
    # The token is the credential. Be tolerant of the ways an email path mangles
    # it before it gets back here: plain-text line-wrapping can staple on
    # surrounding whitespace/newlines, and some mail scanners / click-trackers
    # case-fold the URL. Try the exact value first, then a trimmed
    # case-insensitive match (tokens are 24 random base64url chars, so a
    # case-folded collision between two users is astronomically unlikely).
    token = (token or '').strip()
    profile = (UserProfile.objects.filter(email_unsub_token=token)
               .select_related('user').first())
    if not profile and token:
        profile = (UserProfile.objects.filter(email_unsub_token__iexact=token)
                   .select_related('user').first())
    if not profile:
        return render(request, 'tracker/email_unsubscribe.html', {'invalid': True}, status=404)

    saved = False
    if request.method == 'POST':
        for period in _SUMMARY_PERIODS:
            setattr(profile, f'summary_{period}', bool(request.POST.get(f'summary_{period}')))
        # Tracking alerts ride on the same preferences page — a recipient acting
        # from their inbox shouldn't have to know which of the two systems sent
        # the mail they're trying to switch off.
        profile.alert_no_data_enabled = bool(request.POST.get('alert_no_data_enabled'))
        profile.save(update_fields=[f'summary_{p}' for p in _SUMMARY_PERIODS]
                     + ['alert_no_data_enabled'])
        saved = True
    # A GET no longer changes anything. ?period= used to switch a cadence off on
    # the spot, which meant a mail client's link prefetcher, a corporate URL
    # scanner or a spam filter following the link silently unsubscribed the
    # recipient — they would simply stop receiving mail with no idea why. The
    # cadence is now pre-selected in the form and confirmed with one button,
    # which is also what RFC 8058 one-click unsubscribe expects (a POST).
    one_click = request.GET.get('period') if request.method == 'GET' else None
    if one_click not in _SUMMARY_PERIODS and one_click != _ALERTS_PERIOD:
        one_click = None

    return render(request, 'tracker/email_unsubscribe.html', {
        'profile': profile,
        'saved': saved,
        'one_click_period': one_click,
    })


@login_required
def profile_summary_email_api(request):
    """GET: the user's summary-email cadence flags + whether the feature is
    available (SMTP + AI both configured). POST: save the four cadence toggles,
    or (with ``test`` set) fire an immediate test send of one cadence. Mirrors
    profile_ai_config_api. See tracker/summary_email_tasks.py."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    available = bool(email_enabled() and profile.ai_configured)

    if request.method != 'POST':
        return JsonResponse({
            'available': available,
            'email_enabled': email_enabled(),
            'ai_configured': profile.ai_configured,
            'summary_daily': profile.summary_daily,
            'summary_weekly': profile.summary_weekly,
            'summary_monthly': profile.summary_monthly,
            'summary_yearly': profile.summary_yearly,
        })

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    # Test send: fire one cadence immediately (bypasses due-check, no cursor change).
    test_period = data.get('test')
    if test_period:
        if not available:
            return JsonResponse(
                {'error': 'Summary emails need both SMTP and AI Ask configured.'}, status=400)
        from .summary_email_tasks import send_summary_now
        send_summary_now(request.user.id, str(test_period))
        return JsonResponse({'ok': True, 'test': True})

    profile.summary_daily = bool(data.get('summary_daily'))
    profile.summary_weekly = bool(data.get('summary_weekly'))
    profile.summary_monthly = bool(data.get('summary_monthly'))
    profile.summary_yearly = bool(data.get('summary_yearly'))
    profile.save(update_fields=[
        'summary_daily', 'summary_weekly', 'summary_monthly', 'summary_yearly',
    ])
    return JsonResponse({'ok': True, 'available': available})


_ALERT_HOUR_PRESETS = (1, 2, 3, 6, 12, 24, 48, 72, 168)


def _alert_hour_choices(current):
    """``[{value, label, selected}]`` for the alert-threshold dropdown.

    Built server-side rather than hardcoded in the template so a stored value
    outside the preset list (set by hand, or left behind by a future change to
    the presets) still appears and stays selected. Without that the browser
    would silently fall back to the first option, and the card's autosave would
    then quietly rewrite the user's threshold to 1 hour.
    """
    hours = set(_ALERT_HOUR_PRESETS)
    if current:
        hours.add(int(current))
    hours = sorted(hours)

    def _label(h):
        if h == 1:
            return '1 hour'
        if h % 24 == 0 and h >= 24:
            days = h // 24
            if days == 7:
                return '1 week'
            return '1 day' if days == 1 else f'{days} days'
        return f'{h} hours'

    return [{'value': h, 'label': _label(h), 'selected': h == current} for h in hours]


@login_required
def profile_alerts_api(request):
    """GET: the user's no-data alert config + whether the feature is available
    (SMTP configured and the account has an email address). POST: save the
    toggle + threshold, or (with ``test`` set) fire an immediate test send.

    Unlike profile_summary_email_api this does NOT require AI Ask — the alert is
    a plain operational notice with nothing to narrate. See tracker/alert_tasks.py."""
    from . import alert_tasks

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    available = bool(email_enabled() and request.user.email)

    if request.method != 'POST':
        last_ts, device_name = (None, '')
        if available:
            last_ts, device_name = alert_tasks.latest_fix(request.user)
        return JsonResponse({
            'available': available,
            'email_enabled': email_enabled(),
            'has_email': bool(request.user.email),
            'alert_no_data_enabled': profile.alert_no_data_enabled,
            'alert_no_data_hours': profile.alert_no_data_hours,
            'last_point': last_ts.isoformat() if last_ts else None,
            'last_point_device': device_name,
            'last_alert_sent': (profile.alert_no_data_sent_at.isoformat()
                                if profile.alert_no_data_sent_at else None),
            'min_hours': alert_tasks.MIN_HOURS,
            'max_hours': alert_tasks.MAX_HOURS,
        })

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    # Test send: fire one alert immediately against the user's real current data
    # (bypasses the enabled flag, threshold and per-outage dedupe; no cursor change).
    if data.get('test'):
        if not available:
            return JsonResponse(
                {'error': 'Alerts need SMTP configured and an email address on your account.'},
                status=400)
        alert_tasks.send_alert_now(request.user.id)
        return JsonResponse({'ok': True, 'test': True})

    enabled = bool(data.get('alert_no_data_enabled'))
    hours = alert_tasks.clamp_hours(data.get('alert_no_data_hours'),
                                    default=profile.alert_no_data_hours)
    fields = ['alert_no_data_enabled', 'alert_no_data_hours']
    # Re-arm on any config change: a threshold the user just lowered (or an alert
    # they just switched back on) should be evaluated against the current outage
    # from scratch, not suppressed by a cursor left over from the old settings.
    if enabled != profile.alert_no_data_enabled or hours != profile.alert_no_data_hours:
        profile.alert_no_data_last_point = None
        fields.append('alert_no_data_last_point')
    profile.alert_no_data_enabled = enabled
    profile.alert_no_data_hours = hours
    profile.save(update_fields=fields)
    return JsonResponse({
        'ok': True,
        'available': available,
        'alert_no_data_enabled': profile.alert_no_data_enabled,
        'alert_no_data_hours': profile.alert_no_data_hours,
    })


@login_required
def profile_appearance_api(request):
    """Get or set the account's appearance (Settings → Appearance).

    GET returns the stored appearance, sanitized, plus the preset it matches
    ('' for a custom mix). POST takes a full or partial appearance (or just
    {"preset": id}), runs it through appearance.sanitize, so unknown facets
    or extras can never be stored, and saves it. {"reset": true} clears it,
    which hands the choice back to Field Journal. Web-only, CSRF-checked."""
    from . import appearance as ap
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method == 'POST':
        try:
            data = json.loads(request.body or '{}')
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        if data.get('reset'):
            profile.appearance = {}
        else:
            # A look change that doesn't name a layout must not flip the UI
            # back to Classic: layout is not part of a look.
            if 'layout' not in data and profile.appearance:
                data = dict(data, layout=ap.sanitize(profile.appearance)['layout'])
            profile.appearance = ap.sanitize(data)
        profile.save(update_fields=['appearance'])
    app = ap.sanitize(profile.appearance) if profile.appearance else ap.sanitize({})
    return JsonResponse({'appearance': app, 'preset': ap.matching_preset(app), 'stored': bool(profile.appearance)})


@login_required
def profile_mapbox_token_api(request):
    """Get or set the requesting user's Mapbox access token. Stored server-side
    so the token follows the user to every device — the web map and the mobile
    app both read it (mobile is read-only; the token is only set here / from
    Settings on the web). It's a public token by design, so it's returned in
    full (not masked)."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method == 'POST':
        try:
            data = _json_object(request.body or '{}')
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        profile.mapbox_token = (data.get('mapbox_token') or '').strip()[:500]
        profile.save(update_fields=['mapbox_token'])
        return JsonResponse({'ok': True, 'mapbox_token': profile.mapbox_token})
    return JsonResponse({'mapbox_token': profile.mapbox_token})


@login_required
def profile_distance_unit_api(request):
    """Get or set the requesting user's distance-unit preference ('kmh'/'mph').

    Server-side mirror of the roamly_speed_unit localStorage key — the map and
    stats pages keep reading localStorage directly (no round trip needed for
    those), this endpoint exists so the summary-email background job, which
    has no browser to ask, can still honor the user's unit."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method == 'POST':
        try:
            data = _json_object(request.body or '{}')
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid request.'}, status=400)
        unit = data.get('distance_unit')
        if unit in ('kmh', 'mph'):
            profile.distance_unit = unit
            profile.save(update_fields=['distance_unit'])
        return JsonResponse({'ok': True, 'distance_unit': profile.distance_unit})
    return JsonResponse({'distance_unit': profile.distance_unit})


@login_required
def profile_intro_seen_api(request):
    """Mark the requesting user's first-run welcome tour (RoamlyIntro) as seen,
    so it never auto-triggers again. Called once, client-side, the moment the
    tour actually starts (not on every page load) — a manual replay from
    Settings runs the tour client-side without touching this flag."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method == 'POST':
        if not profile.intro_seen:
            profile.intro_seen = True
            profile.save(update_fields=['intro_seen'])
        return JsonResponse({'ok': True})
    return JsonResponse({'intro_seen': profile.intro_seen})


@login_required
def totp_status_api(request):
    """Whether TOTP is enabled + remaining unused backup codes, so the
    settings page can repaint after setup/regenerate without a full reload."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    remaining = (TOTPBackupCode.objects.filter(user=request.user, used_at__isnull=True).count()
                 if profile.totp_enabled else 0)
    return JsonResponse({'enabled': profile.totp_enabled, 'backup_codes_remaining': remaining})


@login_required
@require_POST
def totp_setup_api(request):
    """Start (or restart) enrollment: mint a fresh secret, not yet enabled
    until totp_confirm_api verifies possession of it. Restarting overwrites
    any earlier unconfirmed secret — nothing is trusted until confirmed, so
    an abandoned setup attempt can't leave a stale secret behind."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    import pyotp
    secret = pyotp.random_base32()
    profile.totp_secret = secret
    profile.totp_enabled = False
    profile.save(update_fields=['totp_secret', 'totp_enabled'])
    otpauth_url, qr_code = _totp_qr_data_uri(secret, request.user)
    return JsonResponse({'secret': secret, 'otpauth_url': otpauth_url, 'qr_code': qr_code})


@login_required
@require_POST
def totp_confirm_api(request):
    """Finish enrollment: the submitted code must validate against the secret
    minted by totp_setup_api, proving the authenticator app is actually
    configured before TOTP starts gating logins. Also mints backup codes."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.totp_secret:
        return JsonResponse({'status': 'error', 'message': 'Start setup first.'}, status=400)
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid request.'}, status=400)
    import pyotp
    code = (data.get('code') or '').strip()
    if not pyotp.TOTP(profile.totp_secret).verify(code, valid_window=1):
        return JsonResponse({'status': 'error', 'message': 'Invalid code.'}, status=400)
    profile.totp_enabled = True
    profile.save(update_fields=['totp_enabled'])
    codes = _generate_totp_backup_codes(request.user)
    _log_action(request, 'totp_enable')
    return JsonResponse({'status': 'ok', 'backup_codes': codes})


@login_required
@require_POST
def totp_disable_api(request):
    """Disable TOTP and wipe the secret + backup codes. Requires the account
    password rather than a TOTP code, so losing the authenticator app doesn't
    also lock the user out of turning 2FA off."""
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid request.'}, status=400)
    if not request.user.check_password(data.get('password') or ''):
        return JsonResponse({'status': 'error', 'message': 'Incorrect password.'}, status=400)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.totp_enabled = False
    profile.totp_secret = ''
    profile.save(update_fields=['totp_enabled', 'totp_secret'])
    TOTPBackupCode.objects.filter(user=request.user).delete()
    _log_action(request, 'totp_disable')
    return JsonResponse({'status': 'ok'})


@login_required
@require_POST
def totp_backup_codes_regenerate_api(request):
    """Invalidate all existing backup codes and mint a fresh set. Requires a
    valid TOTP code (proves the app still works), unlike disable which
    requires the password — this is routine maintenance for someone who
    already has 2FA working, not an account-recovery path."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.totp_enabled:
        return JsonResponse({'status': 'error', 'message': 'TOTP is not enabled.'}, status=400)
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Invalid request.'}, status=400)
    import pyotp
    code = (data.get('code') or '').strip()
    if not pyotp.TOTP(profile.totp_secret).verify(code, valid_window=1):
        return JsonResponse({'status': 'error', 'message': 'Invalid code.'}, status=400)
    codes = _generate_totp_backup_codes(request.user)
    _log_action(request, 'totp_regen_backup')
    return JsonResponse({'status': 'ok', 'backup_codes': codes})


@login_required
@require_POST
def ask_test_api(request):
    """Probe the user's AI provider (no tools) so Settings can show a precise
    diagnosis. Tests posted values when given (so you can test before saving),
    falling back to the stored key when the key field is blank/masked."""
    from . import ai_tasks
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    # Build a transient (unsaved) profile view from posted overrides.
    base_url = (data.get('ai_base_url') or profile.ai_base_url or '').strip().rstrip('/')
    model = (data.get('ai_model') or profile.ai_model or '').strip()
    posted_key = (data.get('ai_api_key') or '').strip()
    api_key = posted_key if (posted_key and posted_key != _AI_KEY_MASK) else profile.ai_api_key
    if not (base_url and api_key and model):
        return JsonResponse({'ok': False, 'error': 'Enter a base URL, API key, and model first.'})

    profile.ai_base_url, profile.ai_api_key, profile.ai_model = base_url, api_key, model
    ok, err = ai_tasks.test_connection(profile)
    return JsonResponse({'ok': ok, 'error': err})


@csrf_exempt
@login_required
@require_POST
def ask_api(request):
    """Run one Ask turn: take the client's message history, run the tool-calling
    loop scoped to this user, and return the assistant's reply.

    CSRF-exempt so the mobile app (session cookie, no CSRF token) can POST here,
    matching the other mobile-hit endpoints. Session auth still required."""
    err = _require_api_intent(request)
    if err:
        return err
    from . import ai_tasks
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.ai_ask_enabled:
        return JsonResponse({'error': 'AI Ask is disabled.'}, status=403)
    if not profile.ai_configured:
        return JsonResponse({'error': 'AI Ask is not configured.'}, status=503)

    try:
        body = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError, AttributeError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    messages = body.get('messages', [])
    tz_offset = body.get('tz_offset', 0)
    if not isinstance(messages, list):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    from . import journal_lock
    info = {}
    try:
        reply = ai_tasks.run_ask(request.user, messages, profile, tz_offset=tz_offset,
                                 journals_unlocked=journal_lock.is_unlocked(request, profile),
                                 info=info)
    except ai_tasks.AIProviderError as e:
        return JsonResponse({'error': str(e)}, status=502)
    except Exception:
        logger.exception('ask_api failed')
        return JsonResponse({'error': 'Something went wrong answering that.'}, status=500)
    # journal_locked: the app shows its unlock sheet, then asks again.
    return JsonResponse({'reply': reply, 'journal_locked': bool(info.get('journal_locked'))})


# ---------------------------------------------------------------------------
# Location API
# ---------------------------------------------------------------------------

_DEVICE_ID_MAX = 100  # Device.device_id; longer is a DataError on Postgres


def _parse_push_timestamp(value):
    """A pushed timestamp as a datetime: epoch seconds or ISO 8601.

    A missing value means "now" (clients that send no time). Anything present
    but unreadable raises ValueError: storing it as "now" would put the point
    at the wrong moment of the user's history for good.
    """
    if value in (None, '', 0):
        return timezone.now()
    try:
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                pass
        return datetime.fromtimestamp(int(value), tz=dt_timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError) as e:
        raise ValueError('unreadable timestamp') from e


def _note_upload(request, **stats):
    """Leave an upload's counts for RequestLoggingMiddleware, which writes the
    UploadBatch row with the status, timing and size only it knows.

    Keys: user_id, devices, submitted, stored, duplicates, rejected, oldest,
    newest. Never raises: the upload log must not fail an upload.
    """
    try:
        request._upload_stats = stats
    except Exception:
        pass


def _already_stored(points):
    """How many of ``points`` (unsaved Location objects) the database already
    holds, counting repeats within the list, or None if the check failed.

    Asked before the insert because ``bulk_create(ignore_conflicts=True)``
    returns every object whether it was written or not. One indexed query per
    device; the read-back matches hw_upload's (rounded to 7 places, as stored).
    """
    try:
        stamps = defaultdict(set)
        for p in points:
            stamps[p.device_id].add(p.timestamp)
        present = set()
        for dev_id, ts_set in stamps.items():
            present.update(
                (dev_id, ts, round(lat, 7), round(lon, 7))
                for ts, lat, lon in Location.objects.filter(device_id=dev_id, timestamp__in=ts_set)
                .values_list('timestamp', 'latitude', 'longitude')
            )
        seen = set()
        dupes = 0
        for p in points:
            key = (p.device_id, p.timestamp, round(p.latitude, 7), round(p.longitude, 7))
            if key in present or key in seen:
                dupes += 1
            seen.add(key)
        return dupes
    except Exception:
        logger.exception('upload log: duplicate check failed')
        return None


def _upload_span(points):
    """(oldest, newest) timestamp of a list of Location-like objects."""
    if not points:
        return None, None
    stamps = [p.timestamp for p in points]
    return min(stamps), max(stamps)


@csrf_exempt
@require_http_methods(["POST", "GET"])
def push_location(request):
    """Receive location data from mobile devices (OwnTracks + standard format)."""
    user = get_api_key_user(request, allow_query=True)
    if not user:
        return JsonResponse({"error": "Invalid or missing API key"}, status=401)

    if request.method == "GET":
        data = dict(request.GET)
        data = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in data.items()}
    elif hasattr(request, '_cached_json_body'):
        data = request._cached_json_body
    else:
        try:
            data = json.loads(request.body.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Fallback to form-encoded POST data
            if request.POST:
                data = dict(request.POST)
                data = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in data.items()}
            else:
                return JsonResponse({"error": "Invalid JSON"}, status=400)

    # A 400 with a JSON "error" is the contract with the uploaders: it means
    # *this point* can never be stored, so they may set it aside. Everything
    # else (5xx, 404, a proxy's page) means "keep it and try again".
    if not isinstance(data, dict):
        return JsonResponse({"error": "Expected a JSON object"}, status=400)

    # Detect format
    if data.get("_type") == "location":
        device_id = data.get("tid") or data.get("device_id", "unknown")
        latitude = data.get("lat")
        longitude = data.get("lon")
        timestamp = data.get("tst")
        altitude = data.get("alt")
        accuracy = data.get("acc")
        speed = data.get("vel")
        battery = data.get("batt")
    else:
        device_id = data.get("device_id")
        latitude = data.get("latitude")
        longitude = data.get("longitude")
        timestamp = data.get("timestamp")
        altitude = data.get("altitude")
        accuracy = data.get("accuracy")
        speed = data.get("speed")
        battery = data.get("battery")

    if not device_id:
        return JsonResponse({"error": "device_id required"}, status=400)
    if latitude is None or longitude is None:
        return JsonResponse({"error": "latitude and longitude required"}, status=400)

    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid latitude/longitude"}, status=400)

    # Only the impossible is rejected here. Quality filtering (speed, accuracy, teleports)
    # belongs on the device, where it is reversible and has the neighbouring fixes to reason
    # about; the server refusing a point loses it for good.
    if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
        return JsonResponse({"error": "latitude/longitude out of range"}, status=400)

    try:
        timestamp = _parse_push_timestamp(timestamp)
    except ValueError:
        return JsonResponse({"error": "Invalid timestamp"}, status=400)
    if len(str(device_id)) > _DEVICE_ID_MAX:
        return JsonResponse({"error": "device_id too long"}, status=400)

    device, _ = Device.objects.get_or_create(
        user=user, device_id=str(device_id),
        defaults={'name': str(device_id)}
    )

    loc_defaults = {
        'altitude': _safe_float(altitude),
        'accuracy': _safe_float(accuracy),
        'speed': _safe_float(speed),
        'battery': _safe_float(battery),
    }

    try:
        with transaction.atomic():
            location = Location.objects.create(
                device=device,
                latitude=latitude,
                longitude=longitude,
                timestamp=timestamp,
                **loc_defaults,
            )
        created = True
    except IntegrityError:
        # Duplicate location (same device+lat+lng+timestamp) — return existing
        location = Location.objects.filter(
            device=device, latitude=latitude,
            longitude=longitude, timestamp=timestamp,
        ).first()
        if location is None:
            # Not a duplicate, so nothing was stored: the phone must keep it.
            logger.exception('push_location: point was not stored')
            return JsonResponse({"error": "Could not store the point"}, status=503)
        created = False

    if created and location:
        # Geocoding is deliberately OFF the request path. A blocking Nominatim call
        # here (up to 10s/point, and rate-limited above ~1 req/sec) was stalling
        # every upload and starving the mobile uploader into multi-minute backoff
        # gaps. New points land with city='' and get labelled by the background
        # cluster worker instead — kicked here, fire-and-forget, debounced.
        ensure_auto_geocode(user.id)
        # Family Circle place enter/exit detection — same fire-and-forget
        # thread shape as the geocode trigger just above, but not debounced
        # (see tracker/family_tasks.py for why). No-ops immediately for the
        # overwhelming majority of pushes, from users in no circle at all.
        ensure_family_geofence_check(user.id, [(str(device_id), latitude, longitude, timestamp)])

    _bust_user_cache(user.id)
    _note_upload(request, user_id=user.id, devices=str(device_id), submitted=1,
                 stored=1 if created else 0, duplicates=0 if created else 1,
                 oldest=timestamp, newest=timestamp)
    loc_id = location.id if location else None
    return JsonResponse({"status": "ok", "location_id": loc_id, "device": str(device_id)})


@csrf_exempt
@require_http_methods(["POST"])
def push_location_batch(request):
    """Batch-upload up to 500 location points in a single request.
    Accepts a JSON array of point objects (same fields as /api/push/).
    Duplicates are silently skipped via INSERT … ON CONFLICT DO NOTHING.
    Used by the mobile uploader to drain large offline backlogs in far fewer
    HTTP round-trips than the single-point endpoint."""
    user = get_api_key_user(request)
    if not user:
        return JsonResponse({"error": "Invalid or missing API key"}, status=401)

    try:
        points_data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if not isinstance(points_data, list):
        return JsonResponse({"error": "Expected JSON array"}, status=400)

    if len(points_data) > 500:
        return JsonResponse({"error": "Batch too large (max 500)"}, status=400)

    devices = {}
    to_create = []
    rejected = 0  # points that can never be stored, reported back to the uploader

    for raw in points_data:
        if not isinstance(raw, dict):
            rejected += 1
            continue
        device_id = str(raw.get("device_id") or "").strip()
        if not device_id or len(device_id) > _DEVICE_ID_MAX:
            rejected += 1
            continue
        try:
            lat = float(raw["latitude"])
            lng = float(raw["longitude"])
            ts = _parse_push_timestamp(raw.get("timestamp"))
        except (KeyError, TypeError, ValueError, OverflowError):
            rejected += 1
            continue
        # Impossible coordinates only — see push_location.
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
            rejected += 1
            continue

        if device_id not in devices:
            device, _ = Device.objects.get_or_create(
                user=user, device_id=device_id, defaults={'name': device_id}
            )
            devices[device_id] = device

        loc_obj = Location(
            device=devices[device_id],
            latitude=lat,
            longitude=lng,
            timestamp=ts,
            altitude=_safe_float(raw.get("altitude")),
            accuracy=_safe_float(raw.get("accuracy")),
            speed=_safe_float(raw.get("speed")),
            battery=_safe_float(raw.get("battery")),
        )
        # bulk_create() below bypasses Location.save(), which is what normally
        # populates the PostGIS `location` PointField from lat/lon. Without this,
        # every batch-uploaded point has location=NULL and is invisible to all
        # spatial queries (Places membership/last-seen, "have I been here",
        # search, map "my places") — freezing them at the last single-pushed
        # point. Set it here exactly as save() and the restore path do.
        if HAS_POSTGIS and Point:
            loc_obj.location = Point(lng, lat, srid=4326)
        to_create.append(loc_obj)

    accepted = 0
    oldest, newest = _upload_span(to_create)
    dupes = _already_stored(to_create) if to_create else 0
    stats = {'user_id': user.id, 'devices': ','.join(devices), 'submitted': len(points_data),
             'oldest': oldest, 'newest': newest}
    if to_create:
        try:
            created = Location.objects.bulk_create(to_create, ignore_conflicts=True)
            accepted = len(created)
            stats.update(stored=None if dupes is None else len(to_create) - dupes, duplicates=dupes)
        except Exception:
            logger.exception('push_location_batch: bulk insert failed, saving point by point')
            stored, bad, failed = _save_points_one_by_one(to_create)
            accepted = stored
            rejected += bad
            stats.update(stored=stored, rejected=rejected)
            if failed:
                _note_upload(request, **stats)
                # Answering 200 would make the phone drop points that were never
                # written. Duplicates make the retry of the stored ones harmless.
                _bust_user_cache(user.id)
                return JsonResponse({"error": "Could not store every point"}, status=503)
        ensure_auto_geocode(user.id)
        # Only the newest point per device — a reconnecting phone draining a
        # day's offline backlog must not replay a day of enter/exit events.
        newest_per_device = {}
        for loc_obj in to_create:
            prev = newest_per_device.get(loc_obj.device_id)
            if prev is None or loc_obj.timestamp > prev[3]:
                newest_per_device[loc_obj.device_id] = (
                    loc_obj.device.device_id, loc_obj.latitude, loc_obj.longitude, loc_obj.timestamp,
                )
        ensure_family_geofence_check(user.id, newest_per_device.values())
        _bust_user_cache(user.id)

    stats.setdefault('stored', 0)
    stats['rejected'] = rejected
    _note_upload(request, **stats)
    return JsonResponse({"status": "ok", "accepted": accepted, "submitted": len(to_create),
                         "rejected": rejected})


def _save_points_one_by_one(points):
    """Save points individually after a failed bulk insert: (stored, bad, failed).

    ``bad`` points hold a value the database will never take; ``failed`` ones
    might succeed later (database down, disk full), so the caller must say so.
    A duplicate counts as stored.
    """
    stored = bad = failed = 0
    for loc in points:
        try:
            with transaction.atomic():
                loc.save()
            stored += 1
        except IntegrityError:
            if Location.objects.filter(device=loc.device, latitude=loc.latitude,
                                       longitude=loc.longitude, timestamp=loc.timestamp).exists():
                stored += 1
            else:
                failed += 1
        except (DataError, ValueError, OverflowError):
            bad += 1
        except Exception:
            logger.exception('push_location_batch: point was not stored')
            failed += 1
    return stored, bad, failed


# Map place filter: ?city=&state=&country= narrows every map data endpoint to
# points geocoded to that place — what a click on a Visits row opens. Exact
# matches on the stored labels (each has its own index), because those are the
# very strings the Visits page grouped by.
#
# ``boundary`` is a Boundary id, for what Achievements links to: counties and
# regions abroad have no stored label, so they are matched on the polygon. The
# ::geometry cast only rechecks what the geography index's && already narrowed.
_PLACE_FILTER_FIELDS = ('city', 'state', 'country')
_BOUNDARY_MATCH_SQL = 'ST_Intersects({col}::geometry, (SELECT geom FROM tracker_boundary WHERE id = {param}))'


def _place_filter(get):
    """The place filter in a request's query string, as {field: value}."""
    out = {}
    for f in _PLACE_FILTER_FIELDS:
        v = (get.get(f) or '').strip()
        if v:
            out[f] = v[:200]
    boundary = (get.get('boundary') or '').strip()
    if HAS_POSTGIS and boundary.isascii() and boundary.isdigit() and len(boundary) <= 18:
        out['boundary'] = boundary
    return out


def _place_tag(place):
    """Cache-key fragment for a place filter."""
    values = [place.get(f, '') for f in (*_PLACE_FILTER_FIELDS, 'boundary')]
    return hashlib.sha1('|'.join(values).encode()).hexdigest()[:16]


def _filter_by_place(qs, place):
    labels = {f: v for f, v in place.items() if f != 'boundary'}
    if labels:
        qs = qs.filter(**labels)
    if 'boundary' not in place:
        return qs
    boundary_id = int(place['boundary'])
    geom = Boundary.objects.filter(pk=boundary_id).values_list('geom', flat=True).first()
    if geom is None:
        return qs.none()
    xmin, ymin, xmax, ymax = geom.extent
    # Past 180 degrees wide is a shape across the date line (Aleutians West),
    # whose extent is the whole globe and useless as a bounding box.
    if xmax - xmin < 180:
        bbox = Polygon.from_bbox((xmin, ymin, xmax, ymax))
        bbox.srid = 4326
        qs = qs.filter(location__bboverlaps=bbox)
    match = _BOUNDARY_MATCH_SQL.format(col='"tracker_location"."location"', param='%s')
    return qs.extra(where=[match], params=[boundary_id])


def _apply_place_filter(qs, get):
    place = _place_filter(get)
    return _filter_by_place(qs, place) if place else qs


# Transport-mode filter (``?modes=walk,cycle,none``), the map sidebar's
# "transport" buttons. Values are the Location.transport_mode codes plus
# ``none`` for unclassified (''), which is every point recorded since the
# manual detection job last ran, so it has to be selectable like any mode.
_MODE_FILTER_VALUES = ('still', 'walk', 'cycle', 'vehicle', 'plane', 'boat', 'none')


def _mode_filter(get):
    """The transport-mode filter in a query string, as a sorted tuple of stored
    ``transport_mode`` values ('' = unclassified).

    ``None`` means no narrowing: the param is absent, or it names every mode.
    An empty tuple (``modes=`` with nothing ticked) matches nothing, which is
    what a map with every mode switched off should show.
    """
    raw = get.get('modes')
    if raw is None:
        return None
    picked = {m for m in raw.split(',') if m in _MODE_FILTER_VALUES}
    if len(picked) == len(_MODE_FILTER_VALUES):
        return None
    return tuple(sorted('' if m == 'none' else m for m in picked))


def _mode_tag(user_id, modes):
    """Cache-key fragment for a mode filter. Carries the label generation, since
    the aggregates it keys (tiles, overview cells) outlive a relabel otherwise."""
    from .transport_tasks import transport_gen
    return f"m={','.join(m or 'none' for m in modes)}:{transport_gen(user_id)}"


def _apply_mode_filter(qs, get):
    modes = _mode_filter(get)
    return qs.filter(transport_mode__in=modes) if modes is not None else qs


def _filled_points(user, get, start=None, end=None, bbox=None):
    """Auto gap-fill points (``gapfill_tasks.filled_rows``) for one map read.

    Only when the request asks (``filled=1``): every map but the editor does,
    and the editor keeps them on its own undoable layer. They are drawn in line with the recorded track, so they follow the same
    device and time filters. A place filter leaves them out (they carry no
    geocode), and so does a transport filter that hides driving, the only mode
    they are made for. Each row also gets ``device_str`` and ``device_name``.
    """
    if get.get('filled') != '1' or _place_filter(get):
        return []
    modes = _mode_filter(get)
    if modes is not None and 'vehicle' not in modes:
        return []
    from . import gapfill_tasks
    devs = Device.objects.filter(user=user)
    if get.get('device_id'):
        devs = devs.filter(device_id=get.get('device_id'))
    meta = {d.id: d for d in devs}
    if not meta:
        return []
    rows = gapfill_tasks.filled_rows(meta.keys(), start, end, bbox)
    for r in rows:
        d = meta[r['device_id']]
        r['device_str'] = d.device_id
        r['device_name'] = d.name or d.device_id
    return rows


def _fill_from_previous(points, keys, ts='ts'):
    """Sort ``points`` by time and give each filled one the ``keys`` of the
    recorded point before it (city, mode...), so it reads as part of that drive."""
    points.sort(key=lambda p: p[ts])
    prev = None
    for p in points:
        if p.get('filled'):
            if prev is not None:
                for k in keys:
                    p[k] = prev.get(k)
        else:
            prev = p
    return points


def _json_object(raw):
    """``json.loads(raw)`` that only accepts an object.

    Handlers parse the body in try/except (JSONDecodeError or ValueError) and
    then call ``data.get``; a valid but non-object body ("[]", "\"x\"", "1")
    got past the except and raised AttributeError there, a 500. A non-object
    now raises JSONDecodeError (a ValueError), so it takes the handler's own
    bad-JSON branch.
    """
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise json.JSONDecodeError('Expected a JSON object', str(raw)[:40], 0)
    return data


def _iso_dt(raw):
    """``datetime.fromisoformat`` for an adventure's start or end, refusing
    years outside 1900..9998 with ValueError: at the edges, moving the value
    to UTC (aware_local, or Postgres on save) overflowed into a 500."""
    dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    if not 1900 <= dt.year <= 9998:
        raise ValueError('year out of range')
    return dt


def _checked_range(start_date, end_date):
    """``(start_date, end_date)`` as given, or ``(None, None)`` if either will
    not parse as an ISO date in years 1900..9998.

    Each range view parsed the pair inside try/except and on failure just
    skipped the filter, so ?start_date=abc&end_date=abc ran over the user's
    whole history: the slowest request the endpoint can serve, from a typo.
    Dropping a bad pair here sends the view down its normal no-range path
    (the default hours window) instead.
    """
    if not (start_date and end_date):
        return start_date, end_date
    try:
        a, b = datetime.fromisoformat(start_date), datetime.fromisoformat(end_date)
    except (TypeError, ValueError):
        return None, None
    if not (1900 <= a.year <= 9998 and 1900 <= b.year <= 9998):
        return None, None
    return start_date, end_date


def _int_param(raw, default, lo, hi):
    """A whole-number query parameter clamped to lo..hi, or ``default`` when it
    is missing or not a number. A bare int() on ?limit=, ?offset= or ?page=
    turned a typo into a 500."""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(v, hi))


# The widest window a ?hours= may ask for: 50 years, as the data-source list allows.
_MAX_HOURS = 24 * 365 * 50


def _hours_param(raw, default=24):
    """A ``?hours=`` value as a whole number of hours in 1.._MAX_HOURS.

    Views parsed it with a bare int() and fed it to timedelta, so "abc" raised
    ValueError and a huge or negative number an OverflowError, both a 500 on
    the map, stats and distance endpoints. Anything unusable falls back to
    ``default``; anything out of range is clamped.
    """
    try:
        h = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(h, _MAX_HOURS))


@login_required
def locations_bounds_api(request):
    """Return the bounding box of all user locations matching current filters. Fast — no point data returned."""
    device_id = request.GET.get('device_id')
    all_time = request.GET.get('all')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    start_date, end_date = _checked_range(start_date, end_date)
    hours = request.GET.get('hours', '24')

    qs = Location.objects.filter(device__user=request.user)

    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end_dt = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end_dt):
                end_dt = aware_local(end_dt, end_of_day=True)
            qs = qs.filter(timestamp__gte=start, timestamp__lte=end_dt)
        except (ValueError, TypeError):
            pass
    elif not all_time:
        qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=_hours_param(hours)))

    if device_id:
        qs = qs.filter(device__device_id=device_id)
    qs = _apply_place_filter(qs, request.GET)
    qs = _apply_mode_filter(qs, request.GET)

    agg = qs.aggregate(
        min_lat=Min('latitude'), max_lat=Max('latitude'),
        min_lng=Min('longitude'), max_lng=Max('longitude'),
    )

    if agg['min_lat'] is None:
        return JsonResponse({'bounds': None})

    return JsonResponse({'bounds': [
        [agg['min_lng'], agg['min_lat']],
        [agg['max_lng'], agg['max_lat']],
    ]})


def _stable_thin(points, max_points):
    """Thin `points` (dicts with an 'id') to at most ~`max_points`, keeping the
    same points from one request to the next.

    Taking every Nth point by position (`points[::n]`) picks a different set
    whenever the window's start moves — which a "last 7/30 days" range does with
    every push — so each reload asked to road-snap thousands of points it had
    never seen, every one a cache miss and a nearest-road search. This keeps a
    point when the top `k` bits of a multiplicative hash of its id are zero, so
    the choice depends on the point alone. The keep rate is a power of two, and
    a point kept at 1-in-2^(k+1) is also kept at 1-in-2^k, so even when `k`
    changes the surviving points are a subset of what was already cached.
    """
    k = 0
    while (len(points) >> k) > max_points:
        k += 1
    if k == 0:
        return points
    shift = 32 - k
    return [p for p in points if ((p['id'] * 2654435761) & 0xFFFFFFFF) >> shift == 0]


@login_required
def track_api(request):
    """Return GPS track as decimated path per device — single request, no tiles.

    Returns at most MAX_POINTS_PER_DEVICE coordinates per device, evenly sampled,
    so the response is fast regardless of time range. Cached in Redis.
    """
    MAX_POINTS = 4000

    device_id = request.GET.get('device_id')
    all_time = request.GET.get('all')
    hours_param = request.GET.get('hours', '24')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    start_date, end_date = _checked_range(start_date, end_date)

    gen = cache.get(f"cache_gen:{request.user.id}", 0)
    cache_key = f"track:{request.user.id}:{gen}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = Location.objects.filter(
        device__user=request.user,
        latitude__isnull=False,
        longitude__isnull=False,
    ).select_related('device').order_by('device_id', 'timestamp')

    cache_ttl = 60
    range_start = range_end = range_hours = None

    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end_dt = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end_dt):
                end_dt = aware_local(end_dt, end_of_day=True)
            range_start, range_end = start, end_dt
            qs = qs.filter(timestamp__gte=start, timestamp__lte=end_dt)
            if end_dt < timezone.now() - timedelta(hours=1):
                cache_ttl = 3600  # historical range, cache 1 hour
        except (ValueError, TypeError):
            pass
    elif not all_time:
        h = _hours_param(hours_param)
        range_hours, range_start = h, timezone.now() - timedelta(hours=h)
        qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=h))
        if h >= 720:
            cache_ttl = 600
        elif h >= 168:
            cache_ttl = 300
        elif h >= 24:
            cache_ttl = 120

    if device_id:
        qs = qs.filter(device__device_id=device_id)

    # Wide unfiltered ranges (all time, over a month) come from the nightly
    # precompute's month chunks plus the points received since — same shape,
    # no whole-range scan. Place and mode filters keep the live path.
    if not _place_filter(request.GET) and _mode_filter(request.GET) is None:
        from . import map_precompute
        whole = bool(all_time) and range_start is None and range_hours is None
        if map_precompute.is_wide_range(range_start, range_end, whole, range_hours):
            devices = map_precompute.read_track(request.user, range_start, range_end, device_id,
                                                MAX_POINTS, _stable_thin)
            if devices is not None:
                payload = {'devices': devices}
                cache.set(cache_key, payload, timeout=cache_ttl)
                return JsonResponse(payload)

    qs = _apply_place_filter(qs, request.GET)
    qs = _apply_mode_filter(qs, request.GET)

    # Group by device, then decimate each device's track independently
    devices_map = {}
    for loc in qs.values('id', 'latitude', 'longitude', 'timestamp', 'speed', 'city', 'state', 'country',
                          'flag', 'device__device_id', 'device__name').iterator(chunk_size=5000):
        did = loc['device__device_id']
        if did not in devices_map:
            devices_map[did] = {
                'id': did,
                'name': loc['device__name'] or did,
                'points': [],
            }
        devices_map[did]['points'].append({
            'c': [_jf(loc['longitude']), _jf(loc['latitude'])],
            'ts': int(loc['timestamp'].timestamp()),
            'id': loc['id'],
            'speed': _jf(loc['speed']),
            'city': loc['city'],
            'state': loc['state'],
            'country': loc['country'],
            'flag': loc['flag'],
        })

    # Missed fixes the gap filler put back on the road, drawn in line.
    touched = set()
    for r in _filled_points(request.user, request.GET, range_start, range_end):
        did = r['device_str']
        if did not in devices_map:
            devices_map[did] = {'id': did, 'name': r['device_name'], 'points': []}
        devices_map[did]['points'].append({
            'c': [_jf(r['longitude']), _jf(r['latitude'])],
            'ts': int(r['timestamp'].timestamp()), 'id': r['id'], 'speed': _jf(r['speed']),
            'city': None, 'state': None, 'country': None, 'flag': '', 'filled': True,
        })
        touched.add(did)
    for did in touched:
        _fill_from_previous(devices_map[did]['points'], ('city', 'state', 'country'))

    result_devices = []
    for dev in devices_map.values():
        pts = dev['points']
        total = len(pts)

        if total <= 2:
            sampled = pts
        else:
            # Anchor/movement filter, shared with the nightly all-time precompute.
            sampled, _state = thin_points(pts)

            # Always include the final point so the line ends at the latest fix
            if sampled[-1] is not pts[-1]:
                sampled.append(pts[-1])

        if len(sampled) > MAX_POINTS:
            sampled = _stable_thin(sampled, MAX_POINTS)
            if sampled[-1] is not pts[-1]:
                sampled.append(pts[-1])

        sampled = [
            {
                'c': p['c'],
                'ts': p['ts'],
                'id': p['id'],
                'speed': p['speed'],
                'city': p['city'],
                'state': p['state'],
                'country': p['country'],
                # Carried all the way from the query and then dropped here, which quietly
                # made the map's suspect styling dead code — it read a field that was never
                # in the payload, so every point looked normal.
                'flag': p['flag'],
                **({'filled': True} if p.get('filled') else {}),
            }
            for p in sampled
        ]

        result_devices.append({
            'id': dev['id'],
            'name': dev['name'],
            'total': total,
            'hidden': max(0, total - len(sampled)),
            'points': sampled,
        })

    payload = {'devices': result_devices}
    cache.set(cache_key, payload, timeout=cache_ttl)
    return JsonResponse(payload)


# ── Trip Lines mode: selective, road-snapped travel lines + dwell blobs ───────
# A Google-Timeline-style alternative to the decimated point view above. Two
# ideas, both reusing existing machinery rather than inventing new detection:
#   - "Where did I stop?" is already answered by the Visit table (visit_tasks.py's
#     150m/1h/5min dwell clustering, auto-computed as data comes in) — a stored
#     Visit's [start_time, end_time] window IS the dwell blob, so nothing here
#     re-detects dwelling. Only the *radius* is new: how far the recorded points
#     actually scattered during that stay, not the fixed 150m clustering radius.
#   - "How did I get from one stop to the next?" is every point NOT covered by a
#     Visit. Those are gated (jitter/teleport rejected, same spirit as
#     _gated_distance_segments but keeping coordinates instead of summing
#     distance) and, for stretches roads.snappable() judges to be a road journey,
#     run through the same roads.snap_points() the "snap to roads" point-mode
#     toggle already uses — so a driven stretch is drawn exactly where the
#     recorded points individually snap, not a fresh routing call between two
#     anchors, which is what gets the line to hug real road curvature without an
#     A* call per gap.
_LINE_MAX_ACCURACY_M = 100.0     # drop a fix this bad outright — same bar as distance
_LINE_DEFAULT_ACC_M = 15.0       # assumed accuracy when a fix reports none
_LINE_MIN_GATE_M = 15.0          # unsnapped: ignore a hop this small even with a perfect fix
_LINE_ACC_GATE_MULT = 2.0        # unsnapped: ...otherwise require 2x the worse reported accuracy
_LINE_SNAPPED_MIN_GATE_M = 8.0   # snapped: already real road geometry — only thin near-duplicate vertices
_LINE_MAX_SPEED_MPS = 280.0      # ~1000 km/h — a faster hop is a GPS teleport, not travel
_LINE_DEFAULT_GAP_MIN = 20       # matches roamly_line_gap_minutes' own default

_DWELL_MIN_RADIUS_M = 12.0          # floor so a tight, well-behaved stay still reads as a real place on the map
_DWELL_RADIUS_PERCENTILE = 0.9      # resists one stray fix ballooning the whole circle
# Stop-detection parameters, mirroring visit_tasks.py so a blob means the same
# thing as a row on the Visits page (see _detect_dwells for why these are
# recomputed here rather than read from the Visit table).
_DWELL_CLUSTER_RADIUS_M = 150.0     # visit_tasks.RADIUS_M
_DWELL_MIN_DURATION_S = 300         # visit_tasks.MIN_DURATION_S — 5 minutes
_DWELL_MAX_GAP_S = 3600             # a >1h hole ends the stay — unless bridges_gap says tracking just resumed here
_DWELL_WINDOW_MAX_S = 7 * 24 * 3600  # ceiling on an expand request's window

# Road matching (see _matched_segment). A run's matched line is cached by its
# content: 30 days once the run is over, an hour while it may still be growing.
_LINE_MAX_ROUTE_CALLS = 40       # per-request Mapbox/OSRM map-matching calls (100 fixes each)
_LINE_RUN_CACHE_VERSION = 'v1'
_LINE_RUN_CACHE_TTL = 2592000    # 30 days
_LINE_RUN_LIVE_TTL = 3600
_LINE_RUN_LIVE_S = 2 * 3600      # a run that ended this recently may still be growing


def _new_cluster(lat, lon, epoch, label):
    """Fresh stop accumulator. `last_lat`/`last_lon` are the most recent member
    point — not the running centroid — since that is the fix a tracking gap is
    measured from."""
    return {'lat_sum': lat, 'lon_sum': lon, 'n': 1, 'start': epoch, 'end': epoch,
            'last_lat': lat, 'last_lon': lon, 'pts': [(lat, lon)], 'label': label}


def _detect_dwells(points, cluster_radius_m=_DWELL_CLUSTER_RADIUS_M,
                    min_duration_s=_DWELL_MIN_DURATION_S, min_points=0):
    """Find stops in one device's point stream, without touching the Visit table.

    Deliberately **not** read from `Visit`: that table is only populated by
    `visit_tasks._visit_worker`, which is a manual/geocode-triggered background
    job, so on an instance where it has never run it is simply empty — and a map
    layer that silently draws nothing until an unrelated job has been run is not
    a working feature. Every point in the range is already in memory here for
    the line pass, so detecting stops from the same stream costs one extra
    linear walk, needs no prerequisite, and guarantees the blobs and the lines
    agree about where a stop starts and ends (two independent sources could
    disagree and draw a line straight through a blob).

    `cluster_radius_m`/`min_duration_s` default to the same values
    `visit_tasks` uses (150m running-centroid radius, 5 min minimum) so a blob
    means the same thing here as a row on the Visits page unless the user has
    turned the sensitivity down in Settings — a busy day of short errands can
    otherwise throw a blob at every red light and parking lot. `min_points`
    (0 = off) is an additional, independent gate: a stay can clear the time bar
    on a sparse track (e.g. a device that only pings every few minutes) yet
    still not be worth a blob, so point count catches what duration alone
    can't. Both bars must clear for a cluster to become a dwell.

    A hole longer than `_DWELL_MAX_GAP_S` normally ends the stay, but
    `dwell_utils.bridges_gap` overrides that when tracking resumes within
    `GAP_BRIDGE_RADIUS_M` of where it stopped: the phone was off, the person
    stayed put, and the blob should span the whole hole rather than being cut
    in two with the time between discarded.

    Returns ``[{lat, lng, radius_m, start_epoch, end_epoch, point_count, label}]``.
    The radius is the 90th percentile of member distances from the final
    centroid — resistant to one stray fix ballooning an otherwise tight stay —
    floored at `_DWELL_MIN_RADIUS_M` so a very precise stay is still clickable.
    """
    dwells = []
    cur = None

    def close(c):
        if c is None:
            return
        duration = c['end'] - c['start']
        if duration < min_duration_s or c['n'] < min_points:
            return
        clat, clon = c['lat_sum'] / c['n'], c['lon_sum'] / c['n']
        dists = sorted(_haversine_km(clat, clon, la, lo) * 1000.0 for la, lo in c['pts'])
        idx = min(len(dists) - 1, int(len(dists) * _DWELL_RADIUS_PERCENTILE))
        dwells.append({
            'lat': _jf(clat),
            'lng': _jf(clon),
            'radius_m': round(max(_DWELL_MIN_RADIUS_M, dists[idx]), 1),
            'start_epoch': c['start'],
            'end_epoch': c['end'],
            'point_count': c['n'],
            'label': c['label'],
        })

    for p in points:
        if p['flag'] == 'suspect':
            continue
        lat, lon, epoch = p['lat'], p['lng'], p['ts']
        if cur is None:
            cur = _new_cluster(lat, lon, epoch, p.get('label') or '')
            continue
        clat, clon = cur['lat_sum'] / cur['n'], cur['lon_sum'] / cur['n']
        gap = epoch - cur['end']
        merge = (_haversine_km(clat, clon, lat, lon) * 1000.0 <= cluster_radius_m
                 and gap < _DWELL_MAX_GAP_S)
        if not merge:
            # Tracking stopped and resumed in the same spot — the phone was off,
            # the person never left. Re-open the stay so the hole reads as one
            # blob covering the whole time rather than two either side of it.
            # Measured from the last member point, which is where the gap began.
            merge = bridges_gap(cur['last_lat'], cur['last_lon'], lat, lon,
                                gap, _DWELL_MAX_GAP_S)
        if merge:
            cur['lat_sum'] += lat
            cur['lon_sum'] += lon
            cur['n'] += 1
            cur['end'] = epoch
            cur['last_lat'], cur['last_lon'] = lat, lon
            cur['pts'].append((lat, lon))
            if not cur['label'] and p.get('label'):
                cur['label'] = p['label']
        else:
            close(cur)
            cur = _new_cluster(lat, lon, epoch, p.get('label') or '')
    close(cur)
    return dwells


def _dwell_payload(device_str_id, d):
    """Serialize one detected dwell for the map.

    The id is synthetic (`<device>:<start epoch>`) rather than a database key,
    because these are computed per request and never stored — it only has to be
    stable enough for the client to track which blob is expanded, and to carry
    the window back to [dwell_points_api].
    """
    return {
        'id': f"{device_str_id}:{int(d['start_epoch'])}",
        'lat': d['lat'],
        'lng': d['lng'],
        'radius_m': d['radius_m'],
        'start': datetime.fromtimestamp(d['start_epoch'], dt_timezone.utc).isoformat(),
        'end': datetime.fromtimestamp(d['end_epoch'], dt_timezone.utc).isoformat(),
        'duration_s': max(0, int(d['end_epoch'] - d['start_epoch'])),
        'point_count': d['point_count'],
        'place_name': d['label'],
    }


def _line_gate_points(points, snapped_coords):
    """Selective decimation of one contiguous transit run into line vertices.

    `points` is a time-ordered list of dicts with 'id'/'lat'/'lng'/'accuracy'/'ts'
    (epoch seconds)/'speed'; `snapped_coords` maps point id -> (lng, lat, way_id)
    for points the road-snap pass moved. Keeps a point only once it clears a
    distance gate from the last *kept* point (accuracy-scaled for unsnapped
    fixes, a small fixed floor for snapped ones since those already sit on real
    road geometry) and rejects any hop faster than a GPS teleport — same two
    ideas _gated_distance_segments uses for the equivalent distance-accumulation
    problem, just keeping coordinates instead of summing metres.

    Returns ``{'lng', 'lat', 'rlng', 'rlat', 'id', 'ts', 'speed', 'snapped',
    'way'}`` vertices: the drawn (snapped where it snapped) and recorded
    positions both, so the client can switch between them without a refetch, and
    the matched way.
    """
    kept = []
    anchor = None  # (lat, lon, epoch)
    for p in points:
        snap = snapped_coords.get(p['id'])
        lat, lon = (snap[1], snap[0]) if snap else (p['lat'], p['lng'])
        epoch = p['ts']
        vertex = {'lng': _jf(lon), 'lat': _jf(lat), 'rlng': _jf(p['lng']), 'rlat': _jf(p['lat']),
                  'id': p['id'], 'ts': epoch, 'speed': p.get('speed'), 'snapped': bool(snap),
                  'acc': p.get('accuracy'), 'mode': (p.get('transport_mode') or '').strip(),
                  'way': snap[2] if snap and len(snap) > 2 else None}
        if anchor is None:
            kept.append(vertex)
            anchor = (lat, lon, epoch)
            continue
        dt = epoch - anchor[2]
        if dt <= 0:
            continue
        d_m = _haversine_km(anchor[0], anchor[1], lat, lon) * 1000.0
        gate = _LINE_SNAPPED_MIN_GATE_M if snap else max(
            _LINE_MIN_GATE_M, _LINE_ACC_GATE_MULT * (p['accuracy'] if p['accuracy'] is not None else _LINE_DEFAULT_ACC_M))
        if d_m < gate:
            continue
        if d_m / dt > _LINE_MAX_SPEED_MPS:
            continue
        kept.append(vertex)
        anchor = (lat, lon, epoch)
    return kept


def _polyline_len_m(coords):
    """Length of a [(lng, lat), …] polyline in metres."""
    return sum(
        _haversine_km(coords[i][1], coords[i][0], coords[i + 1][1], coords[i + 1][0]) * 1000.0
        for i in range(len(coords) - 1)
    )


def _leg_speeds(verts):
    """m/s for each leg between consecutive vertices, for the speed gradient.

    Same rule as the Timeline map: the arriving fix's Doppler speed when it has
    one, else recorded distance over time.
    """
    out = []
    for a, b in zip(verts, verts[1:]):
        sp = b['speed'] if b['speed'] is not None and b['speed'] > 0 else None
        if sp is None:
            dt = b['ts'] - a['ts']
            d = _haversine_km(a['rlat'], a['rlng'], b['rlat'], b['rlng']) * 1000.0
            sp = d / dt if dt > 0 else 0.0
        out.append(round(float(sp), 1))
    return out


def _run_mode(verts):
    """The run's dominant transport label ('' when unlabelled)."""
    modes = Counter(v['mode'] for v in verts if v['mode'])
    return modes.most_common(1)[0][0] if modes else ''


def _run_eligible(verts):
    """Which vertices may be put on a road: roads.road_eligible over the run."""
    from . import roads as roads_mod
    return roads_mod.road_eligible(
        [{'transport_mode': v['mode'], 'lat': v['rlat'], 'lng': v['rlng'], 'speed': v['speed'],
          'timestamp': datetime.fromtimestamp(v['ts'], dt_timezone.utc)} for v in verts])


def _segment_from_match(verts, positions, legs, reason, stats):
    """Assemble a Trip Lines segment from a matcher's (positions, legs).

    `legs` are (i, j, road path from fix i to fix j); fixes strictly between i
    and j were stepped over and are pinned in `vi` to the nearest point of the
    leg. A step no leg covers is drawn as the recorded chord, and `reason(k)`
    says why (counted in `stats` as chord_<reason>).
    """
    from . import road_match

    n = len(verts)
    raw = [(v['rlng'], v['rlat']) for v in verts]
    at = [(round(p[0], 6), round(p[1], 6)) if p else raw[k] for k, p in enumerate(positions)]
    by_start = {i: (j, c) for i, j, c in legs}
    coords = [at[0]]
    vi = [0]
    k = 0
    while k < n - 1:
        if k in by_start:
            j, path = by_start[k]
            start = len(coords) - 1
            for c in path[1:-1]:
                pt = (round(c[0], 6), round(c[1], 6))
                if pt != coords[-1]:
                    coords.append(pt)
            coords.append(at[j])
            lo = start
            for s_ in range(k + 1, j):
                best = min(range(lo, len(coords)),
                           key=lambda i: road_match.haversine_m(coords[i][0], coords[i][1], raw[s_][0], raw[s_][1]))
                vi.append(best)
                lo = best
            vi.append(len(coords) - 1)
            stats['graph'] = stats.get('graph', 0) + (j - k)
            k = j
        else:
            coords.append(at[k + 1])
            vi.append(len(coords) - 1)
            stats['chord'] = stats.get('chord', 0) + 1
            why = 'chord_' + reason(k)
            stats[why] = stats.get(why, 0) + 1
            k += 1

    matched = sum(1 for p in positions if p)
    return {
        'coords': coords,
        'raw': raw,
        'vi': vi,
        'sp': _leg_speeds(verts),
        'snapped': matched * 2 >= n,
        'routed': bool(legs),
    }


def _raw_segment(verts):
    """The recorded line: no road matching (snapping off, or no provider)."""
    return {
        'coords': [(v['rlng'], v['rlat']) for v in verts],
        'raw': [(v['rlng'], v['rlat']) for v in verts],
        'vi': list(range(len(verts))),
        'sp': _leg_speeds(verts),
        'snapped': False,
        'routed': False,
    }


def _local_match_segment(verts, stats):
    """Map-match one run onto the local road network.

    Every road within a corridor of the run is loaded once (`roads.ways_near`)
    and `road_match.match_track` (a hidden Markov model over candidate road
    positions, the standard map-matching method; the Rust extension when it is
    installed, else the identical Python) picks which road each fix was on
    *and* the road path between consecutive fixes, so a turn at an
    intersection follows the corner. Fixes with no road near them are stepped
    over while the chain holds; where no road path explains two fixes (a car
    park, a recording hole) the line draws the recorded chord.
    """
    from . import road_match, roads as roads_mod

    n = len(verts)
    raw = [(v['rlng'], v['rlat']) for v in verts]
    t0 = time.monotonic()
    positions, legs = [None] * n, []
    eligible = [True] * n
    have_roads = False
    failed = False
    try:
        ways = roads_mod.ways_near(raw)
        have_roads = bool(ways)
        stats['corridor_ways'] = stats.get('corridor_ways', 0) + len(ways or ())
        if ways:
            honour = not all(v['mode'] in ('walk', 'cycle') for v in verts if v['mode'])
            eligible = _run_eligible(verts)
            positions, legs = road_match.match_track(
                ways, [(v['rlng'], v['rlat'], v['acc']) for v in verts], eligible, honour)
    except Exception:
        # Native panics arrive as RuntimeError, oversized input as ValueError.
        logger.exception('Trip-lines map matching failed')
        positions, legs = [None] * n, []
        failed = True
    stats['match_ms'] = stats.get('match_ms', 0) + int((time.monotonic() - t0) * 1000)

    def reason(k):
        if not have_roads:
            return 'no_roads'            # nothing downloaded here, or the corridor cap
        if not (eligible[k] and eligible[k + 1]):
            return 'ineligible'          # walk/plane/boat label, or train speed
        if positions[k] is None or positions[k + 1] is None:
            return 'no_candidate'        # no road within the search radius
        return 'no_path'                 # no road path explains the step

    # A failed match is not complete: cached, its straight chords would stand
    # in for the matched line until the run's points changed.
    return _segment_from_match(verts, positions, legs, reason, stats), not failed


def _remote_match_segment(profile, provider, verts, budget, stats):
    """Map-match one run through Mapbox or OSRM (roads.match_line).

    Returns (segment, complete): `complete` is False when the per-request call
    budget ran out or the provider failed, so the caller doesn't cache a
    half-matched run and the next load finishes it.
    """
    from . import roads as roads_mod

    n = len(verts)
    t0 = time.monotonic()
    eligible = _run_eligible(verts)
    try:
        positions, legs, info = roads_mod.match_line(
            profile, provider, [(v['rlng'], v['rlat'], v['acc'], v['ts']) for v in verts],
            eligible, _run_mode(verts), budget)
    except Exception:
        logger.exception('Trip-lines remote map matching failed')
        positions, legs, info = [None] * n, [], {'calls': 0, 'budget': 0, 'errors': n - 1}
    stats['match_ms'] = stats.get('match_ms', 0) + int((time.monotonic() - t0) * 1000)
    stats['provider_calls'] = stats.get('provider_calls', 0) + info['calls']
    incomplete = bool(info['budget'] or info['errors'])

    def reason(k):
        if not (eligible[k] and eligible[k + 1]):
            return 'ineligible'
        if incomplete and (positions[k] is None or positions[k + 1] is None):
            return 'budget' if info['budget'] else 'provider_error'
        if positions[k] is None or positions[k + 1] is None:
            return 'no_candidate'
        return 'no_path'

    return _segment_from_match(verts, positions, legs, reason, stats), not incomplete


def _run_cache_key(profile, provider, verts):
    """Cache key for one run's matched segment.

    Built from everything the result depends on: each fix's id, position,
    accuracy, label, time and speed (so an edited point, a relabelled journey
    or a new upload makes a new key), the provider and its road data, and the
    matcher's version.
    """
    from . import road_match
    from .models import road_data_gen

    h = hashlib.sha1()
    for v in verts:
        h.update(f"{v['id']}|{v['rlat']!r}|{v['rlng']!r}|{v['acc']!r}|{v['mode']}|{v['ts']!r}|{v['speed']!r};"
                 .encode())
    if provider == 'local':
        source = f'roads{road_data_gen()}'
    elif provider == 'osrm':
        source = hashlib.sha1((profile.osrm_url or '').encode()).hexdigest()[:12]
    else:
        source = 'mapbox'
    return (f'tripline-run:{_LINE_RUN_CACHE_VERSION}:{road_match.MATCHER_VERSION}:'
            f'{provider}:{source}:{h.hexdigest()}')


def _matched_segment(profile, provider, verts, budget, stats):
    """One run's segment on the roads, from the run cache or freshly matched.

    A finished run's fixes never change, so its matched line is cached for
    `_LINE_RUN_CACHE_TTL` (30 days) and every later load of it is a cache read.
    A run that ended within `_LINE_RUN_LIVE_S` is still growing with uploads,
    so its entry lives only `_LINE_RUN_LIVE_TTL`; the next upload changes its
    key anyway.
    """
    key = _run_cache_key(profile, provider, verts)
    hit = cache.get(key)
    if hit is not None:
        for k_, v_ in hit['stats'].items():
            stats[k_] = stats.get(k_, 0) + v_
        stats['cached_runs'] = stats.get('cached_runs', 0) + 1
        return hit['seg']

    run_stats = {}
    if provider == 'local':
        seg, complete = _local_match_segment(verts, run_stats)
    else:
        seg, complete = _remote_match_segment(profile, provider, verts, budget, run_stats)
    for k_, v_ in run_stats.items():
        stats[k_] = stats.get(k_, 0) + v_
    if complete:
        live = time.time() - verts[-1]['ts'] < _LINE_RUN_LIVE_S
        cached_stats = {k_: v_ for k_, v_ in run_stats.items() if k_ not in ('match_ms', 'provider_calls')}
        cache.set(key, {'seg': seg, 'stats': cached_stats},
                  _LINE_RUN_LIVE_TTL if live else _LINE_RUN_CACHE_TTL)
    else:
        stats['incomplete_runs'] = stats.get('incomplete_runs', 0) + 1
    return seg


def _build_line_segments(points, dwells, profile, gap_break_s, budget, keep_modes=None, snap=True, stats=None):
    """Split one device's points into gated, road-snapped transit LineStrings.

    `points` is every point for the device/range in timestamp order. `dwells`
    are that device's detected stops (from [_detect_dwells], same point stream)
    — the windows a blob already covers, so their points are excluded here
    rather than drawn as a line. A run breaks whenever it crosses a stop (the
    track stayed put there) or a gap exceeds `gap_break_s` (nothing was recorded
    in between, so nothing should be drawn across it).

    Each run is put on the roads by [_matched_segment] (local road graph or
    Mapbox/OSRM map matching, cached per run); `budget` is the shared
    per-request countdown of Mapbox/OSRM calls. `snap=False` (the map's
    snapped view switched off) draws the recorded line.

    `stats`, if given, is a dict counting how each leg was drawn (`graph`, or
    `chord` with a `chord_<reason>`); the response carries it so a "still
    cutting corners" report says which bucket the problem is in.

    `keep_modes` is the map's transport filter (see [_mode_filter]); a point
    whose mode it excludes breaks the run like a stop does. Dropping those
    points from the query instead would join the walk before a bus ride to the
    walk after it with a straight chord across the hidden ride.

    Each segment is ``{coords, raw, vi, sp, snapped, routed}``: `coords` is the
    drawn line (road-following where it snapped), `raw` the same vertices at
    their recorded positions, `vi[k]` the index of vertex k in `coords`, and
    `sp[k]` the speed (m/s) of the leg from vertex k to k+1.
    """
    if stats is None:
        stats = {}
    dwell_windows = sorted((d['start_epoch'], d['end_epoch']) for d in dwells)

    def in_visit(epoch):
        # Small per-device lists (stops are sparse relative to points) — linear
        # scan is simpler than bisect and plenty fast here. Sorted by start, so
        # the first window starting after `epoch` proves no earlier one can match.
        for s, e in dwell_windows:
            if s <= epoch <= e:
                return True
            if epoch < s:
                return False
        return False

    runs = []
    current = []
    prev_epoch = None
    for p in points:
        if p['flag'] == 'suspect':
            continue
        acc = p['accuracy']
        if acc is not None and acc > _LINE_MAX_ACCURACY_M:
            continue
        epoch = p['ts']
        hidden = keep_modes is not None and (p['transport_mode'] or '') not in keep_modes
        if hidden or in_visit(epoch):
            if current:
                runs.append(current)
                current = []
            prev_epoch = None
            continue
        if prev_epoch is not None and (epoch - prev_epoch) > gap_break_s:
            if current:
                runs.append(current)
                current = []
        current.append(p)
        prev_epoch = epoch
    if current:
        runs.append(current)

    segments = []
    provider = profile.road_provider_resolved if (snap and profile.snap_to_roads) else ''
    for run in runs:
        if len(run) < 2:
            continue
        verts = _line_gate_points(run, {})
        if len(verts) < 2:
            continue
        if provider:
            segments.append(_matched_segment(profile, provider, verts, budget, stats))
        else:
            segments.append(_raw_segment(verts))
    return segments


@login_required
def trip_lines_api(request):
    """Selective, road-snapped travel lines + dwell blobs — the data source for
    the map's "line mode". Companion to track_api's decimated point view.

    Both halves come from a single pass over the same point stream:
    [_detect_dwells] finds the stops (self-contained — deliberately not read
    from the Visit table, which is only populated by a background job that may
    never have run), and [_build_line_segments] draws everything between them.
    """
    from . import road_match

    device_id = request.GET.get('device_id')
    all_time = request.GET.get('all')
    hours_param = request.GET.get('hours', '24')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    start_date, end_date = _checked_range(start_date, end_date)
    try:
        gap_break_s = max(60, int(request.GET.get('gap_minutes', _LINE_DEFAULT_GAP_MIN)) * 60)
    except (TypeError, ValueError):
        gap_break_s = _LINE_DEFAULT_GAP_MIN * 60

    # Dwell sensitivity — user-configurable (Settings → Dwell Sensitivity),
    # clamped server-side since these ride in on the querystring. Both the
    # duration and point-count bars must clear for a cluster to become a blob;
    # see _detect_dwells for why point count is a second, independent gate
    # rather than a duration substitute.
    try:
        dwell_min_min = min(180, max(1, int(request.GET.get('dwell_min_minutes', _DWELL_MIN_DURATION_S // 60))))
    except (TypeError, ValueError):
        dwell_min_min = _DWELL_MIN_DURATION_S // 60
    try:
        dwell_min_points = min(5000, max(0, int(request.GET.get('dwell_min_points', 0))))
    except (TypeError, ValueError):
        dwell_min_points = 0
    try:
        dwell_radius_m = min(1000.0, max(20.0, float(request.GET.get('dwell_radius_m', _DWELL_CLUSTER_RADIUS_M))))
    except (TypeError, ValueError):
        dwell_radius_m = _DWELL_CLUSTER_RADIUS_M

    gen = cache.get(f"cache_gen:{request.user.id}", 0)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    # Versioned so a deploy doesn't serve old lines for the hour a past range
    # stays cached; the provider is in it so switching provider (Settings ->
    # Road snapping) redraws at once instead of after that hour.
    snap_source = (f'{profile.road_provider_resolved}-{int(bool(profile.snap_to_roads))}'
                   f'-{road_match.MATCHER_VERSION}')
    cache_key = f"tripline:v4:{request.user.id}:{gen}:{snap_source}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = Location.objects.filter(
        device__user=request.user,
        latitude__isnull=False,
        longitude__isnull=False,
    ).select_related('device').order_by('device_id', 'timestamp')

    cache_ttl = 60
    range_start = None
    range_end = None
    if start_date and end_date:
        try:
            range_start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            range_end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(range_start):
                range_start = aware_local(range_start)
            if timezone.is_naive(range_end):
                range_end = aware_local(range_end, end_of_day=True)
            qs = qs.filter(timestamp__gte=range_start, timestamp__lte=range_end)
            if range_end < timezone.now() - timedelta(hours=1):
                cache_ttl = 3600
        except (ValueError, TypeError):
            range_start = range_end = None
    elif not all_time:
        h = _hours_param(hours_param)
        range_start = timezone.now() - timedelta(hours=h)
        qs = qs.filter(timestamp__gte=range_start)
        if h >= 720:
            cache_ttl = 600
        elif h >= 168:
            cache_ttl = 300
        elif h >= 24:
            cache_ttl = 120

    if device_id:
        qs = qs.filter(device__device_id=device_id)
    qs = _apply_place_filter(qs, request.GET)
    # Not narrowed in the query (see _build_line_segments): stops are still
    # detected from the whole stream, so a blob covers the same window either way.
    keep_modes = _mode_filter(request.GET)
    # The sidebar's "snapped view" off: skip the snap work outright. Part of the
    # querystring, so it is its own cache entry; a snapped response also carries
    # the raw line, so switching off from it needs no request at all.
    want_snap = request.GET.get('snap') != '0'

    points_by_device = {}
    device_meta = {}
    for loc in qs.values(
        'id', 'latitude', 'longitude', 'timestamp', 'accuracy', 'speed',
        'transport_mode', 'flag', 'device_id', 'device__device_id', 'device__name',
        # Only used to label a blob ("Home", "Portland") — the POI name if the
        # match job has run, else whatever reverse geocoding produced.
        'poi__name', 'place_name', 'city',
    ).iterator(chunk_size=5000):
        did = loc['device_id']
        if did not in points_by_device:
            points_by_device[did] = []
            device_meta[did] = (loc['device__device_id'], loc['device__name'] or loc['device__device_id'])
        points_by_device[did].append({
            'id': loc['id'],
            'lat': loc['latitude'],
            'lng': loc['longitude'],
            'accuracy': loc['accuracy'],
            'speed': loc['speed'],
            'transport_mode': loc['transport_mode'],
            'flag': loc['flag'],
            'ts': loc['timestamp'].timestamp(),
            'dt': loc['timestamp'],
            'label': loc['poi__name'] or loc['place_name'] or loc['city'] or '',
        })

    # Missed fixes the gap filler put back on the road: already on it, so the
    # line runs through them, and they take the mode of the drive they are in.
    touched = set()
    for r in _filled_points(request.user, request.GET, range_start, range_end):
        did = r['device_id']
        if did not in points_by_device:
            points_by_device[did] = []
            device_meta[did] = (r['device_str'], r['device_name'])
        points_by_device[did].append({
            'id': r['id'], 'lat': r['latitude'], 'lng': r['longitude'], 'accuracy': 5.0,
            'speed': r['speed'], 'transport_mode': '', 'flag': '', 'filled': True,
            'ts': r['timestamp'].timestamp(), 'dt': r['timestamp'], 'label': '',
        })
        touched.add(did)
    for did in touched:
        _fill_from_previous(points_by_device[did], ('transport_mode', 'label'))

    # One routing budget shared across every device/segment in this request.
    budget = [_LINE_MAX_ROUTE_CALLS]
    stats = {'graph': 0, 'chord': 0}

    result_devices = []
    for did, pts in points_by_device.items():
        str_id, name = device_meta[did]
        # Stops first: the line pass draws everything they don't cover, so both
        # halves are derived from one stream and can't disagree about a window.
        found = _detect_dwells(pts, cluster_radius_m=dwell_radius_m,
                                min_duration_s=dwell_min_min * 60, min_points=dwell_min_points)
        segments = _build_line_segments(pts, found, profile, gap_break_s, budget, keep_modes,
                                        snap=want_snap, stats=stats)
        # A blob is time spent stationary, so it follows the "still" button
        # rather than the modes of its member points: before detection has run
        # every point is unclassified, and the blobs should still be hideable.
        show_dwells = keep_modes is None or 'still' in keep_modes
        result_devices.append({
            'id': str_id,
            'name': name,
            'segments': segments,
            'dwells': [_dwell_payload(str_id, d) for d in found] if show_dwells else [],
        })

    # Why the lines may not be hugging roads is otherwise invisible from the
    # client: the master toggle is off, or no provider resolved (no downloaded
    # road data / no Mapbox token / no OSRM url). Surfaced so the map can say so
    # instead of just drawing straight chords with no explanation.
    payload = {
        'devices': result_devices,
        'snap_enabled': bool(profile.snap_to_roads),
        'snap_provider': profile.road_provider_resolved or '',
        # How each leg was drawn: along the road graph, routed by the fallback,
        # or a straight chord, with why (chord_no_roads / chord_ineligible /
        # chord_no_candidate / chord_no_path), plus the corridor size and the
        # matching time, so a "lines still cut corners" report explains itself.
        'leg_stats': stats,
        'matcher': 'native' if road_match.native_available() else 'python',
    }
    if stats.get('incomplete_runs'):
        # Some runs hit the Mapbox/OSRM call budget or a provider error; their
        # matched lines weren't cached, and the next load should finish them.
        cache_ttl = min(cache_ttl, 30)
    cache.set(cache_key, payload, timeout=cache_ttl)
    return JsonResponse(payload)


@login_required
def dwell_points_api(request):
    """Raw points inside one dwell blob's time window — the "click to expand"
    view. Deliberately un-gated (unlike trip_lines_api's transit segments): the
    whole point of expanding a blob is to see the real, jittery cloud of fixes
    it summarizes, not a cleaned-up version of it.

    Keyed by ``device_id`` + ``start``/``end`` epoch seconds rather than a row
    id, because dwells are detected per request and never stored. Ownership is
    still enforced through the device lookup, and the window is clamped to
    `_DWELL_WINDOW_MAX_S` so the endpoint can't be turned into an unbounded
    point-dump for an arbitrary date range.
    """
    device_id = (request.GET.get('device_id') or '').strip()
    try:
        start_epoch = float(request.GET.get('start', ''))
        end_epoch = float(request.GET.get('end', ''))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'start and end are required.'}, status=400)
    # NaN slips past every comparison below and a huge epoch overflows
    # fromtimestamp, both as a 500; year 1970..9999 covers any real window.
    if not all(math.isfinite(v) and 0 <= v < 253402300800 for v in (start_epoch, end_epoch)):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if not device_id or end_epoch < start_epoch:
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if end_epoch - start_epoch > _DWELL_WINDOW_MAX_S:
        return JsonResponse({'error': 'Window too large.'}, status=400)

    device = get_object_or_404(Device, device_id=device_id, user=request.user)
    start = datetime.fromtimestamp(start_epoch, dt_timezone.utc)
    end = datetime.fromtimestamp(end_epoch, dt_timezone.utc)

    MAX_POINTS = 3000
    rows = list(Location.objects
                .filter(device=device, timestamp__gte=start, timestamp__lte=end)
                .order_by('timestamp')
                .values('id', 'latitude', 'longitude', 'timestamp', 'speed', 'flag'))
    if len(rows) > MAX_POINTS:
        stride = max(1, len(rows) // MAX_POINTS)
        rows = rows[::stride]

    return JsonResponse({'points': [
        {
            'id': r['id'],
            'lat': _jf(r['latitude']),
            'lng': _jf(r['longitude']),
            'ts': r['timestamp'].isoformat(),
            'speed': _jf(r['speed']),
            'flag': r['flag'],
        }
        for r in rows
    ]})


@login_required
def locations_api(request):
    """Get locations with spatial filtering."""
    try:
        return _locations_api_inner(request)
    except (Http404, PermissionDenied):
        raise   # a 404/403, not a server error
    except Exception as exc:
        import traceback
        logger.error("locations_api error: %s\n%s", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc), "type": type(exc).__name__}, status=500)


def _locations_api_inner(request):
    device_id = request.GET.get("device_id")
    all_time = request.GET.get("all")
    limit = _int_param(request.GET.get("limit"), 5000, 1, 50000)
    offset = _int_param(request.GET.get("offset"), 0, 0, 10 ** 9)
    sort_key = request.GET.get('sort_key', 'timestamp')
    sort_dir = request.GET.get('sort_dir', 'desc').lower()
    before_value = request.GET.get('before_value')
    before_id = request.GET.get('before_id')
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)
    min_lng = request.GET.get("min_lng")
    min_lat = request.GET.get("min_lat")
    max_lng = request.GET.get("max_lng")
    max_lat = request.GET.get("max_lat")

    if sort_dir not in ("asc", "desc"):
        sort_dir = "desc"

    sort_config = {
        'timestamp': {'field': 'timestamp', 'kind': 'datetime'},
        # Insertion order. The app's local mirror syncs on this rather than on
        # timestamp: an import, a restore or a flight's track file inserts
        # points dated before the newest one the phone already holds, and a
        # timestamp cursor never goes back for them.
        'id': {'field': 'id', 'kind': 'id'},
        'speed': {'field': 'sort_value', 'kind': 'number', 'source': 'speed'},
        'battery': {'field': 'sort_value', 'kind': 'number', 'source': 'battery'},
        'lat': {'field': 'sort_value', 'kind': 'number', 'source': 'latitude'},
        'lng': {'field': 'sort_value', 'kind': 'number', 'source': 'longitude'},
        'city': {'field': 'sort_value', 'kind': 'text', 'source': 'city'},
        'state': {'field': 'sort_value', 'kind': 'text', 'source': 'state'},
        'country_code': {'field': 'sort_value', 'kind': 'text', 'source': 'country_code'},
        'country': {'field': 'sort_value', 'kind': 'text', 'source': 'country'},
        'poi_name': {'field': 'sort_value', 'kind': 'text', 'source': 'poi_name'},
        'device': {'field': 'sort_value', 'kind': 'text', 'source': 'device_sort'},
    }
    if sort_key not in sort_config:
        sort_key = 'timestamp'
    config = sort_config[sort_key]
    sort_field = config['field']
    sort_source = config.get('source', sort_field)

    def _cursor_value_for_loc(loc):
        if sort_key == 'timestamp':
            return loc.timestamp.isoformat()
        if sort_key == 'id':
            return str(loc.id)
        value = getattr(loc, sort_source, None)
        if sort_key == 'device':
            value = loc.device.name or loc.device.device_id
        if config['kind'] == 'number':
            if value is None:
                return -1e308
            return _jf(value)
        return value or ''

    def _parse_cursor_value(raw):
        if raw is None:
            return None
        try:
            if config['kind'] == 'number':
                return float(raw)
            if config['kind'] == 'id':
                return int(raw)
            if sort_key == 'timestamp':
                dt = datetime.fromisoformat(raw)
                if timezone.is_naive(dt):
                    # UTC, not the user's zone: this is a keyset cursor the
                    # server emitted and the client echoed back, so it has to be
                    # read as the same instant it was written as.
                    dt = timezone.make_aware(dt, dt_timezone.utc)
                return dt
            return str(raw)
        except (TypeError, ValueError):
            return None

    locations = Location.objects.filter(device__user=request.user)
    fill_start = fill_end = None

    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            locations = locations.filter(timestamp__gte=start, timestamp__lte=end)
            fill_start, fill_end = start, end
        except (ValueError, TypeError):
            pass
    elif not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        since = timezone.now() - timedelta(hours=hours)
        locations = locations.filter(timestamp__gte=since)
        fill_start = since

    if device_id:
        locations = locations.filter(device__device_id=device_id)
    locations = _apply_place_filter(locations, request.GET)
    locations = _apply_mode_filter(locations, request.GET)

    # Additional filter parameters
    q = request.GET.get('q')
    min_speed = request.GET.get('min_speed')
    max_speed = request.GET.get('max_speed')
    min_battery = request.GET.get('min_battery')
    max_battery = request.GET.get('max_battery')
    city = request.GET.get('city')
    state = request.GET.get('state')
    country_code = request.GET.get('country_code')

    if q:
        q = q.strip()
        # search across city/state/country
        locations = locations.filter(Q(city__icontains=q) | Q(state__icontains=q) | Q(country__icontains=q))

    try:
        if min_speed is not None and min_speed != '':
            locations = locations.filter(speed__gte=float(min_speed))
    except (ValueError, TypeError):
        pass
    try:
        if max_speed is not None and max_speed != '':
            locations = locations.filter(speed__lte=float(max_speed))
    except (ValueError, TypeError):
        pass
    try:
        if min_battery is not None and min_battery != '':
            locations = locations.filter(battery__gte=int(min_battery))
    except (ValueError, TypeError):
        pass
    try:
        if max_battery is not None and max_battery != '':
            locations = locations.filter(battery__lte=int(max_battery))
    except (ValueError, TypeError):
        pass

    if city:
        locations = locations.filter(city__iexact=city)
    if state:
        locations = locations.filter(state__iexact=state)
    if country_code:
        locations = locations.filter(country_code__iexact=country_code)

    # Annotate each point's Place name, up front so it can also be a sort key.
    # Prefer the per-point POI stored by the "Match POIs" job; fall back to the
    # POI of any dwell Visit that contains the point's timestamp.
    from django.db.models import Subquery, OuterRef, CharField as _CharField
    poi_subq = Visit.objects.filter(
        device_id=OuterRef('device_id'),
        start_time__lte=OuterRef('timestamp'),
        end_time__gte=OuterRef('timestamp'),
        poi__isnull=False,
    ).values('poi__name')[:1]
    locations = locations.annotate(
        poi_name=Coalesce('poi__name', Subquery(poi_subq, output_field=_CharField()), Value('')),
    )

    if sort_key == 'device':
        locations = locations.annotate(sort_value=Coalesce('device__name', 'device__device_id', Value('')))
    elif config['kind'] == 'text':
        locations = locations.annotate(sort_value=Coalesce(sort_source, Value('')))
    elif config['kind'] == 'number':
        locations = locations.annotate(sort_value=Coalesce(sort_source, Value(-1e308), output_field=FloatField()))

    if min_lng and min_lat and max_lng and max_lat:
        try:
            _min_lng, _min_lat = float(min_lng), float(min_lat)
            _max_lng, _max_lat = float(max_lng), float(max_lat)
            if HAS_POSTGIS and Polygon and hasattr(Location, 'location'):
                bbox = Polygon.from_bbox((_min_lng, _min_lat, _max_lng, _max_lat))
                bbox.srid = 4326
                # bboverlaps (the && operator), not within: `location` is a
                # geography column, and ST_Within over geography is not
                # index-accelerated, so this scanned the user's whole history.
                # && uses the GiST index directly, and for a rectangle the
                # bounding-box test *is* the containment test.
                locations = locations.filter(location__bboverlaps=bbox)
            else:
                locations = locations.filter(
                    latitude__gte=_min_lat, latitude__lte=_max_lat,
                    longitude__gte=_min_lng, longitude__lte=_max_lng,
                )
        except (ValueError, TypeError):
            pass

    try:
        before_id_int = int(before_id) if before_id else None
    except (ValueError, TypeError):
        before_id_int = None

    sort_lookup = sort_key if sort_key in ('timestamp', 'id') else 'sort_value'
    if sort_dir == 'asc':
        order_prefix = ''
        cursor_cmp = 'gt'
        tie_cmp = 'gt'
    else:
        order_prefix = '-'
        cursor_cmp = 'lt'
        tie_cmp = 'lt'

    cursor_value = _parse_cursor_value(before_value)
    if cursor_value is not None:
        cursor_filter = Q(**{f'{sort_lookup}__{cursor_cmp}': cursor_value})
        if before_id_int is not None:
            cursor_filter |= Q(**{sort_lookup: cursor_value}) & Q(**{f'id__{tie_cmp}': before_id_int})
        locations = locations.filter(cursor_filter)

    order_fields = [f'{order_prefix}{sort_lookup}', f'{order_prefix}id']
    if sort_lookup == 'id':
        order_fields = order_fields[:1]

    locations = locations.select_related('device').order_by(*order_fields)
    page = list(locations[: limit + 1])
    has_more = len(page) > limit
    locations = page[:limit]

    # User-defined custom places override the Place column when a point falls
    # inside one. Resolved in-Python over this small page (a user has only a few
    # places) rather than as a spatial join; Place *sort* still uses poi_name.
    custom_places = list(CustomPlace.objects.filter(user=request.user))

    devices_data = {}
    locations_data = []
    last_cursor_ts = None
    last_cursor_id = None
    last_cursor_value = None
    for loc in locations:
        did = loc.device.device_id
        if did not in devices_data:
            devices_data[did] = {
                "device_id": did,
                "name": loc.device.name or did,
                "locations": [],
            }
        cp = _place_membership(custom_places, loc.latitude, loc.longitude) if custom_places else None
        custom_place = cp.name if cp else ''
        devices_data[did]["locations"].append({
            "id": loc.id,
            "lat": _jf(loc.latitude),
            "lng": _jf(loc.longitude),
            "timestamp": loc.timestamp.isoformat(),
            "altitude": _jf(loc.altitude),
            "accuracy": _jf(loc.accuracy),
            "speed": _jf(loc.speed),
            "battery": _jf(loc.battery),
            "city": loc.city,
            "state": loc.state,
            "country": loc.country,
            "country_code": loc.country_code,
            "place_name": loc.place_name,
            "poi_name": getattr(loc, 'poi_name', None) or '',
            "custom_place": custom_place,
            "flag": loc.flag,
            # The map's replay splits its trail where the transport filter hides
            # a point, which it can only do if it sees the hidden ones.
            "transport_mode": loc.transport_mode,
        })
        locations_data.append({
            "id": loc.id,
            "device": loc.device.name or did,
            "lat": _jf(loc.latitude),
            "lng": _jf(loc.longitude),
            "timestamp": loc.timestamp.isoformat(),
            "altitude": _jf(loc.altitude),
            "accuracy": _jf(loc.accuracy),
            "speed": _jf(loc.speed),
            "battery": _jf(loc.battery),
            "city": loc.city,
            "state": loc.state,
            "country": loc.country,
            "country_code": loc.country_code,
            "place_name": loc.place_name,
            "poi_name": getattr(loc, 'poi_name', None) or '',
            "custom_place": custom_place,
            "flag": loc.flag,
        })
        # track last cursor (the last item in this page — remember results are desc)
        last_cursor_ts = loc.timestamp
        last_cursor_id = loc.id
        last_cursor_value = _cursor_value_for_loc(loc)

    # The map's detail layer (?filled=1) also draws the gap filler's points in
    # line with the recorded ones; the data table never asks for them, and a
    # narrowing filter or a later page leaves them out.
    narrowed = any(request.GET.get(k) for k in (
        'q', 'min_speed', 'max_speed', 'min_battery', 'max_battery', 'city', 'state', 'country_code',
        'before_value'))
    if not narrowed and offset == 0:
        try:
            fbox = (float(min_lng), float(min_lat), float(max_lng), float(max_lat))
        except (TypeError, ValueError):
            fbox = None
        for r in _filled_points(request.user, request.GET, fill_start, fill_end, fbox):
            did = r['device_str']
            if did not in devices_data:
                devices_data[did] = {"device_id": did, "name": r['device_name'], "locations": []}
            devices_data[did]["locations"].append({
                "id": r['id'], "lat": _jf(r['latitude']), "lng": _jf(r['longitude']),
                "timestamp": r['timestamp'].isoformat(), "speed": _jf(r['speed']),
                "city": None, "state": None, "country": None, "flag": '',
                "transport_mode": 'vehicle', "filled": True,
            })

    resp = {"devices": list(devices_data.values()), "locations": locations_data, "sort_key": sort_key, "sort_dir": sort_dir, "has_more": has_more}
    if last_cursor_ts is not None and has_more:
        resp['next_before_value'] = last_cursor_value
        resp['next_before_id'] = last_cursor_id
    return JsonResponse(resp)


def _tile_coords(lat, lng, z):
    """Convert lat/lng to tile x/y at zoom z."""
    import math
    n = 2 ** z
    x = int((lng + 180) / 360 * n)
    lat_r = math.radians(lat)
    y = int((1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


# The All-time map only asks for tiles at or above its detail zoom; the warm-up
# renders the user's busiest places down to this zoom ahead of time.
_TILE_WARM_MAX_ZOOM = 15
_TILE_WARM_TOP_CELLS = 25
_TILE_WARM_MAX_TILES = 200


def _tile_filters(user_id, get):
    """Parse a tile request's filters into (sql fragments, params, cache tag, ttl).

    Shared by the view and the background warm-up so both compute the same cache
    key — a warmed tile is only worth anything if the browser's request hits it.
    """
    device_id = get.get("device_id")
    params = {}
    extra_where = []

    if get.get("start_date") and get.get("end_date"):
        tag = f"range:{get.get('start_date')}:{get.get('end_date')}"
        cache_ttl = 30
        try:
            start = datetime.fromisoformat(get.get("start_date")).replace(hour=0, minute=0, second=0)
            end_dt = datetime.fromisoformat(get.get("end_date")).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end_dt):
                end_dt = aware_local(end_dt, end_of_day=True)
            extra_where.append("AND l.timestamp >= %(ts_start)s AND l.timestamp <= %(ts_end)s")
            params["ts_start"] = start
            params["ts_end"] = end_dt
            # Historical date ranges don't change — cache for 1 hour
            if end_dt < timezone.now() - timedelta(hours=1):
                cache_ttl = 3600
        except (ValueError, TypeError):
            pass
    elif get.get("all"):
        # Keyed on the coarse generation (moves at most every ~10 min) rather
        # than cache_gen, which every push bumps: an All-time tile is expensive
        # and the whole point is that zooming back in is served from cache.
        tag = f"all:{_slow_gen(user_id)}"
        cache_ttl = 3600
    else:
        h = _hours_param(get.get("hours", "24"))
        tag = f"hours:{h}"
        extra_where.append("AND l.timestamp >= %(since)s")
        params["since"] = timezone.now() - timedelta(hours=h)
        # Scale cache TTL with time range — large ranges change slowly
        if h >= 720:
            cache_ttl = 600
        elif h >= 168:
            cache_ttl = 300
        elif h >= 24:
            cache_ttl = 120
        else:
            cache_ttl = 30

    tag += f":{device_id or ''}"
    place = _place_filter(get)
    for f, v in place.items():
        if f == 'boundary':
            match = _BOUNDARY_MATCH_SQL.format(col='l.location', param='%(place_boundary)s')
            extra_where.append(f"AND {match}")
            params['place_boundary'] = int(v)
            continue
        # Field names come from _PLACE_FILTER_FIELDS, never from the request.
        extra_where.append(f"AND l.{f} = %(place_{f})s")
        params[f"place_{f}"] = v
    if place:
        tag += ':' + _place_tag(place)
    modes = _mode_filter(get)
    if modes is not None:
        # Every mode switched off: an empty array's type can't be inferred.
        extra_where.append("AND l.transport_mode = ANY(%(modes)s)" if modes else "AND FALSE")
        if modes:
            params["modes"] = list(modes)
        tag += ':' + _mode_tag(user_id, modes)
    return extra_where, params, tag, cache_ttl


def _render_tile(user_id, z, x, y, get):
    """Render one Mapbox Vector Tile of the user's points (cached). Returns
    (bytes, cache_ttl); empty bytes for an empty tile."""
    extra_where, params, tag, cache_ttl = _tile_filters(user_id, get)
    if get.get("filled") == "1":
        tag += ":filled"
    cache_key = f"tile:{user_id}:{z}:{x}:{y}:{tag}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached, cache_ttl

    # Device ids resolved up front: a per-row join to tracker_device just to
    # test user_id cost as much as the scan itself on a dense tile.
    devices = Device.objects.filter(user_id=user_id)
    if get.get("device_id"):
        devices = devices.filter(device_id=get.get("device_id"))
    dev_ids = list(devices.values_list("id", flat=True))
    if not dev_ids:
        cache.set(cache_key, b"", timeout=cache_ttl)
        return b"", cache_ttl

    params.update({
        "z": z, "x": x, "y": y, "dev_ids": dev_ids,
        # One point per grid cell about a CSS pixel wide (tiles render at 512px),
        # so every distinct spot keeps its dot at every zoom while a tile over
        # home — 800k fixes in one z12 tile — stays a few thousand features.
        "grid_deg": 360.0 / (2 ** z) / 512,
    })
    filter_clause = "\n          ".join(extra_where)

    # Missed fixes the gap filler put back (``filled=1``, as on every map but
    # the editor), thinned the same way and drawn as ordinary track points. They
    # have no geocode or mode, so only the time window applies to them, and a
    # place filter or a mode filter without driving leaves them out
    # (_filled_points). Ids are negated so they never match a Location.
    filled_cte = filled_rows = ""
    modes = _mode_filter(get)
    if (get.get("filled") == "1" and not _place_filter(get) and (modes is None or "vehicle" in modes)
            and UserProfile.objects.filter(user_id=user_id, fill_missed_fixes=True).exists()):
        fill_where = "\n          ".join(
            w.replace("l.timestamp", "i.timestamp") for w in extra_where if "l.timestamp" in w)
        filled_cte = f"""
    filled AS (
        SELECT min(i.id) AS id
        FROM tracker_inferredlocation i
        JOIN tracker_editbatch b ON b.id = i.batch_id
        CROSS JOIN bounds
        WHERE i.device_id = ANY(%(dev_ids)s)
          AND b.kind = 'auto' AND NOT b.undone
          AND i.longitude BETWEEN ST_XMin(bounds.geom_4326) AND ST_XMax(bounds.geom_4326)
          AND i.latitude BETWEEN ST_YMin(bounds.geom_4326) AND ST_YMax(bounds.geom_4326)
          {fill_where}
        GROUP BY floor(i.latitude / %(grid_deg)s), floor(i.longitude / %(grid_deg)s)
        LIMIT 5000
    ),"""
        filled_rows = """
        UNION ALL
        SELECT
            ST_AsMVTGeom(ST_Transform(ST_SetSRID(ST_MakePoint(i.longitude, i.latitude), 4326), 3857),
                         bounds.geom, 4096, 256, true) AS geom,
            -i.id AS id, i.speed, NULL::varchar AS city, NULL::varchar AS state,
            NULL::varchar AS country, ''::varchar AS flag,
            EXTRACT(EPOCH FROM i.timestamp)::bigint AS ts,
            NULL::varchar AS place_name, NULL::varchar AS poi_name,
            d.device_id, COALESCE(d.name, d.device_id) AS device_name, true AS filled
        FROM filled
        JOIN tracker_inferredlocation i ON i.id = filled.id
        JOIN tracker_device d ON d.id = i.device_id
        CROSS JOIN bounds"""

    # Thin first on the bare id, then fetch the display columns for the
    # survivors only. The earlier DISTINCT ON (ST_SnapToGrid(...)) sorted every
    # full row in the tile — to disk, on a dense tile — and the exact
    # ST_Intersects on geography cost as much again; a hash aggregate over two
    # float columns plus the index's bbox test is ~15x faster. Points the bbox
    # lets through from just outside the tile are clipped by ST_AsMVTGeom.
    # Geography operators, NOT ::geometry, in the WHERE: tracker_location.location
    # is a geography column with a geography GiST index, and casting it in the
    # predicate makes that index unusable (a whole-table scan per tile, invisible
    # because /api/tiles/ is excluded from access logging). min(id) picks each
    # cell's oldest fix, which stays the same as new points arrive.
    sql = f"""
    WITH bounds AS (
        SELECT ST_TileEnvelope(%(z)s, %(x)s, %(y)s) AS geom,
               ST_Transform(ST_TileEnvelope(%(z)s, %(x)s, %(y)s), 4326) AS geom_4326
    ),
    picked AS (
        SELECT min(l.id) AS id
        FROM tracker_location l CROSS JOIN bounds
        WHERE l.device_id = ANY(%(dev_ids)s)
          AND l.location && bounds.geom_4326::geography
          {filter_clause}
        GROUP BY floor(l.latitude / %(grid_deg)s), floor(l.longitude / %(grid_deg)s)
        LIMIT 50000
    ),{filled_cte}
    pts AS (
        SELECT
            ST_AsMVTGeom(ST_Transform(l.location::geometry, 3857), bounds.geom, 4096, 256, true) AS geom,
            l.id, l.speed, l.city, l.state, l.country, l.flag,
            EXTRACT(EPOCH FROM l.timestamp)::bigint AS ts,
            l.place_name, p.name AS poi_name,
            d.device_id, COALESCE(d.name, d.device_id) AS device_name, false AS filled
        FROM picked
        JOIN tracker_location l ON l.id = picked.id
        JOIN tracker_device d ON d.id = l.device_id
        CROSS JOIN bounds
        LEFT JOIN tracker_poi p ON p.id = l.poi_id{filled_rows}
    )
    SELECT ST_AsMVT(pts.*, 'locations') FROM pts;
    """

    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        tile_data = bytes(cursor.fetchone()[0] or b"")

    cache.set(cache_key, tile_data, timeout=cache_ttl)
    return tile_data, cache_ttl


@login_required
def vector_tile(request, z, x, y):
    """Serve Mapbox Vector Tiles generated by PostGIS ST_AsMVT."""
    if not HAS_POSTGIS:
        return HttpResponse(status=404)

    tile_data, cache_ttl = _render_tile(request.user.id, z, x, y, request.GET)
    if not tile_data:
        response = HttpResponse(status=204)
    else:
        response = HttpResponse(tile_data, content_type="application/x-protobuf")
    # private: these are one user's points. The All-time map puts a data version
    # (?v=) in the URL, so a long browser cache is safe and a tile the client
    # prefetched is reused without another round trip.
    if request.GET.get("all") and request.GET.get("v"):
        cache_ttl = 3600
    response["Cache-Control"] = f"private, max-age={cache_ttl}"
    return response


def _kick_tile_warmup(user_id, cells, device_id, version):
    """Pre-render the All-time tiles around the user's busiest places, once per
    data version, so the first zoom into home/work/regulars is a cache hit."""
    if not cache.add(f"tilewarm:{user_id}:{device_id or ''}:{version}", 1, 3600):
        return
    db_thread(_warm_tiles, args=(user_id, list(cells), device_id)).start()


def _warm_tiles(user_id, cells, device_id):
    try:
        d = _FOG_CELLS_PER_DEG
        triples = [(cells[i + 2], cells[i], cells[i + 1]) for i in range(0, len(cells), 3)]
        triples.sort(reverse=True)
        spots = [(gx / d, gy / d) for _n, gy, gx in triples[:_TILE_WARM_TOP_CELLS]]
        get = {"all": "1", "filled": "1"}   # what the map asks for
        if device_id:
            get["device_id"] = device_id
        tiles = []
        seen = set()
        # Coarse zooms first: one of those covers many spots and is what the
        # first zoom-in asks for.
        for z in range(6, _TILE_WARM_MAX_ZOOM + 1):
            for lng, lat in spots:
                key = (z,) + _tile_coords(lat, lng, z)
                if key not in seen:
                    seen.add(key)
                    tiles.append(key)
        for z, x, y in tiles[:_TILE_WARM_MAX_TILES]:
            _render_tile(user_id, z, x, y, get)
    except Exception:
        logger.exception("tile warm-up failed for user %s", user_id)


@login_required
def locations_geojson_api(request):
    """Return locations as GeoJSON FeatureCollection."""
    device_id = request.GET.get("device_id")
    all_time = request.GET.get("all")
    limit = _int_param(request.GET.get("limit"), 5000, 1, 50000)

    locations = Location.objects.filter(device__user=request.user)

    if not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        since = timezone.now() - timedelta(hours=hours)
        locations = locations.filter(timestamp__gte=since)

    if device_id:
        locations = locations.filter(device__device_id=device_id)

    locations = locations.select_related('device').order_by('timestamp')[:limit]

    features = []
    for loc in locations:
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [_jf(loc.longitude), _jf(loc.latitude)]},
            "properties": {
                "timestamp": loc.timestamp.isoformat(),
                "device": loc.device.name or loc.device.device_id,
                "city": loc.city,
                "country": loc.country,
            },
        })

    return JsonResponse({"type": "FeatureCollection", "features": features})


# ---------------------------------------------------------------------------
# Stats & Visits API
# ---------------------------------------------------------------------------

# ── Reusable compute helpers ───────────────────────────────────────────────
# The heavy aggregations below are extracted so both the live API views and the
# nightly StatsSnapshot worker (tracker/stats_tasks.py) run identical logic.
# Each takes a prepared queryset / user and returns a plain dict — no request,
# no caching.

def _compute_overview_from_qs(locations, user):
    """Overall counts (points, countries, cities, states, devices, span)."""
    total = locations.count()
    # A flown-over country is not a visited one: imported flight tracks stay out of the place counts.
    ground = exclude_flight_import(locations)
    countries = ground.exclude(country='').values('country').distinct().count()
    cities = ground.exclude(city='').values('city', 'country').distinct().count()
    states = ground.exclude(state='').values('state', 'country').distinct().count()
    devices = Device.objects.filter(user=user).count()
    first = locations.order_by('timestamp').values_list('timestamp', flat=True).first()
    last = locations.order_by('-timestamp').values_list('timestamp', flat=True).first()
    return {
        "total_points": total,
        "countries": countries,
        "cities": cities,
        "states": states,
        "devices": devices,
        "first_location": first.isoformat() if first else None,
        "last_location": last.isoformat() if last else None,
    }


def _compute_distance_from_qs(locations, granularity='daily'):
    """Gated daily/hourly distance buckets + total_km for a location queryset."""
    rows = locations.order_by('device', 'timestamp').values_list(
        'device_id', 'latitude', 'longitude', 'timestamp', 'accuracy'
    ).iterator(chunk_size=10000)
    bucket_km = defaultdict(float)
    total_km = 0.0
    for _dev_id, grp in groupby(rows, key=lambda r: r[0]):
        dev_points = ((lat, lon, ts, acc) for _d, lat, lon, ts, acc in grp)
        for cdt, km in _gated_distance_segments(dev_points):
            # Bucket by the user's LOCAL day/hour, not UTC. cdt is an aware UTC
            # instant; timezone.localtime converts it to the zone activated for
            # this user (UserTimezoneMiddleware for a request, user_timezone()
            # for the snapshot worker), so an evening drive lands on the day it
            # was actually driven rather than tomorrow.
            local = timezone.localtime(cdt)
            key = local.strftime('%Y-%m-%d %H') if granularity == "hourly" else local.strftime('%Y-%m-%d')
            bucket_km[key] += km
            total_km += km
    keys = sorted(bucket_km.keys())
    return {
        "days": keys,
        "distances": [round(bucket_km[k], 2) for k in keys],
        "total_km": round(total_km, 2),
    }


def _compute_transport_breakdown_from_qs(qs):
    """Distance and time split by transport mode.

    Distance reuses the same gated segments as distance_api, so the totals here
    agree with the headline number instead of being a second, rawer estimate.
    """
    from .transport_tasks import MODES, mode_interval_seconds

    per_mode = {m: {'km': 0.0, 'points': 0, 'seconds': 0.0} for m in MODES}
    unclassified = 0

    # order_by() is required: Location has Meta.ordering ['-timestamp'], which a
    # values_list(...).distinct() inherits — forcing timestamp into the SELECT and
    # breaking the DISTINCT, so this would yield one row per point rather than one
    # per device.
    for dev_id in qs.order_by().values_list('device_id', flat=True).distinct():
        rows = (
            qs.filter(device_id=dev_id)
            .order_by('timestamp', 'id')
            .values('latitude', 'longitude', 'timestamp', 'accuracy', 'transport_mode')
            .iterator(chunk_size=5000)
        )
        # Walk each run of same-mode points as its own track so the gated
        # distance never credits movement across a mode change.
        for mode, group in groupby(rows, key=lambda r: r['transport_mode']):
            g = list(group)
            if not mode:
                unclassified += len(g)
                continue
            bucket = per_mode.setdefault(mode, {'km': 0.0, 'points': 0, 'seconds': 0.0})
            bucket['points'] += len(g)
            for i in range(1, len(g)):
                bucket['seconds'] += mode_interval_seconds(
                    mode, (g[i]['timestamp'] - g[i - 1]['timestamp']).total_seconds())
            pts = [(r['latitude'], r['longitude'], r['timestamp'], r['accuracy']) for r in g]
            # These runs are already classified *motion* (still/unclassified runs
            # are skipped above), so start MOVING — otherwise each run would drop
            # its leading ≤_DIST_EXIT_RADIUS_M and the per-mode totals would fall
            # short of the headline whole-track distance.
            for _ts, km in _gated_distance_segments(pts, initial_state='MOVING'):
                bucket['km'] += km

    return _transport_payload(per_mode, unclassified)


def _transport_payload(per_mode, unclassified):
    """Shape ``{mode: {'km','points','seconds'}}`` totals into the API payload.

    Split out so the live whole-history pass above and the snapshot's per-day
    roll-up (``stats_partials``) produce byte-identical output rather than two
    hand-copied tails that drift.
    """
    modes = [
        {
            'mode': m,
            'km': round(v['km'], 2),
            'points': v['points'],
            'hours': round(v['seconds'] / 3600.0, 2),
        }
        for m, v in per_mode.items() if v['points']
    ]
    modes.sort(key=lambda d: -d['km'])
    return {'modes': modes, 'unclassified': unclassified}


def _get_snapshot_or_kick(user):
    """Return the user's StatsSnapshot if a finished computation exists, else
    trigger a background compute (once) and return None so the caller falls back
    to a live computation for this one request. This is the bridge that makes the
    Stats/Visits/Places pages instant: the all-time, unfiltered views read from
    the snapshot instead of recomputing the whole history live."""
    # Decide on the small status columns only; defer the heavy JSON blobs so the
    # common (snapshot-ready) request loads just the one field it serves (via
    # _snapshot_response's deferred attribute access) instead of all four.
    snap = (StatsSnapshot.objects.filter(user=user)
            .only('id', 'status', 'computed_at')
            .first())
    if snap and snap.status == 'done' and snap.computed_at:
        return snap
    try:
        from .stats_tasks import start_stats_compute
        start_stats_compute(user.id)
    except Exception:
        pass
    return None


def _snapshot_response(snap, field):
    """Serialize a snapshot JSON field with its freshness metadata attached."""
    payload = dict(getattr(snap, field) or {})
    payload['computed_at'] = snap.computed_at.isoformat() if snap.computed_at else None
    payload['source'] = 'snapshot'
    return JsonResponse(payload)


@login_required
def stats_api(request):
    """Overall statistics with time filtering."""
    device_id = request.GET.get("device_id")
    all_time = request.GET.get("all")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)

    # Default all-time view (no filters) → serve the precomputed snapshot instantly.
    if all_time and not device_id and not (start_date and end_date):
        snap = _get_snapshot_or_kick(request.user)
        if snap:
            return _snapshot_response(snap, 'stats_json')

    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"stats:{request.user.id}:{gen}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    locations = Location.objects.filter(device__user=request.user)

    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            locations = locations.filter(timestamp__gte=start, timestamp__lte=end)
        except (ValueError, TypeError):
            pass
    elif not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        since = timezone.now() - timedelta(hours=hours)
        locations = locations.filter(timestamp__gte=since)

    if device_id:
        locations = locations.filter(device__device_id=device_id)

    result = _compute_overview_from_qs(locations, request.user)
    cache.set(cache_key, result, timeout=600)
    return JsonResponse(result)


@login_required
def countries_api(request):
    """Distinct visited country (and US state) codes for the scratch map."""
    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"countries:{request.user.id}:{gen}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = Location.objects.filter(device__user=request.user)
    rows = (
        qs.exclude(country_code__isnull=True).exclude(country_code='')
        .values('country_code', 'country').distinct()
    )
    names = {}
    for r in rows:
        cc = (r['country_code'] or '').upper()
        if cc:
            names.setdefault(cc, r['country'] or cc)

    # US states the user has set foot in (postal-abbrev or full name as stored).
    # order_by() clears Location's Meta.ordering ['-timestamp']; without it the
    # inherited ordering forces timestamp into the SELECT and breaks DISTINCT,
    # returning a duplicate state per matching point (and scanning the whole set).
    states = sorted(
        s for s in qs.filter(country_code__iexact='US')
        .exclude(state='').exclude(state__isnull=True)
        .order_by().values_list('state', flat=True).distinct()
        if s
    )

    result = {
        'codes': sorted(names.keys()),
        'names': names,
        'count': len(names),
        'states': states,
    }
    cache.set(cache_key, result, timeout=600)
    return JsonResponse(result)


# Fog of war grid: 0.001° ≈ 111m of latitude. Cells narrow toward the poles,
# which only makes the dedup finer — the client reveals a fixed metre radius.
_FOG_CELLS_PER_DEG = 1000


def _visited_cells(user, device_id=None, place=None, modes=None):
    """Distinct ~110m cells the user has ever been in, with a point count each.

    Shared by the fog of war and the map's All-time overview, so the
    whole-history GROUP BY runs once for both. Deliberately *not* keyed on
    cache_gen: every push increments the gen, and a full-history scan is far too
    expensive to redo per push. All-time exploration barely moves in an hour, so
    a plain TTL is the right trade — same reasoning as StatsSnapshot being
    decoupled from the gen.

    ``modes`` is the map's transport filter ([_mode_filter]); the fog never
    passes one, since explored ground stays explored however you got there.

    Returns ``{'cells': [gy, gx, n, ...], 'bounds': [[w, s], [e, n]] | None}``.
    """
    place = place or {}
    cache_key = (f"visited_cells:{user.id}:{device_id or 'all'}:{_place_tag(place) if place else ''}"
                 f"{':' + _mode_tag(user.id, modes) if modes is not None else ''}")
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    # The everyday unfiltered view reads the nightly precompute (stored cells
    # plus the points received since), so it never scans the whole history.
    # Shorter TTL than the live scan: the merge is cheap and the tail moves.
    if not place and modes is None:
        from . import map_precompute
        stored = map_precompute.read_cells(user, device_id)
        if stored is not None:
            cache.set(cache_key, stored, timeout=300)
            return stored

    # A mode filter that names plane means "show me my flights": the mode filter
    # below is then what narrows, not the flown-points exclusion.
    qs = exclude_flight_import(Location.objects.filter(device__user=user), flown=modes is None)
    if device_id:
        qs = qs.filter(device__device_id=device_id)
    if place:
        qs = _filter_by_place(qs, place)
    if modes is not None:
        qs = qs.filter(transport_mode__in=modes)
    # order_by() clears Location's Meta.ordering ['-timestamp']; without it the
    # inherited ordering is appended to the GROUP BY and shatters it per row.
    rows = (
        qs.annotate(
            gy=Cast(Round(F('latitude') * _FOG_CELLS_PER_DEG), IntegerField()),
            gx=Cast(Round(F('longitude') * _FOG_CELLS_PER_DEG), IntegerField()),
        )
        .order_by().values_list('gy', 'gx').annotate(n=Count('id'))
    )

    # Flat [y0, x0, n0, y1, ...] — a third the JSON of objects, and gzip
    # compresses the runs well.
    cells = []
    min_y = min_x = max_y = max_x = None
    for gy, gx, n in rows.iterator(chunk_size=10000):
        if gy is None or gx is None:
            continue
        cells.extend((gy, gx, n))
        if min_y is None:
            min_y = max_y = gy
            min_x = max_x = gx
        else:
            min_y = min(min_y, gy); max_y = max(max_y, gy)
            min_x = min(min_x, gx); max_x = max(max_x, gx)

    bounds = None
    if min_y is not None:
        d = _FOG_CELLS_PER_DEG
        bounds = [[min_x / d, min_y / d], [max_x / d, max_y / d]]
    result = {'cells': cells, 'bounds': bounds}
    cache.set(cache_key, result, timeout=3600)
    return result


@login_required
def fog_api(request):
    """Distinct ~110m cells the user has ever been in, for the fog-of-war mask."""
    triples = _visited_cells(request.user)['cells']
    cells = []
    for i in range(0, len(triples), 3):
        cells.append(triples[i])
        cells.append(triples[i + 1])
    return JsonResponse({'cells': cells, 'count': len(cells) // 2, 'per_deg': _FOG_CELLS_PER_DEG})


@login_required
def map_overview_api(request):
    """Everywhere the user has ever been, for the map's All-time view.

    One cached response of visited ~110m cells with a point count each, so even
    a single fix at a one-off stop shows up — where the old All-time path walked
    the whole history in Python and thinned it to 4000 points a device, which
    dropped exactly those places. Detail comes from the vector tiles once zoomed
    in; ``version`` goes into their URL so the browser can cache them safely.
    """
    device_id = request.GET.get('device_id') or None
    if device_id and not Device.objects.filter(user=request.user, device_id=device_id).exists():
        return JsonResponse({'cells': [], 'bounds': None, 'per_deg': _FOG_CELLS_PER_DEG, 'version': 0})
    place = _place_filter(request.GET)
    modes = _mode_filter(request.GET)
    data = _visited_cells(request.user, device_id, place, modes)
    version = _slow_gen(request.user.id)
    # Warm-up covers the everyday unfiltered view; a place or mode filter is one-off.
    if HAS_POSTGIS and data['cells'] and not place and modes is None:
        _kick_tile_warmup(request.user.id, data['cells'], device_id, version)
    return JsonResponse({**data, 'per_deg': _FOG_CELLS_PER_DEG, 'version': version})


@login_required
def yearly_overview_api(request):
    """Yearly overview: week/month/year stats with comparisons and top places."""
    # Always all-time → serve the precomputed snapshot when available.
    snap = _get_snapshot_or_kick(request.user)
    if snap:
        return _snapshot_response(snap, 'yearly_json')

    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"yearly:{request.user.id}:{gen}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    result = _compute_yearly_payload(request.user)
    cache.set(cache_key, result, timeout=1800)
    return JsonResponse(result)


def _compute_yearly_payload(user, place_stats=None, visits=None):
    """Week/month/year comparison stats, monthly breakdown, and top
    cities/countries/places (POI visits + custom places). Always all-time.

    Everything here is a DB aggregate except the custom-place loop at the bottom,
    which streams every point inside each geofence twice (distinct days, then
    dwell). `place_stats` lets the snapshot's partials cache supply those as
    ``{place_id: {'days': int, 'dwell': int}}`` and skip both scans. ``None`` —
    every live call site — behaves exactly as before.

    ``visits`` is the snapshot's ``_compute_visits_from_qs`` payload (it already
    carries ``time_spent`` per city and country). With it the payload also holds
    ``top_cities_time`` / ``top_countries_time``, the same lists ranked by time
    spent instead of points recorded, each row with ``seconds``. Without it (a
    live call: the whole-history dwell walk is not something to run per request)
    those two keys are absent. ``top_places_time`` needs no walk and is always
    present. The original ``top_*`` lists are unchanged.
    """
    # Local, so "this week"/"this month"/"this year" start at the user's own
    # midnight. The .replace(hour=0, ...) boundaries below are only local ones
    # because `now` carries the active zone; on a UTC `now` they'd be UTC.
    now = timezone.localtime()
    qs = Location.objects.filter(device__user=user)

    def _period_stats(start, end):
        period = qs.filter(timestamp__gte=start, timestamp__lt=end)
        pts = period.count()
        countries = period.exclude(country='').values('country').distinct().count()
        cities = period.exclude(city='').values('city', 'country').distinct().count()
        return {"points": pts, "countries": countries, "cities": cities}

    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    last_week_start = week_start - timedelta(days=7)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_start = (month_start - timedelta(days=1)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    last_year_start = year_start.replace(year=year_start.year - 1)

    this_week = _period_stats(week_start, now)
    last_week = _period_stats(last_week_start, week_start)
    this_month = _period_stats(month_start, now)
    last_month = _period_stats(last_month_start, month_start)
    this_year = _period_stats(year_start, now)
    last_year = _period_stats(last_year_start, year_start)

    # Monthly breakdown for this year
    monthly = []
    for m in range(1, now.month + 1):
        m_start = year_start.replace(month=m)
        m_end = year_start.replace(month=m + 1) if m < 12 else now.replace(year=now.year + 1, month=1, day=1)
        period = qs.filter(timestamp__gte=m_start, timestamp__lt=m_end)
        monthly.append({"month": m, "points": period.count()})

    # Top cities (all time)
    top_cities = list(
        qs.exclude(city='').values('city', 'country').annotate(count=Count('id')).order_by('-count')[:10]
    )
    top_countries = list(
        qs.exclude(country='').values('country').annotate(count=Count('id')).order_by('-count')[:10]
    )

    # Top POI places by visit count (from pre-computed Visit table)
    from .models import Visit as VisitModel
    from django.db.models import ExpressionWrapper, DurationField, F, Sum
    top_places_raw = list(
        VisitModel.objects.filter(device__user=user, poi__isnull=False)
        .values('poi_id', 'poi__name', 'poi__address')
        .annotate(
            visit_count=Count('id'),
            total_duration=Sum(ExpressionWrapper(
                F('end_time') - F('start_time'), output_field=DurationField()
            )),
        )
        .order_by('-visit_count')[:10]
    )
    top_places = []
    for p in top_places_raw:
        dur_s = int(p['total_duration'].total_seconds()) if p['total_duration'] else 0
        label = p['poi__name']
        if p['poi__address']:
            label = f"{p['poi__name']}, {p['poi__address']}"
        top_places.append({
            'name': label,
            'count': p['visit_count'],
            'total_time': dur_s,
        })

    # User-defined custom places count as visits too — a "visit" is a distinct
    # day with points inside the geofence; total_time is the dwell sum. Merged
    # into the same Top Places list and re-ranked.
    for p in CustomPlace.objects.filter(user=user):
        if place_stats is not None:
            st = place_stats.get(p.id) or {}
            day_count = st.get('days', 0)
            total_time = st.get('dwell', 0)
        else:
            nearby = _find_nearby_locations(qs, p.latitude, p.longitude, p.radius_m)
            day_count = len(_group_by_day(nearby, in_place=True))
            total_time = _calc_dwell_time(nearby) if day_count else 0
        if not day_count:
            continue
        top_places.append({
            'name': p.name,
            'count': day_count,
            'total_time': total_time,
            'is_custom': True,
        })
    custom_rows = [p for p in top_places if p.get('is_custom')]
    top_places.sort(key=lambda x: -x['count'])
    top_places = top_places[:10]

    # The same places ranked by time spent there (the Stats page shows durations,
    # not point or visit counts).
    poi_by_time = []
    for p in (VisitModel.objects.filter(device__user=user, poi__isnull=False)
              .values('poi_id', 'poi__name', 'poi__address')
              .annotate(visit_count=Count('id'),
                        total_duration=Sum(ExpressionWrapper(
                            F('end_time') - F('start_time'), output_field=DurationField())))
              .order_by('-total_duration')[:10]):
        label = p['poi__name']
        if p['poi__address']:
            label = f"{p['poi__name']}, {p['poi__address']}"
        poi_by_time.append({
            'name': label, 'count': p['visit_count'],
            'total_time': int(p['total_duration'].total_seconds()) if p['total_duration'] else 0,
        })
    top_places_time = sorted(poi_by_time + custom_rows, key=lambda x: -x['total_time'])[:10]

    top_cities_time = top_countries_time = None
    if visits is not None:
        by_city = defaultdict(float)
        for c in visits.get('cities') or []:
            if c.get('time_spent'):
                by_city[(c['city'], c['country'])] += c['time_spent']
        top_cities_time = [
            {'city': c, 'country': ct, 'seconds': round(sec)}
            for (c, ct), sec in sorted(by_city.items(), key=lambda kv: -kv[1])[:10]]
        top_countries_time = sorted(
            ({'country': c['country'], 'seconds': c['time_spent']}
             for c in visits.get('countries') or [] if c.get('time_spent')),
            key=lambda r: -r['seconds'])[:10]

    result = {
        "this_week": this_week, "last_week": last_week,
        "this_month": this_month, "last_month": last_month,
        "this_year": this_year, "last_year": last_year,
        "monthly_breakdown": monthly,
        "top_cities": top_cities,
        "top_countries": top_countries,
        "top_places": top_places,
        "top_places_time": top_places_time,
        "year": now.year,
    }
    if top_cities_time is not None:
        result["top_cities_time"] = top_cities_time
        result["top_countries_time"] = top_countries_time
    return result


def _haversine_km(lat1, lon1, lat2, lon2):
    """Calculate distance between two points in km using haversine formula."""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ── Distance accumulation (GPS-jitter resistant) ──────────────────────────────
# Summing the straight line between every consecutive fix turns a stationary
# device that logs rapidly (e.g. GPSLogger at 1 fix/sec) into thousands of phantom
# miles: each fix jitters by metres-to-tens-of-metres and that random walk piles
# up. Three-stage defence: (1) resample to a short time-window *centroid* —
# averaging N jittery fixes collapses their noise by ~√N, so a stationary
# cluster's centroids barely move; (2) *anchor-gate* the centroids — only credit
# movement that clears the GPS error bars, and don't let a stray fix walk the
# anchor off true position; (3) a STATIONARY↔MOVING *dwell* state machine — a
# parked phone whose position slowly wanders (and whose Doppler speed reads a
# nonzero ~1-2 mph, indistinguishable from a real slow walk) still oscillates
# around one centre. The gate alone can't catch that: each ~30-100 m drift hop
# clears it and walks the anchor along, integrating to miles. So credit is only
# released once the track *sustains* a departure well past a dwell radius (real
# travel) and is suppressed while it merely wanders in place.
_DIST_WINDOW_S = 30            # resample window: centroid of all fixes in each 30s bin
_DIST_MIN_GATE_M = 25.0        # ignore moves below this even with a perfect fix
_DIST_ACC_GATE_MULT = 2.5      # ...otherwise require 2.5× the (worse) reported accuracy
_DIST_DEFAULT_ACC_M = 15.0     # assumed accuracy when a fix reports none
_DIST_MAX_ACCURACY_M = 100.0   # drop fixes less accurate than this from the distance stream
_DIST_MAX_SPEED_MPS = 280.0    # ~1000 km/h: a faster segment is a GPS teleport, not travel
_DIST_GAP_RESET_S = 7200       # >2h between fixes → separate trip, re-anchor
# Dwell state machine (kills stationary-drift phantom miles without a speed filter):
_DIST_DWELL_RADIUS_M = 50.0    # inner "home/settled" radius (hysteresis low)
_DIST_EXIT_RADIUS_M = 150.0    # sustained net displacement to confirm a real departure (hysteresis high)
_DIST_EXIT_ACC_MULT = 2.5      # exit bar for coarse fixes: max(150, 2.5× worst accuracy)
_DIST_EXIT_CONFIRM_S = 60.0    # min continuous time outside dwell before an exit can confirm
_DIST_SETTLE_S = 180.0         # continuous in-radius dwell to declare arrival → STATIONARY
_DIST_DWELL_EMA_ALPHA = 0.2    # pull dwell/settle centre toward incoming centroids


def _seg_distance_m(anchor, pt):
    """Metres to credit for moving anchor→pt, and whether to advance the anchor.

    `anchor`/`pt` are ``(lat, lon, epoch_seconds, accuracy)``. Rejects
    sub-uncertainty jitter and teleport spikes. Returns
    ``(credit_metres, advance_anchor)``; the caller keeps the same anchor when
    ``advance_anchor`` is False so back-and-forth noise can't add.
    """
    a_lat, a_lon, a_ts, a_acc = anchor
    lat, lon, ts, acc = pt
    dt = ts - a_ts
    if dt <= 0 or dt > _DIST_GAP_RESET_S:
        return 0.0, True   # out of order / separate trip → re-anchor, count nothing
    d_m = _haversine_km(a_lat, a_lon, lat, lon) * 1000.0
    # Must clear the combined position uncertainty (and a hard floor): a "move"
    # smaller than your error bars is indistinguishable from noise.
    gate = max(_DIST_MIN_GATE_M,
               _DIST_ACC_GATE_MULT * max(a_acc or _DIST_DEFAULT_ACC_M, acc or _DIST_DEFAULT_ACC_M))
    if d_m < gate:
        return 0.0, False  # within noise → keep the anchor put
    if d_m / dt > _DIST_MAX_SPEED_MPS:
        return 0.0, False  # implausible jump → ignore the spike, keep the anchor
    return d_m, True       # real movement → count it and advance


def _gated_distance_segments(points, initial_state='STATIONARY'):
    """Yield ``(ts, km)`` for each credited travel segment of one device's track.

    `points` is a time-ordered iterable of ``(lat, lon, ts, accuracy)`` (``ts`` a
    datetime). Fixes are resampled to ``_DIST_WINDOW_S`` centroids to kill GPS
    jitter, then run through a STATIONARY↔MOVING dwell machine so a parked phone
    whose position slowly drifts credits ~0 while genuine travel counts in full.
    ``ts`` of each yield is the window's last fix time (for day/hour bucketing).

    While STATIONARY the ``anchor`` is the dwell centre: nothing is credited until
    the track *sustains* a departure past ``_DIST_EXIT_RADIUS_M`` for
    ``_DIST_EXIT_CONFIRM_S`` (then one straight-line ``anchor→exit`` is credited,
    so an in-place wander that eventually leaves counts only the net departure).
    While MOVING the anchor walks forward and each hop is credited via
    [_seg_distance_m] exactly as before (so full travel paths and round-trip legs
    are preserved), until the track settles within ``_DIST_DWELL_RADIUS_M`` for
    ``_DIST_SETTLE_S`` and snaps back to STATIONARY.

    `initial_state` lets callers that pre-split a track into already-classified
    *motion* runs (``_compute_transport_breakdown_from_qs``) start in ``'MOVING'``
    so each run credits from its first gated hop, keeping their totals in step with
    the headline whole-track pass, which uses the ``'STATIONARY'`` default.
    """
    state = initial_state    # 'STATIONARY' | 'MOVING'
    anchor = None            # (lat, lon, epoch, acc): dwell centre / last-credited pos
    exc_since = None         # epoch the track first went continuously outside the dwell radius
    settle_center = None     # (lat, lon) arrival candidate while MOVING
    settle_since = None      # epoch that candidate began
    win = None               # [win_id, sum_lat, sum_lon, sum_epoch, sum_acc, n, last_dt]

    def _finalize(w):
        nonlocal state, anchor, exc_since, settle_center, settle_since
        n = w[5]
        clat, clon, cep, cacc = w[1] / n, w[2] / n, w[3] / n, w[4] / n
        cdt = w[6]
        if anchor is None:
            anchor = (clat, clon, cep, cacc)
            return None

        # Gap / out-of-order reset applies in either state: a >2h gap is a new trip.
        dt = cep - anchor[2]
        if dt <= 0 or dt > _DIST_GAP_RESET_S:
            state = 'STATIONARY'
            anchor = (clat, clon, cep, cacc)
            exc_since = None
            settle_center = None
            settle_since = None
            return None

        worst_acc = max(anchor[3] or _DIST_DEFAULT_ACC_M, cacc or _DIST_DEFAULT_ACC_M)

        if state == 'STATIONARY':
            d = _haversine_km(anchor[0], anchor[1], clat, clon) * 1000.0
            if d < _DIST_DWELL_RADIUS_M:
                # Still inside the dwell neighbourhood: track the true centre so a
                # skewed first fix or a slowly-repositioned phone stays centred.
                a = _DIST_DWELL_EMA_ALPHA
                anchor = (anchor[0] + a * (clat - anchor[0]),
                          anchor[1] + a * (clon - anchor[1]),
                          cep,
                          anchor[3] + a * (cacc - anchor[3]))
                exc_since = None
                return None
            # Outside the dwell neighbourhood — a candidate departure.
            if exc_since is None:
                exc_since = cep
            rexit = max(_DIST_EXIT_RADIUS_M, _DIST_EXIT_ACC_MULT * worst_acc)
            sustained = (cep - exc_since) >= _DIST_EXIT_CONFIRM_S
            speed_ok = (d / dt) <= _DIST_MAX_SPEED_MPS
            if d >= rexit and sustained and speed_ok:
                # Confirmed real departure: credit the net move only, then travel.
                anchor = (clat, clon, cep, cacc)
                state = 'MOVING'
                exc_since = None
                settle_center = None
                settle_since = None
                return (cdt, d / 1000.0)
            return None  # outside but unconfirmed → hold the anchor, credit nothing

        # state == 'MOVING': credit each gated hop, and watch for arrival.
        credit_m, advance = _seg_distance_m(anchor, (clat, clon, cep, cacc))
        if advance:
            anchor = (clat, clon, cep, cacc)
        if (settle_center is None or
                _haversine_km(settle_center[0], settle_center[1], clat, clon) * 1000.0
                >= _DIST_DWELL_RADIUS_M):
            settle_center = (clat, clon)
            settle_since = cep
        else:
            a = _DIST_DWELL_EMA_ALPHA
            settle_center = (settle_center[0] + a * (clat - settle_center[0]),
                             settle_center[1] + a * (clon - settle_center[1]))
            if cep - settle_since >= _DIST_SETTLE_S:
                state = 'STATIONARY'
                anchor = (settle_center[0], settle_center[1], cep, cacc)
                exc_since = None
                settle_center = None
                settle_since = None
        return (cdt, credit_m / 1000.0) if credit_m else None

    for lat, lon, ts, acc in points:
        if acc is not None and acc > _DIST_MAX_ACCURACY_M:
            continue
        epoch = ts.timestamp()
        wid = int(epoch // _DIST_WINDOW_S)
        a = acc if acc is not None else _DIST_DEFAULT_ACC_M
        if win is None:
            win = [wid, lat, lon, epoch, a, 1, ts]
        elif wid == win[0]:
            win[1] += lat; win[2] += lon; win[3] += epoch; win[4] += a; win[5] += 1; win[6] = ts
        else:
            seg = _finalize(win)
            if seg:
                yield seg
            win = [wid, lat, lon, epoch, a, 1, ts]
    if win is not None:
        seg = _finalize(win)
        if seg:
            yield seg


@login_required
def distance_api(request):
    """Daily distance travelled, computed from sequential location points."""
    device_id = request.GET.get("device_id")
    all_time = request.GET.get("all")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)
    granularity = request.GET.get("granularity", "daily")

    # Default all-time daily view → serve the precomputed snapshot's distance.
    if all_time and granularity == "daily" and not device_id and not (start_date and end_date):
        snap = _get_snapshot_or_kick(request.user)
        if snap:
            dist = dict((snap.stats_json or {}).get('distance') or {})
            dist['computed_at'] = snap.computed_at.isoformat() if snap.computed_at else None
            dist['source'] = 'snapshot'
            return JsonResponse(dist)

    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"distance:{request.user.id}:{gen}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    locations = Location.objects.filter(device__user=request.user)

    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            locations = locations.filter(timestamp__gte=start, timestamp__lte=end)
        except (ValueError, TypeError):
            pass
    elif not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        since = timezone.now() - timedelta(hours=hours)
        locations = locations.filter(timestamp__gte=since)

    if device_id:
        locations = locations.filter(device__device_id=device_id)

    result = _compute_distance_from_qs(locations, granularity)
    cache.set(cache_key, result, timeout=600)
    return JsonResponse(result)


# ── Location diagnostics ─────────────────────────────────────────────────────
# A Settings → Diagnostics tool for inspecting tracking health over a chosen device +
# time range: gaps between consecutive points (the clearest signal of dropouts), plus
# accuracy / reported-speed / implied-speed-between-points / altitude / battery ranges.

# Cap the single-pass analysis so a huge range can't OOM a worker; ~300k ≈ 30 days at a
# 10s interval. Beyond it the API asks the user to narrow the range.
_DIAG_MAX_POINTS = 300_000
# Number of equal-time buckets in the gap timeline sparkline (worst gap + point count
# per bucket across the range) — enough resolution to spot where tracking dropped.
_DIAG_TIMELINE_BUCKETS = 120
# Max bins in a single bar's drill-down line graph; per-minute bins coarsen past this.
_DETAIL_MAX_BINS = 300


def _plural(n, one, many=None):
    """``_plural(3, 'point')`` -> "3 points"; ``_plural(1, 'city', 'cities')`` -> "1 city"."""
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _fmt_duration(seconds):
    """Compact human duration ('45s', '3m 5s', '2h 10m', '1d 4h') from seconds."""
    seconds = int(round(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m}m {s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d {h}h" if h else f"{d}d"


def _compute_location_diagnostics(qs, dev_names, window_start=None, window_end=None):
    """Diagnostic stats over a (user/device/time-filtered) Location queryset.

    Gaps and implied speed are **per device** — only consecutive points of the same
    device are compared — computed in one streaming pass grouped by device. `dev_names`
    maps Device.pk → display name for labelling the largest gaps.

    The gap/coverage timeline is bucketed across the **requested window**
    (`window_start`/`window_end`, e.g. the full 30 days the user asked for) rather than
    just the span of the returned data, so stretches with no points at all show up as
    empty (grey) buckets instead of being silently cropped out.
    """
    from itertools import groupby

    total = qs.count()
    if total == 0:
        return {"count": 0}
    if total > _DIAG_MAX_POINTS:
        return {"count": total, "error": "too_many_points", "limit": _DIAG_MAX_POINTS}

    # Global data span up front (cheap, indexed) — used for the headline stats. The
    # timeline, however, is bucketed across the *requested* window (falling back to the
    # data span for "all time", which has no explicit window).
    span_agg = qs.aggregate(tmin=Min('timestamp'), tmax=Max('timestamp'))
    ts_first, ts_last = span_agg['tmin'], span_agg['tmax']
    tl_start = window_start or ts_first
    tl_end = window_end or ts_last
    tl_span = (tl_end - tl_start).total_seconds() if tl_start and tl_end else 0
    tl_bucket = (tl_span / _DIAG_TIMELINE_BUCKETS) if tl_span > 0 else 0
    tl_maxgap = [0.0] * _DIAG_TIMELINE_BUCKETS   # worst gap starting in each time bucket
    tl_points = [0] * _DIAG_TIMELINE_BUCKETS     # point count per bucket (coverage)

    def _bucket(ts):
        if tl_bucket <= 0:
            return 0
        return max(0, min(_DIAG_TIMELINE_BUCKETS - 1,
                          int((ts - tl_start).total_seconds() / tl_bucket)))

    rows = qs.order_by('device_id', 'timestamp').values_list(
        'device_id', 'timestamp', 'accuracy', 'speed', 'altitude', 'battery',
        'latitude', 'longitude',
    ).iterator()
    acc_min = acc_max = None; acc_sum = 0.0; acc_n = 0; acc_missing = 0
    acc_u20 = acc_u50 = acc_o100 = 0
    spd_min = spd_max = None; spd_sum = 0.0; spd_n = 0; spd_missing = 0
    alt_min = alt_max = None; alt_sum = 0.0; alt_n = 0
    bat_min = bat_max = None
    gaps = []
    notable_gaps = []          # (seconds, prev_ts, cur_ts, device_id) for gaps > 60s
    n_over_60 = n_over_300 = n_over_900 = 0
    cspd_min = cspd_max = None; cspd_sum = 0.0; cspd_n = 0; cspd_max_at = None
    total_km = 0.0

    for dev_id, grp in groupby(rows, key=lambda r: r[0]):
        prev_ts = prev_lat = prev_lon = None
        dev_pts = []
        for (_d, ts, acc, spd, alt, bat, lat, lon) in grp:
            tl_points[_bucket(ts)] += 1
            if acc is None:
                acc_missing += 1
            else:
                acc_min = acc if acc_min is None else min(acc_min, acc)
                acc_max = acc if acc_max is None else max(acc_max, acc)
                acc_sum += acc; acc_n += 1
                if acc <= 20:
                    acc_u20 += 1
                if acc <= 50:
                    acc_u50 += 1
                if acc > 100:
                    acc_o100 += 1
            if spd is None:
                spd_missing += 1
            else:
                spd_min = spd if spd_min is None else min(spd_min, spd)
                spd_max = spd if spd_max is None else max(spd_max, spd)
                spd_sum += spd; spd_n += 1
            if alt is not None:
                alt_min = alt if alt_min is None else min(alt_min, alt)
                alt_max = alt if alt_max is None else max(alt_max, alt)
                alt_sum += alt; alt_n += 1
            if bat is not None:
                bat_min = bat if bat_min is None else min(bat_min, bat)
                bat_max = bat if bat_max is None else max(bat_max, bat)
            dev_pts.append((lat, lon, ts, acc))
            if prev_ts is not None:
                dt = (ts - prev_ts).total_seconds()
                if dt > 0:
                    gaps.append(dt)
                    b = _bucket(prev_ts)
                    if dt > tl_maxgap[b]:
                        tl_maxgap[b] = dt
                    if dt > 60:
                        n_over_60 += 1
                        notable_gaps.append((dt, prev_ts, ts, dev_id))
                    if dt > 300:
                        n_over_300 += 1
                    if dt > 900:
                        n_over_900 += 1
                    cs = (_haversine_km(prev_lat, prev_lon, lat, lon) * 1000.0) / dt
                    cspd_min = cs if cspd_min is None else min(cspd_min, cs)
                    if cspd_max is None or cs > cspd_max:
                        cspd_max = cs; cspd_max_at = ts
                    cspd_sum += cs; cspd_n += 1
            prev_ts, prev_lat, prev_lon = ts, lat, lon
        for _cdt, km in _gated_distance_segments(dev_pts):
            total_km += km

    gaps.sort()

    def _pct(p):
        return gaps[min(len(gaps) - 1, int(p * len(gaps)))] if gaps else None

    notable_gaps.sort(key=lambda r: -r[0])
    span_s = (ts_last - ts_first).total_seconds() if ts_first and ts_last else 0

    # Per-bucket coverage: actual points ÷ points expected at the typical cadence (the
    # median gap). Bounded to [0,1], so the timeline reads the same at any zoom level and
    # a single multi-day outlier gap can't crush the rest of the chart. 1.0 = tracked as
    # expected, 0 = no data in that slice.
    interval_s = max(_pct(0.5) or 0.0, 1.0)
    expected = max(tl_bucket / interval_s, 1.0) if tl_bucket > 0 else 1.0
    tl_coverage = [round(min(1.0, p / expected), 3) for p in tl_points]

    return {
        "count": total,
        "span": {"start": ts_first.isoformat(), "end": ts_last.isoformat(),
                 "seconds": span_s, "human": _fmt_duration(span_s)},
        "points_per_hour": round(total / (span_s / 3600.0), 1) if span_s > 0 else None,
        "distance_km": round(total_km, 2),
        "timeline": {
            "buckets": _DIAG_TIMELINE_BUCKETS,
            "bucket_seconds": round(tl_bucket, 1),
            "start": tl_start.isoformat() if tl_start else None,
            "end": tl_end.isoformat() if tl_end else None,
            "interval_s": round(interval_s, 1),
            "max_gap": [round(x) for x in tl_maxgap],
            "points": tl_points,
            "coverage": tl_coverage,
        },
        "gaps": {
            "min_s": gaps[0] if gaps else None,
            "max_s": gaps[-1] if gaps else None,
            "avg_s": round(sum(gaps) / len(gaps), 1) if gaps else None,
            "median_s": _pct(0.5),
            "p90_s": _pct(0.9),
            "over_60s": n_over_60, "over_300s": n_over_300, "over_900s": n_over_900,
            "top": [{"seconds": round(s), "human": _fmt_duration(s),
                     "start": a.isoformat(), "end": b.isoformat(),
                     "device": dev_names.get(d, str(d))} for (s, a, b, d) in notable_gaps[:5]],
        },
        "accuracy": {
            "min": round(acc_min, 1) if acc_min is not None else None,
            "max": round(acc_max, 1) if acc_max is not None else None,
            "avg": round(acc_sum / acc_n, 1) if acc_n else None,
            "missing": acc_missing,
            "under_20": acc_u20, "under_50": acc_u50, "over_100": acc_o100,
        },
        "speed": {
            "min_ms": round(spd_min, 3) if spd_min is not None else None,
            "max_ms": round(spd_max, 3) if spd_max is not None else None,
            "avg_ms": round(spd_sum / spd_n, 3) if spd_n else None,
            "missing": spd_missing,
        },
        "speed_between": {
            "min_ms": round(cspd_min, 3) if cspd_min is not None else None,
            "max_ms": round(cspd_max, 3) if cspd_max is not None else None,
            "avg_ms": round(cspd_sum / cspd_n, 3) if cspd_n else None,
            "max_at": cspd_max_at.isoformat() if cspd_max_at else None,
            "samples": cspd_n,
        },
        "altitude": {
            "min": round(alt_min, 1) if alt_min is not None else None,
            "max": round(alt_max, 1) if alt_max is not None else None,
            "avg": round(alt_sum / alt_n, 1) if alt_n else None,
            "missing": total - alt_n,
        },
        "battery": {
            "min": round(bat_min) if bat_min is not None else None,
            "max": round(bat_max) if bat_max is not None else None,
        },
    }


@login_required
def diagnostics_view(request):
    """Settings → Diagnostics page: inspect tracking health for a device + time range."""
    devices = Device.objects.filter(user=request.user)
    return render(request, 'tracker/diagnostics.html',
                  {'devices': devices, 'has_postgis': HAS_POSTGIS})


@login_required
def location_diagnostics_api(request):
    """Stats over the user's points for the chosen device + time range (see
    `_compute_location_diagnostics`). Mirrors `distance_api`'s filter parsing."""
    device_id = request.GET.get("device_id") or ""
    all_time = request.GET.get("all")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)

    qs = Location.objects.filter(device__user=request.user)
    rng = {}
    win_start = win_end = None   # requested window for the timeline (None for all-time)
    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            qs = qs.filter(timestamp__gte=start, timestamp__lte=end)
            rng = {"start": start.isoformat(), "end": end.isoformat()}
            win_start, win_end = start, end
        except (ValueError, TypeError):
            pass
    elif not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        now = timezone.now()
        since = now - timedelta(hours=hours)
        qs = qs.filter(timestamp__gte=since)
        rng = {"hours": hours}
        win_start, win_end = since, now
    else:
        rng = {"all": True}

    if device_id:
        qs = qs.filter(device__device_id=device_id)

    dev_names = {d.id: (d.name or d.device_id) for d in Device.objects.filter(user=request.user)}
    result = _compute_location_diagnostics(qs, dev_names, window_start=win_start, window_end=win_end)
    result["range"] = rng
    result["device_id"] = device_id or "all"
    return JsonResponse(result)


@login_required
def location_diagnostics_detail_api(request):
    """Drill-down for one timeline bar: point counts binned within [start, end].

    Bins are per-minute by default and only coarsen (to whole-minute multiples) once a
    window is wide enough that per-minute would blow past ``_DETAIL_MAX_BINS`` — so the
    line graph stays light for a multi-day bar but is literally points-per-minute for the
    common short bars. Also returns per-bin average accuracy for context.
    """
    start_s = request.GET.get("start")
    end_s = request.GET.get("end")
    device_id = request.GET.get("device_id") or ""
    try:
        start = datetime.fromisoformat(start_s)
        end = datetime.fromisoformat(end_s)
    except (ValueError, TypeError):
        return JsonResponse({"error": "bad_range"}, status=400)
    if timezone.is_naive(start):
        start = aware_local(start)
    if timezone.is_naive(end):
        end = aware_local(end, end_of_day=True)
    if end <= start:
        return JsonResponse({"error": "bad_range"}, status=400)

    span_s = (end - start).total_seconds()
    bin_s = 60
    if span_s / bin_s > _DETAIL_MAX_BINS:
        bin_s = int(math.ceil(span_s / _DETAIL_MAX_BINS / 60.0)) * 60
    nbins = int(math.ceil(span_s / bin_s))
    counts = [0] * nbins
    acc_sum = [0.0] * nbins
    acc_n = [0] * nbins

    qs = Location.objects.filter(device__user=request.user,
                                 timestamp__gte=start, timestamp__lte=end)
    if device_id:
        qs = qs.filter(device__device_id=device_id)
    start_epoch = start.timestamp()
    for ts, acc in qs.order_by('timestamp').values_list('timestamp', 'accuracy').iterator():
        b = int((ts.timestamp() - start_epoch) / bin_s)
        if b < 0 or b >= nbins:
            continue
        counts[b] += 1
        if acc is not None:
            acc_sum[b] += acc
            acc_n[b] += 1
    avg_acc = [round(acc_sum[i] / acc_n[i], 1) if acc_n[i] else None for i in range(nbins)]

    return JsonResponse({
        "start": start.isoformat(),
        "end": end.isoformat(),
        "bin_seconds": bin_s,
        "bins": counts,
        "avg_accuracy": avg_acc,
        "total": sum(counts),
    })


# ── Quality flag scanning ────────────────────────────────────────────────────

_FLAG_BAD_ACCURACY_M = 200.0   # fixes worse than this get flagged
_FLAG_MAX_SPEED_MPS  = 200.0   # ~720 km/h, computed between consecutive stored points
_FLAG_MAX_ALT_JUMP_M = 500.0   # altitude change in < 5 min triggers a flag

# Isolated-spike detection. The absolute speed bar above is ~720 km/h, so the outlier that
# actually happens — a stationary phone emitting one fix a couple of km away — sails under it
# at ~66 m/s, and lowering the bar far enough to catch it would flag every motorway drive and
# every flight. What separates a glitch from fast travel is that the track *comes back*: the
# point before and the point after are near each other, and only the middle one is far away.
_FLAG_SPIKE_SPEED_MPS = 15.0   # ~54 km/h implied, required both into and out of the point
_FLAG_SPIKE_MIN_M     = 200.0  # ...over at least this much displacement (ignore GPS jitter)
_FLAG_SPIKE_RETURN_M  = 200.0  # ...with the two neighbours this close to each other

# Stationary-drift detection. Some GPS chips, indoors, emit a wandering position *and* a
# garbage Doppler velocity while the device is parked — 34-48 mph reported from a phone that
# never left the house. DriftAnchor on the device can't suppress it (it assumes a stationary
# phone reports ~0 Doppler, and this chip reports the opposite), and `_is_spike` can't catch
# it either — the point isn't far from its neighbours, it's clustered *with* them. The tell is
# that the reported speed is far more than the tiny distance actually covered can support.
_FLAG_JITTER_SPEED_MPS = 8.0     # only bother when the reported speed clearly implies travel (~18 mph)
_FLAG_JITTER_MAX_DISP_M = 100.0  # ...while the point stayed within this of BOTH neighbours
_FLAG_JITTER_RATIO      = 0.4    # ...and moved under this fraction of what speed×dt implies


def _is_jitter(prev, cur, nxt):
    """Is `cur` a stationary-drift point — a high reported speed with almost no movement?

    True when the point's own reported speed is fast, yet it sits close to both neighbours and
    covered far less ground on each side than that speed over the elapsed time would require.
    Genuine travel fails it twice over: at any real speed the neighbours are hundreds of metres
    away, and the distance covered matches the speed. The absolute-distance gate is what keeps
    a lone Doppler glitch mid-journey (where the track is still visibly moving through) from
    being flagged — only a point clustered with both neighbours qualifies.
    """
    speed = cur.speed
    if speed is None or speed < _FLAG_JITTER_SPEED_MPS:
        return False
    dt_in  = (cur.timestamp - prev.timestamp).total_seconds()
    dt_out = (nxt.timestamp - cur.timestamp).total_seconds()
    if not (0 < dt_in < 3600 and 0 < dt_out < 3600):
        return False
    d_in  = _haversine_km(prev.latitude, prev.longitude, cur.latitude, cur.longitude) * 1000
    d_out = _haversine_km(cur.latitude, cur.longitude, nxt.latitude, nxt.longitude) * 1000
    if d_in >= _FLAG_JITTER_MAX_DISP_M or d_out >= _FLAG_JITTER_MAX_DISP_M:
        return False
    return (d_in < _FLAG_JITTER_RATIO * speed * dt_in and
            d_out < _FLAG_JITTER_RATIO * speed * dt_out)


def _is_spike(prev, cur, nxt):
    """Is `cur` an isolated out-and-back excursion between its two neighbours?

    True when the track leaves and returns fast (both implied speeds high) over a real
    distance, while `prev` and `nxt` stay close to each other. Genuine fast travel fails the
    last clause — a plane or a motorway keeps going, it does not come back to where it was.
    """
    dt_in  = (cur.timestamp - prev.timestamp).total_seconds()
    dt_out = (nxt.timestamp - cur.timestamp).total_seconds()
    if not (0 < dt_in < 3600 and 0 < dt_out < 3600):
        return False

    d_in  = _haversine_km(prev.latitude, prev.longitude, cur.latitude, cur.longitude) * 1000
    if d_in < _FLAG_SPIKE_MIN_M:
        return False
    d_out = _haversine_km(cur.latitude, cur.longitude, nxt.latitude, nxt.longitude) * 1000
    if d_out < _FLAG_SPIKE_MIN_M:
        return False
    if d_in / dt_in <= _FLAG_SPIKE_SPEED_MPS or d_out / dt_out <= _FLAG_SPIKE_SPEED_MPS:
        return False

    span = _haversine_km(prev.latitude, prev.longitude, nxt.latitude, nxt.longitude) * 1000
    return span < _FLAG_SPIKE_RETURN_M


# Glitch-cluster detection, for hardware trackers (/trackerhw). A NEO-6M at rest
# occasionally reports two to six consecutive fixes a hundred metres or more off,
# then snaps back. `_is_spike` only sees a single-point excursion, and its
# thresholds are set for phones. The signature that separates a glitch from a
# real out-and-back trip is the receiver's own Doppler speed: a real trip moves
# at speed, a glitch teleports while still reporting "stationary".
#
# Scoped to tracker devices: the rule leans on the NEO-6M's Doppler, which a
# phone's fused location does not reliably report.
_CLUSTER_MAX_RUN       = 6       # longest run of points treated as one glitch
_CLUSTER_MAX_SPAN_S    = 900     # anchor-to-return within 15 minutes
_CLUSTER_RETURN_M      = 40.0    # track before and after must agree this closely
_CLUSTER_FAR_M         = 80.0    # each glitch point at least this far out
_CLUSTER_JUMP_MPS      = 2.5     # implied speed of the jump out and back
_CLUSTER_STILL_MPS     = 1.5     # glitch points' own Doppler at or under this


def _cluster_far(a, r, base):
    acc = max(a.accuracy or 0, r.accuracy or 0)
    return base + max(_CLUSTER_FAR_M, 2 * acc)


def _glitch_cluster_at(pts, i):
    """Length of the glitch run starting right after pts[i], or 0."""
    a = pts[i]
    for k in range(1, _CLUSTER_MAX_RUN + 1):
        if i + k + 1 >= len(pts):
            return 0
        run, b = pts[i + 1:i + k + 1], pts[i + k + 1]
        span = (b.timestamp - a.timestamp).total_seconds()
        if span <= 0 or span > _CLUSTER_MAX_SPAN_S:
            return 0
        back = _haversine_km(a.latitude, a.longitude, b.latitude, b.longitude) * 1000
        if back > max(_CLUSTER_RETURN_M, 1.5 * ((a.accuracy or 0) + (b.accuracy or 0))):
            continue
        if not all(_haversine_km(a.latitude, a.longitude, r.latitude, r.longitude) * 1000
                   >= _cluster_far(a, r, back) for r in run):
            continue
        if not all(r.speed is None or r.speed <= _CLUSTER_STILL_MPS for r in run):
            continue
        dt_in = (run[0].timestamp - a.timestamp).total_seconds()
        dt_out = (b.timestamp - run[-1].timestamp).total_seconds()
        if dt_in <= 0 or dt_out <= 0:
            continue
        d_in = _haversine_km(a.latitude, a.longitude, run[0].latitude, run[0].longitude) * 1000
        d_out = _haversine_km(run[-1].latitude, run[-1].longitude, b.latitude, b.longitude) * 1000
        if d_in / dt_in >= _CLUSTER_JUMP_MPS and d_out / dt_out >= _CLUSTER_JUMP_MPS:
            return k
    return 0


def _flag_glitch_clusters(device_ids, window_start=None, window_end=None):
    """Flag glitch clusters on tracker devices; adds the 'cluster' reason to any
    existing ones rather than replacing them. Returns how many points it flagged."""
    if not device_ids:
        return 0
    flagged = 0
    for dev_id in device_ids:
        qs = Location.objects.filter(device_id=dev_id).exclude(flag='ok')
        if window_start is not None:
            qs = qs.filter(timestamp__gte=window_start)
        if window_end is not None:
            qs = qs.filter(timestamp__lte=window_end)
        pts = list(qs.order_by('timestamp').only(
            'id', 'latitude', 'longitude', 'timestamp', 'speed', 'accuracy', 'flag', 'flag_reason'))
        updates = []
        i = 0
        while i < len(pts):
            k = _glitch_cluster_at(pts, i)
            if k:
                for r in pts[i + 1:i + k + 1]:
                    reasons = [x for x in (r.flag_reason or '').split(',') if x]
                    if 'cluster' not in reasons:
                        reasons.append('cluster')
                        r.flag, r.flag_reason = 'suspect', ','.join(reasons)
                        updates.append(r)
                i += k + 1
            else:
                i += 1
        if updates:
            Location.objects.bulk_update(updates, ['flag', 'flag_reason'], batch_size=500)
            flagged += len(updates)
    return flagged


def _flag_suspicious_locations(user, window_start=None, window_end=None):
    """Scan a user's locations (skipping user-accepted 'ok' ones) and mark any
    with bad accuracy, impossible speed between consecutive points, or extreme altitude
    jumps as 'suspect'. Returns the number of newly flagged points.

    When window_start/window_end are given, only points in that range are scanned
    (and only their existing 'suspect' flags are reset), leaving flags outside the
    window untouched."""
    qs = Location.objects.filter(device__user=user).exclude(flag='ok')
    if window_start is not None:
        qs = qs.filter(timestamp__gte=window_start)
    if window_end is not None:
        qs = qs.filter(timestamp__lte=window_end)
    qs.filter(flag='suspect').update(flag='', flag_reason='')

    to_update = []
    flagged_total = 0

    def flush():
        """Write the pending batch. Called as we go, not once at the end."""
        nonlocal flagged_total
        if to_update:
            Location.objects.bulk_update(
                [Location(id=r.id, flag=r.flag, flag_reason=r.flag_reason) for r in to_update],
                ['flag', 'flag_reason'],
            )
            flagged_total += len(to_update)
            to_update.clear()

    def finalize(loc):
        """Commit whatever reasons accumulated on `loc` once it can gain no more."""
        if loc is not None and loc._reasons:
            loc.flag        = 'suspect'
            loc.flag_reason = ','.join(loc._reasons)
            to_update.append(loc)
            if len(to_update) >= 500:
                flush()

    # Sliding window of three consecutive same-device points. The spike rule needs the point
    # *after* the candidate as well as the one before, so a point is only final once its
    # successor has been read — but the stream still has to stay a stream, since a user's
    # whole history does not fit in memory.
    #
    # It genuinely has to be .iterator(): without it Django materialises the
    # entire result set into the queryset cache and builds a model object per
    # row, which is the opposite of what the comment above promises and what
    # this scan does nightly for every user. select_related('device') was dead
    # weight too — only loc.device_id is ever read, and that is on Location
    # already — so this uses .values() and a lightweight row object instead.
    p0 = p1 = None

    class _Row:
        """Just enough of a Location for the rules below, minus the ORM machinery."""
        __slots__ = ('id', 'device_id', 'accuracy', 'altitude', 'speed',
                     'latitude', 'longitude', 'timestamp', 'flag',
                     'flag_reason', '_reasons')

        def __init__(self, d):
            for k, v in d.items():
                setattr(self, k, v)
            self._reasons = []

    for loc in (
        _Row(d) for d in
        qs
        .order_by('device_id', 'timestamp')
        .values('id', 'device_id', 'accuracy', 'altitude', 'speed',
                'latitude', 'longitude', 'timestamp', 'flag')
        .iterator(chunk_size=5000)
    ):
        if loc.accuracy is not None and loc.accuracy > _FLAG_BAD_ACCURACY_M:
            loc._reasons.append('accuracy')

        same_as_prev = p1 is not None and p1.device_id == loc.device_id
        if same_as_prev:
            dt = (loc.timestamp - p1.timestamp).total_seconds()
            if 0 < dt < 3600:
                dist_m = _haversine_km(p1.latitude, p1.longitude,
                                       loc.latitude, loc.longitude) * 1000
                if dist_m / dt > _FLAG_MAX_SPEED_MPS:
                    loc._reasons.append('speed')
                if (loc.altitude is not None and p1.altitude is not None
                        and abs(loc.altitude - p1.altitude) > _FLAG_MAX_ALT_JUMP_M
                        and dt < 300):
                    loc._reasons.append('altitude')
            # p1 now has both neighbours, so the checks that need a point on each side can
            # run and p1 can be closed out.
            if p0 is not None and p0.device_id == p1.device_id:
                if _is_spike(p0, p1, loc):
                    p1._reasons.append('spike')
                if _is_jitter(p0, p1, loc):
                    p1._reasons.append('jitter')

        finalize(p1)
        p0, p1 = p1, loc

    finalize(p1)
    flush()

    # The reset above wiped any 'cluster' flags in the window too, so restore
    # them for hardware trackers.
    tracker_devices = list(HardwareTracker.objects.filter(user=user).values_list('device_id', flat=True))
    flagged_total += _flag_glitch_clusters(tracker_devices, window_start, window_end)

    return flagged_total


@login_required
@require_http_methods(["POST"])
def flag_scan_api(request):
    """Run the suspicious-point scan for the current user, optionally scoped to a
    time window (?start_date & ?end_date, or ?hours=N, or ?all=1 for everything).
    Mirrors `location_diagnostics_api`'s filter parsing. Returns the count."""
    all_time = request.GET.get("all")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)
    win_start = win_end = None
    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            win_start, win_end = start, end
        except (ValueError, TypeError):
            pass
    elif not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        win_start = timezone.now() - timedelta(hours=hours)

    count = _flag_suspicious_locations(request.user, window_start=win_start, window_end=win_end)
    return JsonResponse({'status': 'ok', 'flagged': count})


@login_required
def flagged_locations_api(request):
    """Suspect locations for a given day (or week), with prev/next navigation.
    ?date=YYYY-MM-DD  — defaults to today
    ?group=day|week   — defaults to day
    Returns both the flagged-only list and a minimal all-points list for the map."""
    from datetime import timedelta as _td, datetime as _dt

    group    = request.GET.get('group', 'day')
    date_str = request.GET.get('date', '')
    try:
        current = _dt.strptime(date_str, '%Y-%m-%d').date() if date_str else timezone.localdate()
    except ValueError:
        current = timezone.localdate()

    if group == 'week':
        start_d = current - _td(days=current.weekday())
        end_d   = start_d + _td(days=7)
        label   = f"Week of {start_d.strftime('%b %-d')}"
    else:
        start_d = current
        end_d   = current + _td(days=1)
        label   = current.strftime('%b %-d, %Y')

    # The user's local day (the middleware activated their zone), the same
    # boundary .dates() below draws the prev/next days with.
    t0 = timezone.make_aware(_dt.combine(start_d, _dt.min.time()))
    t1 = timezone.make_aware(_dt.combine(end_d,   _dt.min.time()))
    qs = Location.objects.filter(device__user=request.user, timestamp__gte=t0, timestamp__lt=t1)

    flagged_rows = list(
        qs.filter(flag='suspect').order_by('timestamp').values(
            'id', 'latitude', 'longitude', 'timestamp',
            'accuracy', 'speed', 'altitude', 'flag_reason',
            'city', 'state', 'country',
            'device__device_id', 'device__name',
        )
    )
    all_rows = list(qs.order_by('timestamp').values('id', 'latitude', 'longitude', 'flag'))

    # Find surrounding days that have flagged points for prev/next navigation
    flagged_dates = sorted(
        Location.objects.filter(device__user=request.user, flag='suspect')
                        .dates('timestamp', 'day', order='ASC')
    )
    prev_date = next_date = None
    for d in flagged_dates:
        if d < current:
            prev_date = d
        elif d > current and next_date is None:
            next_date = d

    return JsonResponse({
        'group':      group,
        'date':       current.isoformat(),
        'label':      label,
        'prev_date':  prev_date.isoformat() if prev_date else None,
        'next_date':  next_date.isoformat() if next_date else None,
        'flagged': [{
            'id':          f['id'],
            'lat':         _jf(f['latitude']),
            'lng':         _jf(f['longitude']),
            'timestamp':   f['timestamp'].isoformat(),
            'accuracy':    _jf(f['accuracy']),
            'speed':       _jf(f['speed']),
            'altitude':    _jf(f['altitude']),
            'flag_reason': f['flag_reason'],
            'city':        f['city'],
            'state':       f['state'],
            'country':     f['country'],
            'device':      f['device__name'] or f['device__device_id'],
        } for f in flagged_rows],
        'all_points': [{'id': p['id'], 'lat': _jf(p['latitude']),
                        'lng': _jf(p['longitude']), 'flag': p['flag']}
                       for p in all_rows],
    })


@login_required
@require_http_methods(["POST"])
def accept_flag_api(request, location_id):
    """Mark a flagged location as user-accepted so it won't be re-flagged on future scans."""
    updated = Location.objects.filter(
        id=location_id, device__user=request.user
    ).update(flag='ok', flag_reason='')
    if not updated:
        return JsonResponse({'error': 'Not found'}, status=404)
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok'})


_VISITS_MAX_GAP_CROSS = 3600  # cap only when geocoded place label changes


def _visits_dwell_gap(prev, cur, level):
    """Seconds between two points for visit time attribution.

    prev/cur: (timestamp, city, state, country, country_code, lat, lon).
    Count the full interval when still at the same place; cap at 1 hour when
    the label changes (e.g. travel between towns with sparse pings).

    The cap is wrong for one case it can't distinguish from travel: tracking
    that stopped and resumed in essentially the same spot, where a nearby
    boundary or a shifted geocode puts a different label on the two fixes. The
    hole is time in the earlier place, not a journey out of it, so
    `dwell_utils.bridges_gap` lifts the cap when the two fixes are close enough
    together that nobody went anywhere.
    """
    raw = (cur[0] - prev[0]).total_seconds()
    if raw <= 0:
        return 0
    if level == 'city':
        same = (prev[1], prev[2], prev[3], prev[4]) == (cur[1], cur[2], cur[3], cur[4])
    elif level == 'state':
        same = (prev[2], prev[3]) == (cur[2], cur[3])
    else:
        same = prev[3] == cur[3]
    if same:
        return raw
    if raw > _VISITS_MAX_GAP_CROSS and bridges_gap(
        prev[5], prev[6], cur[5], cur[6], raw, _VISITS_MAX_GAP_CROSS
    ):
        return raw
    return min(raw, _VISITS_MAX_GAP_CROSS)


@login_required
def visits_api(request):
    """Aggregated city/state/country visit statistics.

    Optional ``start_date``/``end_date`` (ISO dates) narrow it to a range, as the
    Stats range picker in the app does; without both it is the all-time view.
    """
    device_id = request.GET.get("device_id")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)
    ranged = bool(start_date and end_date)

    # Default all-time view (no device or range filter) → serve the precomputed snapshot.
    if not device_id and not ranged:
        snap = _get_snapshot_or_kick(request.user)
        if snap:
            return _snapshot_response(snap, 'visits_json')

    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"visits:{request.user.id}:{gen}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    locations = Location.objects.filter(device__user=request.user).exclude(city='')
    if ranged:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            locations = locations.filter(timestamp__gte=start, timestamp__lte=end)
        except (ValueError, TypeError):
            pass
    if device_id:
        locations = locations.filter(device__device_id=device_id)

    result = _compute_visits_from_qs(locations)
    cache.set(cache_key, result, timeout=600)
    return JsonResponse(result)


def _compute_visits_from_qs(locations, dwell=None):
    """Build the cities/states/countries visit payload (counts + dwell time)
    from a prepared, city-excluded Location queryset.

    The three group-bys below are cheap DB aggregates. The dwell walk under them
    is not — it streams every point in the queryset in time order. `dwell` lets a
    caller that has already accumulated those totals per day (the snapshot's
    partials cache) hand them in as ``(time_city, time_state, time_country)``
    tuple-keyed dicts and skip the scan entirely. Left as ``None`` — every live
    call site — the behaviour is exactly what it always was.
    """
    # An imported flight track is somebody's flight path, not time spent on the
    # ground at each fix: it must never count as a visit (flight_points.py).
    locations = exclude_flight_import(locations)
    city_stats = locations.values('city', 'state', 'country', 'country_code').annotate(
        count=Count('id'), first_seen=Min('timestamp'), last_seen=Max('timestamp')
    ).order_by('-count')

    cities = [{
        "city": s['city'], "state": s['state'],
        "country": s['country'], "country_code": s['country_code'],
        "visit_count": s['count'],
        "first_seen": s['first_seen'].isoformat() if s['first_seen'] else None,
        "last_seen": s['last_seen'].isoformat() if s['last_seen'] else None,
    } for s in city_stats]

    country_stats = locations.values('country', 'country_code').annotate(
        location_count=Count('id'),
        city_count=Count('city', distinct=True),
        state_count=Count('state', distinct=True),
    ).order_by('-location_count')

    countries = [{
        "country": s['country'], "country_code": s['country_code'],
        "location_count": s['location_count'],
        "city_count": s['city_count'], "state_count": s['state_count'],
    } for s in country_stats]

    state_stats = locations.values('state', 'country').annotate(
        count=Count('id'), city_count=Count('city', distinct=True)
    ).order_by('-count')

    states = [{
        "state": s['state'], "country": s['country'],
        "location_count": s['count'], "city_count": s['city_count'],
    } for s in state_stats if s['state']]

    # Time spent per city/state/country — attribute each gap to the earlier point's place
    if dwell is not None:
        time_city, time_state, time_country = dwell
    else:
        time_city = defaultdict(float)
        time_state = defaultdict(float)
        time_country = defaultdict(float)

        points = locations.order_by('timestamp').values_list(
            'timestamp', 'city', 'state', 'country', 'country_code', 'latitude', 'longitude',
        )
        prev = None
        for ts, city, state_val, country_val, cc, lat, lon in points.iterator():
            cur = (ts, city, state_val, country_val, cc, lat, lon)
            if prev:
                if prev[1]:
                    gap = _visits_dwell_gap(prev, cur, 'city')
                    if gap > 0:
                        time_city[(prev[1], prev[2], prev[3], prev[4])] += gap
                if prev[2]:
                    gap = _visits_dwell_gap(prev, cur, 'state')
                    if gap > 0:
                        time_state[(prev[2], prev[3])] += gap
                if prev[3]:
                    gap = _visits_dwell_gap(prev, cur, 'country')
                    if gap > 0:
                        time_country[prev[3]] += gap
            prev = cur

    # Attach time_spent to existing result lists
    for c in cities:
        key = (c['city'], c['state'], c['country'], c['country_code'])
        c['time_spent'] = round(time_city.get(key, 0))

    for s in states:
        key = (s['state'], s['country'])
        s['time_spent'] = round(time_state.get(key, 0))

    for c in countries:
        c['time_spent'] = round(time_country.get(c['country'], 0))

    return {"cities": cities, "states": states, "countries": countries}


# ---------------------------------------------------------------------------
# Trips API
# ---------------------------------------------------------------------------

def _is_trip_member(trip, user):
    if trip.device.user == user:
        return True
    return AdventureMember.objects.filter(adventure=trip, user=user).exists()


def _get_trip_for_user(trip_id, user):
    trip = get_object_or_404(Adventure, id=trip_id)
    if not _is_trip_member(trip, user):
        from django.http import Http404
        raise Http404
    return trip


# Story block document (Adventure.body) — the set of block types the editor and
# the public renderer actually know how to draw. Anything else is dropped rather
# than stored: `body` is rendered into the public page's DOM, so an unvalidated
# document is a stored-XSS surface for every visitor, not just its author.
_BODY_BLOCK_TYPES = {
    'heading', 'paragraph', 'divider', 'callout', 'photo_grid',
    'location_card', 'timeline', 'map_embed',
}
_BODY_MAX_BLOCKS = 500
_BODY_MAX_TEXT = 20000
_BODY_MAX_KEYS = 40
_BODY_MAX_LIST = 200


def _clean_body_value(v, depth=0):
    """Coerce one block-content value to something safe to store and re-render.

    Strings are length-capped, containers are size- and depth-capped, and
    anything that is not a JSON scalar/list/dict is dropped. This does not HTML-
    escape — the renderers do that — it bounds what can be stored at all.
    """
    if depth > 4:
        return None
    if isinstance(v, str):
        return v[:_BODY_MAX_TEXT]
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, list):
        out = [_clean_body_value(x, depth + 1) for x in v[:_BODY_MAX_LIST]]
        return [x for x in out if x is not None]
    if isinstance(v, dict):
        out = {}
        for k, val in list(v.items())[:_BODY_MAX_KEYS]:
            if not isinstance(k, str):
                continue
            cleaned = _clean_body_value(val, depth + 1)
            if cleaned is not None:
                out[k[:100]] = cleaned
        return out
    return None


def _clean_body(body):
    """Validate a Story block document against the known block types."""
    blocks = []
    for block in body[:_BODY_MAX_BLOCKS]:
        if not isinstance(block, dict):
            continue
        btype = block.get('type')
        if btype not in _BODY_BLOCK_TYPES:
            continue
        content = _clean_body_value(block.get('content'), depth=1)
        if not isinstance(content, dict):
            content = {}
        _coerce_block_fields(btype, content)
        blocks.append({'type': btype, 'content': content})
    return blocks


def _as_int(v, default=None):
    if isinstance(v, bool):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _coerce_block_fields(btype, content):
    """Force the block fields renderers drop into markup unquoted to their type.

    _clean_body_value bounds what can be stored but keeps any string, and the
    public page and editor interpolate a heading's `level` into a class/attribute
    and a map embed's `height_px` into a style attribute as numbers. A string
    there was stored XSS on the public page and in the owner's editor. Ids are
    coerced too, so a lookup keyed on them can never carry markup either.
    """
    if btype == 'heading':
        level = _as_int(content.get('level'), 2)
        content['level'] = level if level in (1, 2, 3) else 2
    elif btype == 'map_embed':
        h = _as_int(content.get('height_px'), 360)
        content['height_px'] = min(max(h, 120), 1200)
    elif btype == 'location_card':
        content['place_id'] = _as_int(content.get('place_id'))
    elif btype == 'photo_grid':
        ids = content.get('photo_ids')
        content['photo_ids'] = [i for i in (_as_int(x) for x in ids) if i is not None] \
            if isinstance(ids, list) else []


def _body_word_count(body):
    """Count words across all text-bearing blocks in a document body list."""
    words = 0
    for block in body:
        btype = block.get('type')
        content = block.get('content', {})
        if btype in ('heading', 'paragraph', 'callout'):
            words += len(content.get('text', '').split())
    return words


@login_required
def trips_api(request):
    owned_ids = Adventure.objects.filter(device__user=request.user).values_list('id', flat=True)
    member_ids = AdventureMember.objects.filter(user=request.user).values_list('adventure_id', flat=True)
    all_ids = set(list(owned_ids) + list(member_ids))
    # select_related('device__user') and 'creator', not just 'device': the loop
    # reads trip.device.user and trip.creator, which were a query each per trip.
    # member_count is annotated for the same reason — .count() per row.
    trips = (Adventure.objects
             .filter(id__in=all_ids)
             .select_related('device__user', 'creator')
             .annotate(member_count=Count('members', distinct=True))
             .order_by('-start_time'))
    data = []
    for trip in trips:
        # The true point count, cached. It used to be capped at LOCATION_LIMIT to
        # avoid an unbounded COUNT(*) per card on every load, which made every big
        # adventure read "30,000" whatever it held. The count is now exact and
        # kept for a day once the adventure has ended (it cannot change any more),
        # five minutes while it is still running.
        ended = trip.end_time < timezone.now() - timedelta(days=1)
        loc_count = cache.get_or_set(
            f'trip_loccount_v2:{trip.id}:{trip.start_time.timestamp():.0f}:{trip.end_time.timestamp():.0f}',
            lambda: trip.locations.count(), 86400 if ended else 300)
        member_count = trip.member_count
        is_creator = trip.device.user == request.user or (trip.creator == request.user)
        word_count = _body_word_count(trip.body or [])
        read_time_min = max(1, round(word_count / 200)) if word_count else 0
        data.append({
            "id": trip.id,
            "name": trip.name,
            "description": trip.description,
            "subtitle": trip.subtitle,
            "device": trip.device.name or trip.device.device_id,
            "start_time": trip.start_time.isoformat(),
            "end_time": trip.end_time.isoformat(),
            "location_count": loc_count,
            "member_count": member_count,
            "is_public": bool(trip.public_slug),
            "is_creator": is_creator,
            "cover_thumbnail": trip.cover_image_thumbnail.url if trip.cover_image_thumbnail else None,
            "word_count": word_count,
            "read_time_min": read_time_min,
            "preview": _trip_preview(trip, loc_count),
        })
    return JsonResponse({"trips": data})


# Sample size of the route previews; part of the cache key so a change takes effect at once.
_TRIP_PREVIEW_POINTS = 200


def _trip_preview(trip, loc_count):
    """A coarse polyline ([[lat, lng], ...], ~200 points) so the app can draw a
    route preview on each Adventures card without fetching the whole track.
    Sampled by id stride in the database and cached; an ongoing trip's entry
    also rolls over hourly so it keeps growing."""
    if not loc_count:
        return []
    now = timezone.now()
    live = trip.end_time > now - timedelta(days=1)
    key = f'trip_preview:{_TRIP_PREVIEW_POINTS}:{trip.id}:{trip.end_time.timestamp():.0f}:{loc_count}' + (f':{now:%Y%m%d%H}' if live else '')
    cached = cache.get(key)
    if cached is not None:
        return cached
    qs = trip.locations
    # loc_count is the exact size, so a long trip's stride spans the whole route.
    total = loc_count
    n = _TRIP_PREVIEW_POINTS
    stride = max(1, total // n)
    if stride > 1:
        qs = qs.annotate(_stride=F('id') % stride).filter(_stride=0)
    out = [[round(la, 5), round(lo, 5)] for la, lo in qs.values_list('latitude', 'longitude')[:n * 7]]
    if len(out) > n * 2:  # id-stride is only roughly even; thin it to ~n evenly
        step = len(out) / float(n)
        out = [out[int(i * step)] for i in range(n)] + [out[-1]]
    cache.set(key, out, 6 * 3600)
    return out


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def create_trip(request):
    err = _require_api_intent(request)
    if err:
        return err
    # The Android app posts this one as a form (@FormUrlEncoded), the web as
    # JSON. Reading only JSON answered every adventure created on the phone
    # with "Invalid JSON".
    is_form = request.content_type in ('application/x-www-form-urlencoded', 'multipart/form-data')
    if is_form:
        data = request.POST
    else:
        try:
            data = _json_object(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)
    try:
        device_id = json_body.text(data, 'device_id', 100, strip=True)
        name = json_body.text(data, 'name', 200, strip=True) or 'Untitled Adventure'
        description = json_body.text(data, 'description')
    except json_body.BadBody as e:
        return e.response()
    if not device_id:
        return JsonResponse({"error": "device_id required"}, status=400)

    try:
        device = Device.objects.get(user=request.user, device_id=device_id)
    except Device.DoesNotExist:
        return JsonResponse({"error": "Device not found"}, status=404)

    try:
        start_raw = json_body.text(data, 'start_time', 40, strip=True)
        if not start_raw:
            return JsonResponse({"error": "Start date is required"}, status=400)
        start = _iso_dt(start_raw)
        if timezone.is_naive(start):
            start = aware_local(start)

        end_raw = json_body.text(data, 'end_time', 40, strip=True)
        if end_raw:
            end = _iso_dt(end_raw)
            # Date-only: set to end of day
            if len(end_raw) <= 10:
                end = end.replace(hour=23, minute=59, second=59)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
        else:
            # No end date — open-ended adventure, far future so all points are captured
            end = aware_local(datetime(2099, 12, 31, 23, 59, 59))
    except (KeyError, ValueError) as e:
        return JsonResponse({"error": f"Invalid dates: {e}"}, status=400)
    # Android builds up to 1.48 post start = end = "now" for a new adventure,
    # which would end it the moment it began. Only the app sends a form, and
    # nobody means a zero-length adventure: read it as ongoing.
    if is_form and end_raw and abs((end - start).total_seconds()) < 60:
        end = aware_local(datetime(2099, 12, 31, 23, 59, 59))
    if end < start:
        return JsonResponse({"error": "The end date is before the start date."}, status=400)

    trip = Adventure.objects.create(
        device=device,
        creator=request.user,
        name=name,
        description=description,
        start_time=start,
        end_time=end,
    )
    AdventureMember.objects.create(
        adventure=trip, user=request.user, role='creator',
        accepted_at=timezone.now(), share_track=True,
    )

    return JsonResponse({"status": "ok", "trip_id": trip.id})


def _calculate_time_spent(trip_locations, place_lat, place_lng, place_radius_m):
    """Calculate time spent near a place based on location points within radius."""
    nearby_timestamps = []
    for loc in trip_locations:
        dist_km = _haversine_km(loc.latitude, loc.longitude, place_lat, place_lng)
        if dist_km * 1000 <= place_radius_m:
            nearby_timestamps.append(loc.timestamp)

    if len(nearby_timestamps) < 2:
        return len(nearby_timestamps) * 60  # 1 min per single point

    nearby_timestamps.sort()
    total_seconds = 0
    for i in range(1, len(nearby_timestamps)):
        # Place-scoped by the radius filter above, so a hole longer than the 2h
        # cap is still time here as long as it is under the bridge ceiling.
        total_seconds += credit_gap_in_place(
            (nearby_timestamps[i] - nearby_timestamps[i - 1]).total_seconds(), 7200)
    return int(total_seconds)


def _format_duration(seconds):
    """Format seconds into human-readable duration."""
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    remaining_min = minutes % 60
    if hours < 24:
        return f"{hours}h {remaining_min}m" if remaining_min else f"{hours}h"
    days = hours // 24
    remaining_hours = hours % 24
    return f"{days}d {remaining_hours}h" if remaining_hours else f"{days}d"


@login_required
def trip_detail(request, trip_id):
    try:
        return _trip_detail_inner(request, trip_id)
    except (Http404, PermissionDenied):
        raise   # a 404/403, not a server error
    except Exception as exc:
        import traceback
        logger.error("trip_detail error: %s\n%s", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc), "type": type(exc).__name__}, status=500)


def _trip_detail_inner(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    location_qs = trip.locations
    total_count = location_qs.count()
    locations = list(location_qs[:LOCATION_LIMIT])
    locs = [{
        "lat": _jf(l.latitude), "lng": _jf(l.longitude),
        "timestamp": l.timestamp.isoformat(),
        "city": l.city, "country": l.country,
        "speed": _jf(l.speed),
    } for l in locations]
    locs = _with_filled_track(locs, [trip.device_id], trip.start_time, trip.end_time, LOCATION_LIMIT)

    # POIs are located blurbs; surface them as `places` so inline pin refs and
    # location_card blocks (which reference blurb ids) resolve.
    places = []
    for b in trip.blurbs.all():
        if b.latitude is None or b.longitude is None:
            continue
        places.append(_poi_payload(b))

    # Photo store: photos live on blurbs; photo_grid body blocks reference them
    # by id. Expose a flat {id: {url, thumb}} map so the editor can resolve them.
    photos_map = {}
    for b in trip.blurbs.prefetch_related('photos'):
        for p in b.photos.all():
            photos_map[p.id] = _media_payload(p)

    # Planned stops (forward-looking itinerary) — ordered.
    planned_stops = [_planned_stop_payload(s) for s in trip.planned_stops.all()]

    is_creator = trip.device.user == request.user or trip.creator == request.user
    owner_user = trip.device.user
    members = []
    member_locations = {}
    for m in trip.members.select_related('user__profile'):
        members.append({
            "user_id": m.user.id,
            "username": m.user.username,
            "role": m.role,
            "avatar": _get_user_avatar(m.user),
            "pending": not m.is_accepted,
            "share_track": m.share_track,
        })
        if m.user_id != owner_user.id:
            track = _member_track(m, trip.start_time, trip.end_time,
                                  LOCATION_LIMIT, with_speed=True)
            if track:
                member_locations[m.user.username] = track

    return JsonResponse({
        "id": trip.id,
        "name": trip.name,
        "description": trip.description,
        "subtitle": trip.subtitle,
        "body": trip.body or [],
        "cover_image": trip.cover_image.url if trip.cover_image else None,
        "cover_thumbnail": trip.cover_image_thumbnail.url if trip.cover_image_thumbnail else None,
        "device_name": trip.device.name or trip.device.device_id,
        "start_time": trip.start_time.isoformat(),
        "end_time": trip.end_time.isoformat(),
        "locations": locs,
        "total_location_count": total_count,
        "places": places,
        "planned_stops": planned_stops,
        "day_notes": _adventure_day_notes(trip, request.user),
        "categories": [{"slug": s, "label": l} for s, l in ADVENTURE_PLACE_CATEGORIES],
        "photos": photos_map,
        "is_creator": is_creator,
        "is_public": bool(trip.public_slug),
        "public_slug": trip.public_slug,
        # The PIN is stored hashed, so the form gets a placeholder that a
        # save sends back unchanged (see _ADVENTURE_PIN_PLACEHOLDER).
        "access_pin": _ADVENTURE_PIN_PLACEHOLDER if trip.access_pin else '',
        "has_pin": bool(trip.access_pin),
        "invite_token": trip.invite_token,
        "invite_url": request.build_absolute_uri(f"/adventure/join/{trip.invite_token}/") if trip.invite_token else None,
        "members": members,
        "member_locations": member_locations,
    })


@login_required
@csrf_exempt
@require_http_methods(["POST", "DELETE"])
def delete_trip(request, trip_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = get_object_or_404(Adventure, id=trip_id, device__user=request.user)
    trip.delete()
    return JsonResponse({"status": "ok"})


@login_required
@require_http_methods(["POST"])
def update_trip(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = json_body.object_body(request)
        return _apply_trip_update(request, trip, data)
    except json_body.BadBody as e:
        return e.response()


def _apply_trip_update(request, trip, data):
    # The window, the device and the public link/PIN decide whose track is
    # exposed and to whom, so only the owner of the adventure's device may
    # change them. Any member used to be able to: setting start_time to 1970
    # (end_time blank becomes 2099) returned the owner's entire location
    # history through the adventure payload, and switching device_id to their
    # own device made them the owner. A member's save still goes through for
    # the shared fields; the owner-only ones it carries are dropped rather
    # than failing the request, because the settings form sends every field
    # on every save and its date inputs can't round-trip the stored instant.
    is_owner = trip.device.user_id == request.user.id
    ignored = []
    if not is_owner:
        for key in ('start_time', 'end_time', 'device_id', 'public_slug', 'access_pin'):
            if key in data:
                data.pop(key)
                ignored.append(key)
    if 'description' in data:
        trip.description = json_body.text(data, 'description')
    if 'name' in data:
        name = json_body.text(data, 'name', 200).strip()
        if not name:
            return JsonResponse({"error": "An adventure needs a name."}, status=400)
        trip.name = name
    if 'subtitle' in data:
        trip.subtitle = json_body.text(data, 'subtitle', 400)
    if 'start_time' in data and data['start_time']:
        raw = json_body.text(data, 'start_time')
        try:
            start = _iso_dt(raw)
            trip.start_time = aware_local(start) if timezone.is_naive(start) else start
        except (ValueError, TypeError):
            pass
    if 'end_time' in data:
        raw = json_body.text(data, 'end_time', strip=True)
        if raw:
            try:
                end = _iso_dt(raw)
                # Date-only: the whole of that day, as create_trip reads it.
                if len(raw) <= 10:
                    end = end.replace(hour=23, minute=59, second=59)
                trip.end_time = aware_local(end, end_of_day=True) if timezone.is_naive(end) else end
            except (ValueError, TypeError):
                pass
        else:
            trip.end_time = aware_local(datetime(2099, 12, 31, 23, 59, 59))
    # Only when this save moves a date, so an adventure stored inverted before
    # this check can still be renamed.
    dates_moved = ('start_time' in data or 'end_time' in data) and is_owner
    if dates_moved and trip.start_time and trip.end_time and trip.end_time < trip.start_time:
        return JsonResponse({"error": "The end date is before the start date."}, status=400)
    if 'device_id' in data and data['device_id']:
        try:
            device = Device.objects.get(user=request.user, device_id=json_body.text(data, 'device_id'))
            trip.device = device
        except Device.DoesNotExist:
            pass
    if 'public_slug' in data and trip.public_slug is not None:
        new_slug = json_body.text(data, 'public_slug', strip=True).lower()
        new_slug = ''.join(c for c in new_slug if c.isalnum() or c in '-_')[:64]
        if new_slug and new_slug != trip.public_slug:
            if not Adventure.objects.filter(public_slug=new_slug).exclude(id=trip.id).exists():
                trip.public_slug = new_slug
            else:
                return JsonResponse({"error": "That link is already taken"}, status=400)
    if 'access_pin' in data:
        raw_pin = data['access_pin']
        if raw_pin is not None and not isinstance(raw_pin, str):
            return JsonResponse({"error": "access_pin must be a string"}, status=400)
        raw_pin = (raw_pin or '').strip()
        if raw_pin != _ADVENTURE_PIN_PLACEHOLDER:
            _set_adventure_pin(trip, raw_pin[:20])
    trip.save()
    resp = {"status": "ok", "public_slug": trip.public_slug}
    if ignored:
        resp["ignored"] = ignored
    return JsonResponse(resp)


# Hard cap on how many points any single adventure payload will return. Shared
# by the authenticated and public payloads — the public one had no cap at all,
# so an adventure spanning an open-ended date range materialised a whole history
# into memory on an unauthenticated request.
LOCATION_LIMIT = 30000


def _with_filled_track(locs, device_ids, start, end, limit, with_speed=True):
    """An adventure track payload with the gap filler's points merged in.

    ``locs`` are ``{lat, lng, timestamp, ...}`` dicts in time order. Filled
    points take the city and country of the recorded point before them, carry
    ``filled: True`` and keep their estimated speed when the payload has one.
    """
    from . import gapfill_tasks
    rows = gapfill_tasks.filled_rows(device_ids, start, end)
    if not rows:
        return locs
    pts = [dict(p, _t=p["timestamp"]) for p in locs]
    for r in rows:
        p = {"lat": _jf(r["latitude"]), "lng": _jf(r["longitude"]),
             "timestamp": r["timestamp"].isoformat(), "_t": r["timestamp"].isoformat(),
             "filled": True}
        if with_speed:
            p["speed"] = _jf(r["speed"])
        pts.append(p)
    _fill_from_previous(pts, [k for k in ("city", "country") if locs and k in locs[0]], ts="_t")
    for p in pts:
        del p["_t"]
    return pts[:limit]


def _member_track(member, start, end, limit, with_speed=False):
    """One member's own points for an adventure window, or [] if not consented.

    Membership alone is not consent: track_window() returns None until the
    member has accepted the invitation AND opted into sharing a track, and it
    clamps the window so nothing before they accepted is ever exposed. Selects
    only the columns the payload uses rather than building model instances.
    """
    window = member.track_window(start, end)
    if window is None:
        return []
    lo, hi = window
    fields = ['latitude', 'longitude', 'timestamp'] + (['speed'] if with_speed else [])
    rows = (
        Location.objects
        .filter(device__user_id=member.user_id, timestamp__gte=lo, timestamp__lte=hi)
        .order_by('timestamp')
        .values_list(*fields)[:limit]
    )
    if with_speed:
        track = [{"lat": _jf(r[0]), "lng": _jf(r[1]), "timestamp": r[2].isoformat(),
                  "speed": _jf(r[3])} for r in rows]
    else:
        track = [{"lat": _jf(r[0]), "lng": _jf(r[1]), "timestamp": r[2].isoformat()} for r in rows]
    dev_ids = Device.objects.filter(user_id=member.user_id).values_list('id', flat=True)
    return _with_filled_track(track, dev_ids, lo, hi, limit, with_speed)


def _poi_payload(b):
    return {
        "id": b.id,
        "name": b.title or "",
        "latitude": b.latitude,
        "longitude": b.longitude,
        "notes": b.text,
        "rating": b.rating,
        "category": b.category,
    }


# Valid place category slugs (mirror ADVENTURE_PLACE_CATEGORIES in models.py).
_PLACE_CATEGORY_SLUGS = {c[0] for c in ADVENTURE_PLACE_CATEGORIES}


def _clean_rating(val):
    """Coerce an incoming rating to an int 1–5, or None (unrated / cleared)."""
    if val in (None, '', 0, '0'):
        return None
    try:
        r = int(val)
    except (TypeError, ValueError):
        return None
    return r if 1 <= r <= 5 else None


def _clean_category(val):
    """Return a valid category slug, or '' if unknown/blank."""
    v = (val or '').strip()
    return v if v in _PLACE_CATEGORY_SLUGS else ''


# ── Media (photo / video) helpers ──────────────────────────────────────────
_VIDEO_EXTS = ('.mp4', '.webm', '.mov', '.m4v', '.ogv', '.ogg')
_VIDEO_MAX_BYTES = 200 * 1024 * 1024   # videos are big; allow more than photos
_IMAGE_MAX_BYTES = 10 * 1024 * 1024

# Container magic numbers, checked at the offset each format puts them at.
# ISO-BMFF (mp4/mov/m4v) carries 'ftyp' at byte 4; Matroska/WebM and Ogg start
# with theirs. This is a sanity check on the bytes, not a full demux — its job
# is to reject a file that merely *claims* to be a video.
_VIDEO_MAGIC = (
    (4, b'ftyp'),                    # mp4 / m4v / mov
    (0, b'\x1a\x45\xdf\xa3'),      # webm / matroska
    (0, b'OggS'),                    # ogv / ogg
)


def _video_ext(f):
    """The upload's extension when it is a permitted video container, else ''."""
    name = (getattr(f, 'name', '') or '').lower()
    ext = os.path.splitext(name)[1]
    return ext if ext in _VIDEO_EXTS else ''


def _looks_like_video(f):
    """True when the first bytes actually match a permitted video container.

    Never trust f.content_type here: it is the client's own multipart header.
    Taking it as proof let an attacker upload payload.html as a "video/mp4",
    which was then stored under its own name and served back as text/html from
    the app's own origin — stored XSS, delivered via public adventure pages.
    """
    try:
        f.seek(0)
        head = f.read(16)
        f.seek(0)
    except Exception:
        return False
    return any(head[off:off + len(sig)] == sig for off, sig in _VIDEO_MAGIC)


def _media_payload(p):
    """Serialize a photo/video row uniformly for the client (type + urls).

    A video's URL is signed: the Android app hands it to the phone's own
    player, which sends no session, and /media/ would 404 it. Images stay
    plain (the app's image loader authenticates)."""
    if getattr(p, 'media_type', 'image') == 'video' and getattr(p, 'video', None):
        video = signed_media_url(p.video.name)
        return {"id": p.id, "type": "video", "url": video, "video": video,
                "thumb": (p.thumbnail.url if p.thumbnail else None)}
    return {"id": p.id, "type": "image", "url": p.image.url, "video": None,
            "thumb": (p.thumbnail.url if p.thumbnail else p.image.url)}


def _make_media_row(model, order, upload, **fk):
    """Create an image (resized + thumb) or video row from an upload.

    Returns the row, or None if the file is over its size cap."""
    if _video_ext(upload):
        if upload.size > _VIDEO_MAX_BYTES or not _looks_like_video(upload):
            return None
        upload.name = f'{uuid.uuid4().hex}{_video_ext(upload)}'
        return model.objects.create(media_type='video', video=upload, order=order, **fk)
    if upload.size > _IMAGE_MAX_BYTES:
        return None
    full_file, thumb_file = resize_photo(upload)
    return model.objects.create(media_type='image', image=full_file, thumbnail=thumb_file, order=order, **fk)


def _day_note_payload(note, request_user=None):
    """Serialize an AdventureDayNote (Day Log entry) with author + photos + place."""
    place = None
    if note.place_id and note.place:
        b = note.place
        place = {"id": b.id, "name": b.title or "", "rating": b.rating,
                 "category": b.category, "latitude": b.latitude, "longitude": b.longitude}
    return {
        "id": note.id,
        "date": note.date.isoformat(),
        "author_id": note.author_id,
        "author": note.author.username,
        "avatar": _get_user_avatar(note.author),
        "title": note.title,
        "body": note.body,
        "place_id": note.place_id,
        "place": place,
        "is_mine": bool(request_user and request_user.is_authenticated and note.author_id == request_user.id),
        "photos": [_media_payload(p) for p in note.photos.all()],
        "updated_at": note.updated_at.isoformat(),
    }


def _adventure_day_notes(trip, request_user=None):
    """All members' day-log entries for an adventure, ordered by date then time."""
    notes = (trip.day_notes
             # author__profile: _day_note_payload calls _get_user_avatar, which
             # reads author.profile — one query per note without this.
             .select_related('author__profile', 'place')
             .prefetch_related('photos')
             .order_by('date', 'created_at', 'id'))
    return [_day_note_payload(n, request_user) for n in notes]


@login_required
@require_http_methods(["POST"])
def create_trip_place(request, trip_id):
    """Create a POI (a located AdventureBlurb) on an adventure."""
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    lat = data.get('latitude')
    lng = data.get('longitude')
    if lat is None or lng is None:
        return JsonResponse({"error": "latitude and longitude required"}, status=400)

    blurb = AdventureBlurb.objects.create(
        adventure=trip,
        author=request.user,
        title=(data.get('name') or '')[:200],
        text=data.get('notes', ''),
        latitude=float(lat),
        longitude=float(lng),
        rating=_clean_rating(data.get('rating')),
        category=_clean_category(data.get('category')),
    )
    return JsonResponse({"status": "ok", "place": _poi_payload(blurb)})


@login_required
@require_http_methods(["POST"])
def update_trip_place(request, trip_id, place_id):
    """Update a POI (AdventureBlurb identified by place_id)."""
    trip = _get_trip_for_user(trip_id, request.user)
    blurb = get_object_or_404(AdventureBlurb, id=place_id, adventure=trip)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if 'name' in data:
        blurb.title = (data['name'] or '')[:200]
    if 'notes' in data:
        blurb.text = data['notes'] or ''
    try:
        if data.get('latitude') is not None:
            blurb.latitude = json_body.finite_float(data['latitude'], 'latitude', -90, 90)
        if data.get('longitude') is not None:
            blurb.longitude = json_body.finite_float(data['longitude'], 'longitude', -180, 180)
    except json_body.BadBody as e:
        return e.response()
    if 'rating' in data:
        blurb.rating = _clean_rating(data['rating'])
    if 'category' in data:
        blurb.category = _clean_category(data['category'])
    blurb.save()
    return JsonResponse({"status": "ok", "place": _poi_payload(blurb)})


@login_required
@require_http_methods(["POST", "DELETE"])
def delete_trip_place(request, trip_id, place_id):
    trip = _get_trip_for_user(trip_id, request.user)
    blurb = get_object_or_404(AdventureBlurb, id=place_id, adventure=trip)
    blurb.delete()
    return JsonResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Trip Planning API (PlannedStop — forward-looking itinerary)
# ---------------------------------------------------------------------------

def _planned_stop_payload(stop):
    return {
        "id": stop.id,
        "name": stop.name,
        "latitude": _jf(stop.latitude),
        "longitude": _jf(stop.longitude),
        "location_name": stop.location_name,
        "arrival_date": stop.arrival_date.isoformat() if stop.arrival_date else None,
        "nights": stop.nights,
        "transport": stop.transport,
        "notes": stop.notes,
        "accommodation": stop.accommodation,
        "order": stop.order,
    }


def _apply_planned_stop_fields(stop, data):
    """Copy editable fields from a request dict onto a PlannedStop (unsaved)."""
    if 'name' in data:
        stop.name = (data['name'] or '')[:200]
    if 'location_name' in data:
        stop.location_name = (data['location_name'] or '')[:300]
    if 'latitude' in data:
        stop.latitude = _safe_float(data['latitude']) if data['latitude'] is not None else None
    if 'longitude' in data:
        stop.longitude = _safe_float(data['longitude']) if data['longitude'] is not None else None
    if 'arrival_date' in data:
        stop.arrival_date = _parse_date_only(data['arrival_date'])
    if 'nights' in data:
        try:
            stop.nights = max(0, int(data['nights']))
        except (TypeError, ValueError):
            stop.nights = 0
    if 'transport' in data:
        stop.transport = (data['transport'] or '')[:30]
    if 'notes' in data:
        stop.notes = data['notes'] or ''
    if 'accommodation' in data:
        stop.accommodation = (data['accommodation'] or '')[:300]
    if 'order' in data:
        try:
            stop.order = max(0, int(data['order']))
        except (TypeError, ValueError):
            pass


@login_required
@require_http_methods(["GET"])
def trip_plan_list(request, trip_id):
    """List the planned stops (itinerary) for an adventure."""
    trip = _get_trip_for_user(trip_id, request.user)
    stops = [_planned_stop_payload(s) for s in trip.planned_stops.all()]
    return JsonResponse({"planned_stops": stops})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def create_trip_plan_stop(request, trip_id):
    """Create a planned itinerary stop on an adventure."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    name = (data.get('name') or '').strip()
    if not name:
        return JsonResponse({"error": "name required"}, status=400)
    stop = PlannedStop(adventure=trip)
    _apply_planned_stop_fields(stop, data)
    # Default order to the end of the itinerary when the client didn't supply one.
    if 'order' not in data:
        last = trip.planned_stops.order_by('-order').first()
        stop.order = (last.order + 1) if last else 0
    stop.save()
    return JsonResponse({"status": "ok", "stop": _planned_stop_payload(stop)})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def update_trip_plan_stop(request, trip_id, stop_id):
    """Update a planned itinerary stop (also handles reorder via `order`)."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    stop = get_object_or_404(PlannedStop, id=stop_id, adventure=trip)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    _apply_planned_stop_fields(stop, data)
    stop.save()
    return JsonResponse({"status": "ok", "stop": _planned_stop_payload(stop)})


@login_required
@csrf_exempt
@require_http_methods(["POST", "DELETE"])
def delete_trip_plan_stop(request, trip_id, stop_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    stop = get_object_or_404(PlannedStop, id=stop_id, adventure=trip)
    stop.delete()
    return JsonResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Trip invites (open join by link, optional email)
# ---------------------------------------------------------------------------

def _ensure_invite_token(trip):
    """Create the invite token if missing; return it."""
    if not trip.invite_token:
        import secrets as _secrets
        trip.invite_token = _secrets.token_urlsafe(18)[:32]
        trip.save(update_fields=['invite_token'])
    return trip.invite_token


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_invite_api(request, trip_id):
    """Create (or rotate) the invite link. Any member may share it."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    if data.get('rotate'):
        import secrets as _secrets
        trip.invite_token = _secrets.token_urlsafe(18)[:32]
        trip.save(update_fields=['invite_token'])
    else:
        _ensure_invite_token(trip)
    url = request.build_absolute_uri(f"/adventure/join/{trip.invite_token}/")
    return JsonResponse({"status": "ok", "invite_token": trip.invite_token, "invite_url": url})


@login_required
@require_http_methods(["POST"])
def trip_invite_email_api(request, trip_id):
    """Email the invite link to an address (requires SMTP configured)."""
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = _json_object(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    email = (data.get('email') or '').strip()
    if not email or '@' not in email:
        return JsonResponse({"error": "A valid email is required"}, status=400)
    if not email_enabled():
        return JsonResponse({"error": "Email isn't configured on this server — share the link instead."}, status=400)
    # Generous enough never to bother someone inviting a group, tight enough
    # that the instance's SMTP can't be turned into a mailer for arbitrary
    # addresses with attacker-written adventure names in the subject.
    if _rate_limited(request, 'invite_email', 30, 3600,
                     identifier=f'user:{request.user.id}'):
        return JsonResponse({"error": "That's a lot of invites — try again in an hour, or share the link instead."}, status=429)
    if _rate_limited(request, 'invite_email_to', 5, 3600,
                     identifier=email.lower(), include_ip=False):
        return JsonResponse({"error": "This address has already been sent several invites in the last hour."}, status=429)
    _ensure_invite_token(trip)
    url = request.build_absolute_uri(f"/adventure/join/{trip.invite_token}/")
    ok = send_invite_email(email, trip.name, url, request.user.username)
    if not ok:
        return JsonResponse({"error": "Could not send the email — check the server's SMTP settings."}, status=502)
    return JsonResponse({"status": "ok"})


def trip_join_view(request, token):
    """Open-join landing: log in / sign up and be added to the trip."""
    trip = Adventure.objects.filter(invite_token=token).first()
    if not trip:
        return render(request, 'tracker/adventure_join.html', {'invalid': True}, status=404)
    if request.user.is_authenticated:
        member = AdventureMember.objects.filter(adventure=trip, user=request.user).first()
        if member and member.is_accepted:
            return redirect(reverse('tracker:adventure_plan', kwargs={'trip_id': trip.id}))
        # Joining is a deliberate act, and it decides whether this account's own
        # GPS track becomes part of a shared (possibly published) adventure — so
        # it needs a POST from a page that says so, not a bare link visit that a
        # prefetcher or a lured click could trigger.
        if request.method == 'POST':
            member, _ = AdventureMember.objects.get_or_create(
                adventure=trip, user=request.user, defaults={'role': 'member'},
            )
            member.accepted_at = timezone.now()
            member.share_track = str(request.POST.get('share_track', '')).lower() in ('1', 'true', 'on')
            member.save(update_fields=['accepted_at', 'share_track'])
            _log_action(request, 'trip_join',
                        description=f"adventure={trip.id} share_track={member.share_track}")
            url = reverse('tracker:adventure_plan', kwargs={'trip_id': trip.id})
            return redirect(url + '?flash=joined')
        return render(request, 'tracker/adventure_join.html', {
            'trip': trip,
            'confirm': True,
            'next': f"/adventure/join/{token}/",
            'cover': _invite_cover_url(trip),
        })
    # Anonymous: show a small landing with login/signup carrying ?next back here.
    return render(request, 'tracker/adventure_join.html', {
        'trip': trip,
        'next': f"/adventure/join/{token}/",
        'cover': _invite_cover_url(trip),
    })


# ---------------------------------------------------------------------------
# Trip Social API (members, timeline, blurbs, milestones, comments)
# ---------------------------------------------------------------------------

@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_add_member(request, trip_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = get_object_or_404(Adventure, id=trip_id, device__user=request.user)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    try:
        username = json_body.text(data, 'username', 150, strip=True)
    except json_body.BadBody as e:
        return e.response()
    if not username:
        return JsonResponse({"error": "username required"}, status=400)
    from django.contrib.auth.models import User as AuthUser
    try:
        user = AuthUser.objects.get(username=username)
    except AuthUser.DoesNotExist:
        return JsonResponse({"error": "User not found"}, status=404)
    if user == request.user:
        return JsonResponse({"error": "You are already the creator"}, status=400)
    # Creates an INVITATION, not a membership. accepted_at stays NULL until the
    # invitee opens the join link themselves, and _member_track contributes
    # nothing for an unaccepted member — otherwise adding an arbitrary username
    # to an adventure spanning 1970..2099 read out their whole location history.
    member, created = AdventureMember.objects.get_or_create(
        adventure=trip, user=user,
        defaults={'role': 'member', 'accepted_at': None},
    )
    if not created:
        return JsonResponse({"error": "Already a member"}, status=400)
    _log_action(request, 'trip_invite',
                description=f"adventure={trip.id} invited={user.username}")
    return JsonResponse({
        "status": "ok", "user_id": user.id, "username": user.username,
        "pending": True,
    })


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_remove_member(request, trip_id, user_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = get_object_or_404(Adventure, id=trip_id, device__user=request.user)
    from django.contrib.auth.models import User as AuthUser
    user = get_object_or_404(AuthUser, id=user_id)
    AdventureMember.objects.filter(adventure=trip, user=user).exclude(role='creator').delete()
    return JsonResponse({"status": "ok"})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_toggle_public(request, trip_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = get_object_or_404(Adventure, id=trip_id, device__user=request.user)
    if trip.public_slug:
        trip.public_slug = None
    else:
        trip.public_slug = str(uuid.uuid4()).replace('-', '')[:32]
    trip.save()
    return JsonResponse({"status": "ok", "is_public": bool(trip.public_slug), "public_slug": trip.public_slug})


@login_required
def trip_timeline_api(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    page = _int_param(request.GET.get('page'), 1, 1, 10 ** 6)
    per_page = 50
    events = []
    for b in trip.blurbs.select_related('author__profile').prefetch_related('photos', 'comments'):
        events.append({
            'type': 'blurb',
            'id': b.id,
            'author': b.author.username,
            'author_id': b.author.id,
            'avatar': _get_user_avatar(b.author),
            'title': b.title,
            'text': b.text,
            'latitude': b.latitude,
            'longitude': b.longitude,
            'location_name': b.location_name,
            'rating': b.rating,
            'category': b.category,
            'photos': [_media_payload(p) for p in b.photos.all()],
            # len() of the prefetched list, not .count(): .count() on a related
            # manager ignores prefetch_related and issues a fresh COUNT per row,
            # which made the prefetch pure overhead AND cost N queries.
            'comment_count': len(b.comments.all()),
            'created_at': b.created_at.isoformat(),
            'sort_key': b.created_at.isoformat(),
            'can_delete': b.author == request.user or trip.device.user == request.user,
        })
    for m in trip.milestones.select_related('author__profile'):
        events.append({
            'type': 'milestone',
            'id': m.id,
            'author': m.author.username,
            'author_id': m.author.id,
            'title': m.title,
            'description': m.description,
            'emoji': m.emoji,
            'date': m.date.isoformat(),
            'created_at': m.created_at.isoformat(),
            'sort_key': m.date.isoformat(),
            'can_delete': m.author == request.user or trip.device.user == request.user,
        })
    events.sort(key=lambda e: e['sort_key'])
    total = len(events)
    start = (page - 1) * per_page
    events = events[start:start + per_page]
    return JsonResponse({'events': events, 'page': page, 'has_more': start + per_page < total})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_create_blurb(request, trip_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    text = request.POST.get('text', '').strip()
    title = request.POST.get('title', '').strip()
    has_photos = bool(request.FILES.getlist('photos'))
    if not text and not title and not has_photos:
        return JsonResponse({"error": "Title, text, or a photo is required"}, status=400)
    try:
        lat = json_body.finite_float(request.POST.get('latitude'), 'latitude', -90, 90)
        lng = json_body.finite_float(request.POST.get('longitude'), 'longitude', -180, 180)
    except json_body.BadBody as e:
        return e.response()
    blurb = AdventureBlurb.objects.create(
        adventure=trip, author=request.user, title=title[:200], text=text,
        latitude=lat, longitude=lng,
        location_name=request.POST.get('location_name', '')[:300],
        rating=_clean_rating(request.POST.get('rating')),
        category=_clean_category(request.POST.get('category')),
    )
    photos = request.FILES.getlist('photos')
    photo_ids = []
    for i, photo_file in enumerate(photos[:5]):
        p = _make_media_row(AdventureBlurbPhoto, i, photo_file, blurb=blurb)
        if p:
            photo_ids.append(p.id)
    return JsonResponse({"status": "ok", "blurb_id": blurb.id, "photo_ids": photo_ids})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_delete_blurb(request, trip_id, blurb_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    blurb = get_object_or_404(AdventureBlurb, id=blurb_id, adventure=trip)
    if blurb.author != request.user and trip.device.user != request.user:
        return JsonResponse({"error": "Permission denied"}, status=403)
    blurb.delete()
    return JsonResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Day Log — per-member, per-day adventure notes (AdventureDayNote)
# ---------------------------------------------------------------------------

def _parse_iso_date(s):
    """Parse a YYYY-MM-DD string into a date, or None."""
    try:
        return date.fromisoformat((s or '')[:10])
    except (ValueError, TypeError):
        return None


@login_required
def trip_day_notes_list(request, trip_id):
    """All members' day-log entries for an adventure (any member may read)."""
    trip = _get_trip_for_user(trip_id, request.user)
    return JsonResponse({"day_notes": _adventure_day_notes(trip, request.user)})


def _resolve_day_place(trip, place_id):
    """A located blurb on this adventure for `place_id`, or None."""
    if not place_id:
        return None
    return AdventureBlurb.objects.filter(
        id=place_id, adventure=trip, latitude__isnull=False, longitude__isnull=False
    ).first()


def _own_day_note(trip, user, note_id):
    """Fetch a day note that belongs to `user` on `trip`, else 404."""
    return get_object_or_404(AdventureDayNote, id=note_id, adventure=trip, author=user)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_day_note_create(request, trip_id, date_str):
    """Create a new (empty) day-log entry for the requesting member on a date.

    A member may hold several entries per day, so this always makes a new row
    rather than upserting; the editor then edits it by id.
    """
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    d = _parse_iso_date(date_str)
    if not d:
        return JsonResponse({"error": "Invalid date"}, status=400)
    note = AdventureDayNote.objects.create(adventure=trip, author=request.user, date=d)
    return JsonResponse({"status": "ok", "day_note": _day_note_payload(note, request.user)})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_day_note_save(request, trip_id, note_id):
    """Update one of the requesting member's own day-log entries (author-scoped)."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    note = _own_day_note(trip, request.user, note_id)
    try:
        data = _json_object(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if 'title' in data:
        note.title = (data.get('title') or '')[:200]
    if 'body' in data:
        note.body = data.get('body') or ''
    if 'place_id' in data:
        note.place = _resolve_day_place(trip, data.get('place_id'))
    note.save()
    return JsonResponse({"status": "ok", "day_note": _day_note_payload(note, request.user)})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_day_note_photos(request, trip_id, note_id):
    """Attach photos or videos (multipart) to one of the member's own entries. Max 10."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    note = _own_day_note(trip, request.user, note_id)
    existing = note.photos.count()
    room = max(0, 10 - existing)
    photos = request.FILES.getlist('photos')[:room]
    for i, photo_file in enumerate(photos):
        _make_media_row(AdventureDayPhoto, existing + i, photo_file, day_note=note)
    return JsonResponse({"status": "ok", "day_note": _day_note_payload(note, request.user)})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_day_note_photo_delete(request, trip_id, photo_id):
    """Delete one day-note photo (author or adventure owner only)."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    photo = get_object_or_404(AdventureDayPhoto, id=photo_id, day_note__adventure=trip)
    if photo.day_note.author != request.user and trip.device.user != request.user:
        return JsonResponse({"error": "Permission denied"}, status=403)
    photo.delete()
    return JsonResponse({"status": "ok"})


@login_required
@csrf_exempt
@require_http_methods(["POST", "DELETE"])
def trip_day_note_delete(request, trip_id, note_id):
    """Delete one of the requesting member's own day-log entries."""
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    note = _own_day_note(trip, request.user, note_id)
    note.delete()
    return JsonResponse({"status": "ok"})


@login_required
def trip_blurb_comments(request, trip_id, blurb_id):
    trip = _get_trip_for_user(trip_id, request.user)
    blurb = get_object_or_404(AdventureBlurb, id=blurb_id, adventure=trip)
    comments = []
    for c in blurb.comments.select_related('author__profile'):
        comments.append({
            'id': c.id,
            'author': c.author.username if c.author else c.guest_name,
            'author_id': c.author.id if c.author else None,
            'avatar': _get_user_avatar(c.author) if c.author else None,
            'text': c.text,
            'created_at': c.created_at.isoformat(),
            'can_delete': c.author == request.user or trip.device.user == request.user,
        })
    return JsonResponse({'comments': comments})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_create_comment(request, trip_id, blurb_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    blurb = get_object_or_404(AdventureBlurb, id=blurb_id, adventure=trip)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    try:
        text = json_body.text(data, 'text', strip=True)
    except json_body.BadBody as e:
        return e.response()
    if not text:
        return JsonResponse({"error": "Text required"}, status=400)
    comment = AdventureComment.objects.create(blurb=blurb, author=request.user, text=text)
    return JsonResponse({"status": "ok", "comment_id": comment.id})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_delete_comment(request, trip_id, comment_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    comment = get_object_or_404(AdventureComment, id=comment_id, blurb__adventure=trip)
    if comment.author != request.user and trip.device.user != request.user:
        return JsonResponse({"error": "Permission denied"}, status=403)
    comment.delete()
    return JsonResponse({"status": "ok"})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_create_milestone(request, trip_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    try:
        title = json_body.text(data, 'title', 200, strip=True)
        description = json_body.text(data, 'description')
        emoji = json_body.text(data, 'emoji', 10, strip=True) if 'emoji' in data else '🏁'
        date_raw = json_body.text(data, 'date', 40, strip=True)
    except json_body.BadBody as e:
        return e.response()
    if not title:
        return JsonResponse({"error": "Title required"}, status=400)
    try:
        date_val = datetime.fromisoformat(date_raw.replace('Z', '+00:00'))
        if timezone.is_naive(date_val):
            date_val = aware_local(date_val)
    except (ValueError, AttributeError):
        date_val = timezone.now()
    milestone = AdventureMilestone.objects.create(
        adventure=trip, author=request.user,
        title=title,
        description=description,
        emoji=emoji,
        date=date_val,
    )
    return JsonResponse({"status": "ok", "milestone_id": milestone.id})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def trip_delete_milestone(request, trip_id, milestone_id):
    err = _require_api_intent(request)
    if err:
        return err
    trip = _get_trip_for_user(trip_id, request.user)
    milestone = get_object_or_404(AdventureMilestone, id=milestone_id, adventure=trip)
    if milestone.author != request.user and trip.device.user != request.user:
        return JsonResponse({"error": "Permission denied"}, status=403)
    milestone.delete()
    return JsonResponse({"status": "ok"})


@login_required
@require_http_methods(["PATCH", "POST"])
def trip_update_body(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    body = data.get('body')
    if not isinstance(body, list):
        return JsonResponse({"error": "body must be a list"}, status=400)
    body = _clean_body(body)
    if 'name' in data:
        name = str(data['name'] or '')[:200].strip()
        if not name:
            return JsonResponse({"error": "An adventure needs a name."}, status=400)
        trip.name = name
    if 'subtitle' in data:
        trip.subtitle = str(data['subtitle'])[:400]
    trip.body = body
    trip.save(update_fields=['body', 'name', 'subtitle'])
    return JsonResponse({"status": "ok", "word_count": _body_word_count(body)})


@login_required
@require_http_methods(["POST"])
def trip_upload_cover(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    photo_file = request.FILES.get('cover')
    if not photo_file:
        return JsonResponse({"error": "cover file required"}, status=400)
    if photo_file.size > 20 * 1024 * 1024:
        return JsonResponse({"error": "File too large (max 20 MB)"}, status=400)
    full_file, thumb_file = resize_photo(photo_file, max_width=2000, thumb_size=600)
    if trip.cover_image:
        delete_file(trip.cover_image)
    if trip.cover_image_thumbnail:
        delete_file(trip.cover_image_thumbnail)
    trip.cover_image = full_file
    trip.cover_image_thumbnail = thumb_file
    trip.save(update_fields=['cover_image', 'cover_image_thumbnail'])
    return JsonResponse({
        "status": "ok",
        "cover_image": trip.cover_image.url,
        "cover_thumbnail": trip.cover_image_thumbnail.url if trip.cover_image_thumbnail else None,
    })


@login_required
@require_http_methods(["POST"])
def trip_delete_cover(request, trip_id):
    trip = _get_trip_for_user(trip_id, request.user)
    if trip.cover_image:
        delete_file(trip.cover_image)
    if trip.cover_image_thumbnail:
        delete_file(trip.cover_image_thumbnail)
    trip.cover_image = None
    trip.cover_image_thumbnail = None
    trip.save(update_fields=['cover_image', 'cover_image_thumbnail'])
    return JsonResponse({"status": "ok"})


@login_required
@require_http_methods(["POST"])
def trip_update_blurb(request, trip_id, blurb_id):
    trip = _get_trip_for_user(trip_id, request.user)
    blurb = get_object_or_404(AdventureBlurb, id=blurb_id, adventure=trip)
    if blurb.author != request.user and trip.device.user != request.user:
        return JsonResponse({"error": "Permission denied"}, status=403)
    try:
        data = json_body.object_body(request)
        if 'title' in data:
            blurb.title = json_body.text(data, 'title', 200)
        if 'text' in data:
            blurb.text = json_body.text(data, 'text')
        if 'latitude' in data:
            blurb.latitude = json_body.finite_float(data['latitude'], 'latitude', -90, 90)
        if 'longitude' in data:
            blurb.longitude = json_body.finite_float(data['longitude'], 'longitude', -180, 180)
        if 'location_name' in data:
            blurb.location_name = json_body.text(data, 'location_name', 300)
    except json_body.BadBody as e:
        return e.response()
    blurb.save()
    return JsonResponse({"status": "ok"})


@login_required
def trip_visits_api(request, trip_id):
    """Visit stats (cities/states/countries) scoped to this adventure's window.

    Delegates to _compute_visits_from_qs rather than repeating it. This function
    used to hold a character-for-character copy of that helper's body, and the
    copy had drifted: it only built time_city and time_country, so `states` in
    the adventure payload had no time_spent key at all while the same field on
    the Visits page did. It also could not use the snapshot and had no cache.
    """
    trip = _get_trip_for_user(trip_id, request.user)
    locations = Location.objects.filter(
        device=trip.device,
        timestamp__gte=trip.start_time,
        timestamp__lte=trip.end_time,
    ).exclude(city='')
    return JsonResponse(_compute_visits_from_qs(locations))


# ---------------------------------------------------------------------------
# Public Trip API (no auth required)
# ---------------------------------------------------------------------------

# What the adventure payload shows in place of a set PIN. The settings forms
# echo the field back on every save, so update_trip reads this value as "keep
# the current PIN". Bullets, which nobody types as a PIN, within maxlength 20.
_ADVENTURE_PIN_PLACEHOLDER = '\u2022' * 6


def _set_adventure_pin(trip, raw_pin):
    """Store a new public-page PIN (blank removes it), hashed. A new hash also
    changes _adventure_pin_marker, so every browser unlocked with the old PIN
    has to enter the new one."""
    from django.contrib.auth.hashers import make_password
    trip.access_pin = make_password(raw_pin) if raw_pin else ''


def _adventure_pin_marker(trip):
    """What an unlocked session remembers: derived from the stored hash, so a
    PIN change (new salt, new hash) revokes every earlier unlock."""
    return hashlib.sha256(f"advpin:{trip.id}:{trip.access_pin}".encode()).hexdigest()[:24]


def _is_pin_hash(value):
    """Whether a stored/restored access_pin is a make_password hash rather
    than a plain PIN. identify_hasher alone takes the text before the first
    '$' as the algorithm, so a plain PIN spelled like a hasher's name
    ('argon2', 'scrypt') passed as "hashed" and could then never match; the
    full encoded form ('algo$...') has to decode too."""
    if not isinstance(value, str) or '$' not in value:
        return False
    from django.contrib.auth.hashers import identify_hasher
    try:
        identify_hasher(value).decode(value)
    except Exception:
        return False
    return True


def _adventure_pin_matches(trip, submitted):
    from django.contrib.auth.hashers import check_password
    if not _is_pin_hash(trip.access_pin):
        # Not migrated yet (0127 hashes every plain PIN; one spelled like a
        # hasher's name it leaves plain). Compare as bytes: compare_digest on
        # str raises for non-ASCII input.
        return secrets.compare_digest(submitted.encode(), trip.access_pin.encode())
    return check_password(submitted, trip.access_pin)


def _check_public_pin(request, trip):
    """Return True if the request may access this public adventure."""
    if not trip.access_pin:
        return True
    session_key = f'adv_pin_ok_{trip.public_slug}'
    return request.session.get(session_key) == _adventure_pin_marker(trip)


# Wrong-PIN lockout, as for location share links: per IP, and across every IP
# for one adventure so a botnet cannot spread a 4-digit search over addresses.
_ADV_PIN_FAIL_IP = (5, 900)
_ADV_PIN_FAIL_ALL = (30, 3600)


@csrf_exempt
@require_http_methods(["POST"])
def trip_verify_pin(request, slug):
    trip = get_object_or_404(Adventure, public_slug=slug)
    if not trip.access_pin:
        return JsonResponse({"status": "ok"})
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    # Unauthenticated, so throttled per IP on every attempt and locked out on
    # repeated failures per IP and per adventure across all IPs.
    if _rate_limited(request, f'advpin:{slug}', 5, 900):
        return JsonResponse({"error": "Too many attempts. Try again later."}, status=429)
    ip_key = f"advpinfail:{trip.id}:{_client_ip(request)}"
    all_key = f"advpinfail_all:{trip.id}"
    if ((cache.get(ip_key) or 0) >= _ADV_PIN_FAIL_IP[0]
            or (cache.get(all_key) or 0) >= _ADV_PIN_FAIL_ALL[0]):
        return JsonResponse({"error": "Too many wrong PINs. Try again in a while."}, status=429)
    submitted = str(data.get('pin', '')).strip()
    if submitted and _adventure_pin_matches(trip, submitted):
        request.session[f'adv_pin_ok_{slug}'] = _adventure_pin_marker(trip)
        return JsonResponse({"status": "ok"})
    for key, ttl in ((ip_key, _ADV_PIN_FAIL_IP[1]), (all_key, _ADV_PIN_FAIL_ALL[1])):
        try:
            cache.add(key, 0, ttl)
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, ttl)
        except Exception:
            pass
    return JsonResponse({"error": "Incorrect PIN"}, status=403)


def _adventure_public_payload(trip, request_user=None):
    """The read-only public-page payload for an adventure (shared by the public
    slug endpoint and the members-only preview endpoint)."""
    locs = [{
        "lat": _jf(lat), "lng": _jf(lng),
        "timestamp": ts.isoformat(),
        "city": city, "country": country,
    } for lat, lng, ts, city, country in trip.locations.values_list(
        'latitude', 'longitude', 'timestamp', 'city', 'country')[:LOCATION_LIMIT]]
    locs = _with_filled_track(locs, [trip.device_id], trip.start_time, trip.end_time,
                              LOCATION_LIMIT, with_speed=False)
    members = [{"username": m.user.username, "role": m.role, "avatar": _get_user_avatar(m.user)}
               for m in trip.members.select_related('user__profile') if m.is_accepted]
    # Each member's own track over the window, so the public map shows everyone
    # (mirrors _trip_detail_inner). The owner's track is already `locations`.
    owner_user = trip.device.user
    member_locations = {}
    for m in trip.members.select_related('user__profile'):
        if m.user_id == owner_user.id:
            continue
        track = _member_track(m, trip.start_time, trip.end_time, LOCATION_LIMIT)
        if track:
            member_locations[m.user.username] = track
    blurbs = []
    places = []
    for b in trip.blurbs.select_related('author__profile').prefetch_related('photos'):
        blurbs.append({
            "id": b.id,
            "author": b.author.username,
            "title": b.title,
            "text": b.text,
            "latitude": b.latitude,
            "longitude": b.longitude,
            "location_name": b.location_name,
            "rating": b.rating,
            "category": b.category,
            "photos": [_media_payload(p) for p in b.photos.all()],
            "created_at": b.created_at.isoformat(),
        })
        # POIs (located blurbs) resolve inline pin refs / location_card blocks.
        if b.latitude is not None and b.longitude is not None:
            places.append(_poi_payload(b))
    return {
        "id": trip.id,
        "name": trip.name,
        "description": trip.description,
        "subtitle": trip.subtitle,
        "body": trip.body or [],
        "cover_image": trip.cover_image.url if trip.cover_image else None,
        "cover_thumbnail": trip.cover_image_thumbnail.url if trip.cover_image_thumbnail else None,
        "start_time": trip.start_time.isoformat(),
        "end_time": trip.end_time.isoformat(),
        "locations": locs,
        "members": members,
        "member_locations": member_locations,
        "places": places,
        "planned_stops": [_planned_stop_payload(s) for s in trip.planned_stops.all()],
        "blurbs": blurbs,
        "day_notes": _adventure_day_notes(trip, request_user),
    }


@login_required
def trip_public_preview_api(request, trip_id):
    """The public payload for a members-only preview (no publish / PIN needed)."""
    trip = _get_trip_for_user(trip_id, request.user)
    return JsonResponse(_adventure_public_payload(trip, request.user))


def trip_public_detail_api(request, slug):
    trip = get_object_or_404(Adventure, public_slug=slug)
    if not _check_public_pin(request, trip):
        return JsonResponse({"error": "PIN required"}, status=403)
    # Unauthenticated, and it assembles up to LOCATION_LIMIT points per member.
    if _rate_limited(request, 'trip_public', 60, 300):
        return JsonResponse({"error": "Too many requests."}, status=429)
    return JsonResponse(_adventure_public_payload(trip, request.user))


def trip_public_timeline_api(request, slug):
    trip = get_object_or_404(Adventure, public_slug=slug)
    if not _check_public_pin(request, trip):
        return JsonResponse({"error": "PIN required"}, status=403)
    events = []
    for b in trip.blurbs.select_related('author__profile').prefetch_related('photos', 'comments'):
        events.append({
            'type': 'blurb',
            'id': b.id,
            'author': b.author.username,
            'title': b.title,
            'text': b.text,
            'latitude': b.latitude,
            'longitude': b.longitude,
            'location_name': b.location_name,
            'rating': b.rating,
            'category': b.category,
            'photos': [_media_payload(p) for p in b.photos.all()],
            # len() of the prefetched list, not .count(): .count() on a related
            # manager ignores prefetch_related and issues a fresh COUNT per row,
            # which made the prefetch pure overhead AND cost N queries.
            'comment_count': len(b.comments.all()),
            'created_at': b.created_at.isoformat(),
            'sort_key': b.created_at.isoformat(),
        })
    for m in trip.milestones.select_related('author__profile'):
        events.append({
            'type': 'milestone',
            'id': m.id,
            'author': m.author.username,
            'title': m.title,
            'description': m.description,
            'emoji': m.emoji,
            'date': m.date.isoformat(),
            'sort_key': m.date.isoformat(),
        })
    events.sort(key=lambda e: e['sort_key'])
    return JsonResponse({'events': events})


def trip_public_blurb_comments(request, slug, blurb_id):
    trip = get_object_or_404(Adventure, public_slug=slug)
    if not _check_public_pin(request, trip):
        return JsonResponse({"error": "PIN required"}, status=403)
    blurb = get_object_or_404(AdventureBlurb, id=blurb_id, adventure=trip)
    comments = []
    for c in blurb.comments.select_related('author__profile').order_by('created_at'):
        author = c.author.username if c.author else (c.guest_name or 'guest')
        comments.append({
            'id': c.id,
            'author': author,
            'is_guest': c.author is None,
            'text': c.text,
            'created_at': c.created_at.isoformat(),
        })
    return JsonResponse({'comments': comments})


@csrf_exempt
@require_http_methods(["POST"])
def trip_public_create_comment(request, slug, blurb_id):
    trip = get_object_or_404(Adventure, public_slug=slug)
    # Every other public endpoint gates on the PIN; this one did not, so
    # anonymous visitors could post into a PIN-protected adventure.
    if not _check_public_pin(request, trip):
        return JsonResponse({"error": "PIN required"}, status=403)
    if _rate_limited(request, 'advcomment', 20, 900):
        return JsonResponse({"error": "Too many comments. Try again later."}, status=429)
    blurb = get_object_or_404(AdventureBlurb, id=blurb_id, adventure=trip)
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    text = str(data.get('text', '')).strip()[:2000]
    name = str(data.get('guest_name', '')).strip()
    if not text:
        return JsonResponse({"error": "Text required"}, status=400)
    if not name:
        return JsonResponse({"error": "Name required"}, status=400)
    if len(name) > 100:
        return JsonResponse({"error": "Name too long"}, status=400)
    comment = AdventureComment.objects.create(blurb=blurb, author=None, guest_name=name, text=text)
    return JsonResponse({"status": "ok", "comment": {
        'id': comment.id,
        'author': name,
        'is_guest': True,
        'text': text,
        'created_at': comment.created_at.isoformat(),
    }})


def trip_public_view(request, slug):
    trip = get_object_or_404(Adventure, public_slug=slug)
    description = trip.subtitle or trip.description or f'An adventure from {trip.start_time.strftime("%b %d")} to {trip.end_time.strftime("%b %d, %Y")} on Roamly.'
    requires_pin = bool(trip.access_pin) and not _check_public_pin(request, trip)
    return render(request, 'tracker/adventure_public.html', {
        'trip': trip,
        'slug': slug,
        'seo_description': description,
        'seo_canonical': request.build_absolute_uri(),
        'requires_pin': requires_pin,
        'standalone': True,
    })

adventure_public_view = trip_public_view


@login_required
def adventure_preview_view(request, trip_id):
    """Members-only preview of the public page (renders the same template with
    no publish/PIN needed), so an author can see the public style before sharing."""
    trip = _get_trip_for_user(trip_id, request.user)
    description = trip.subtitle or trip.description or ''
    return render(request, 'tracker/adventure_public.html', {
        'trip': trip,
        'slug': trip.public_slug or '',
        'seo_description': description,
        'requires_pin': False,
        'standalone': True,
        'preview': True,
        'preview_trip_id': trip.id,
    })


# ---------------------------------------------------------------------------
# Geocoding API
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def geocode_api(request):
    """Start batch geocoding of all un-geocoded locations."""
    total = Location.objects.filter(device__user=request.user, city='').count()

    if not total:
        return JsonResponse({"status": "nothing_to_geocode", "total": 0})

    job = start_geocoding(request.user.id, total)
    return JsonResponse({
        "status": "started",
        "total": job.total,
        "processed": job.processed,
        "errors": job.errors,
    })


@login_required
def geocode_status(request):
    return JsonResponse(get_geocoding_status(request.user.id))


@login_required
@require_http_methods(["POST"])
def geocode_stop(request):
    """Stop a running geocoding task."""
    if stop_geocoding(request.user.id):
        return JsonResponse({"status": "stopped"})
    return JsonResponse({"status": "no_active_task"})


@login_required
@require_http_methods(["POST"])
def regeocode_start_api(request):
    """Relabel every stored point of this account with the current geocoder."""
    from . import regeocode_tasks
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    return JsonResponse(regeocode_tasks.start(request.user.id, rebuild=bool(body.get('rebuild')),
                                              overwrite_hand=bool(body.get('overwrite_hand'))))


@login_required
def regeocode_status_api(request):
    from . import regeocode_tasks
    return JsonResponse(regeocode_tasks.get_status(request.user.id))


@login_required
@require_http_methods(["POST"])
def regeocode_stop_api(request):
    from . import regeocode_tasks
    return JsonResponse({"stopping": regeocode_tasks.stop(request.user.id)})


# ---------------------------------------------------------------------------
# Export / Import
# ---------------------------------------------------------------------------

class _EchoBuffer:
    """A write-only file-like object that returns what it was handed.

    ``csv.writer`` insists on a file-like target, but a streaming export must
    never let one accumulate — so this returns each formatted line to the
    caller instead of storing it.
    """

    def write(self, value):
        return value


@login_required
def export_csv(request):
    """Stream locations as CSV.

    Deliberately streamed rather than built up in an ``HttpResponse`` body: a
    real history is hundreds of thousands of rows, and materialising every
    ``Location`` model instance plus the whole CSV string before sending the
    first byte was enough to push a gunicorn worker into the OOM killer — the
    request never returned and the tunnel in front of it reported a 502. The
    generator below holds one chunk at a time, and ``values_list`` +
    ``iterator()`` keeps the ORM from instantiating (or caching) models at all.
    """
    rows = (
        Location.objects.filter(device__user=request.user)
        .order_by('timestamp')
        .values_list(
            'device__device_id', 'latitude', 'longitude', 'altitude', 'accuracy',
            'speed', 'battery', 'timestamp', 'city', 'state', 'country', 'country_code',
        )
    )

    def gen():
        # csv.writer needs a file-like object; this one just hands the formatted
        # line straight back so nothing accumulates.
        buf = _EchoBuffer()
        writer = csv.writer(buf)
        yield writer.writerow([
            'device', 'latitude', 'longitude', 'altitude', 'accuracy',
            'speed', 'battery', 'timestamp', 'city', 'state', 'country', 'country_code',
        ])
        chunk = []
        for (device_id, lat, lon, alt, acc, speed, battery,
             ts, city, state, country, cc) in rows.iterator(chunk_size=5000):
            chunk.append(writer.writerow([
                device_id, lat, lon,
                alt if alt is not None else '', acc if acc is not None else '',
                speed if speed is not None else '', battery if battery is not None else '',
                ts.isoformat() if ts else '', city, state, country, cc,
            ]))
            # Yielding per row would push ~400k tiny chunks through gzip and the
            # WSGI server; batching keeps the syscall count sane.
            if len(chunk) >= 2000:
                yield ''.join(chunk)
                chunk = []
        if chunk:
            yield ''.join(chunk)

    response = StreamingHttpResponse(gen(), content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="roamly_export.csv"'
    response['Cache-Control'] = 'no-store'
    response['X-Accel-Buffering'] = 'no'  # let chunks flush past nginx buffering
    return response


@login_required
def export_gpx(request):
    """Stream locations as GPX 1.1.

    Streamed for the same reason as :func:`export_csv` — the old version built
    one list of every line and then joined it, so a large history was held in
    memory twice over before a single byte was sent.
    """
    rows = (
        Location.objects.filter(device__user=request.user)
        .order_by('timestamp')
        .values_list('latitude', 'longitude', 'altitude', 'timestamp')
    )

    def gen():
        yield (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<gpx version="1.1" creator="Roamly">\n'
            '  <trk>\n'
            '    <name>Roamly Export</name>\n'
            '    <trkseg>\n'
        )
        chunk = []
        for lat, lon, alt, ts in rows.iterator(chunk_size=5000):
            parts = [f'      <trkpt lat="{lat}" lon="{lon}">\n']
            if alt is not None:
                parts.append(f'        <ele>{alt}</ele>\n')
            if ts:
                parts.append(f'        <time>{ts.isoformat()}</time>\n')
            parts.append('      </trkpt>\n')
            chunk.append(''.join(parts))
            if len(chunk) >= 2000:
                yield ''.join(chunk)
                chunk = []
        if chunk:
            yield ''.join(chunk)
        yield '    </trkseg>\n  </trk>\n</gpx>\n'

    response = StreamingHttpResponse(gen(), content_type='application/gpx+xml')
    response['Content-Disposition'] = 'attachment; filename="roamly_export.gpx"'
    response['Cache-Control'] = 'no-store'
    response['X-Accel-Buffering'] = 'no'
    return response


def _write_backup_json(user, f, progress=None):
    """Write backup JSON to a file-like object row-by-row to avoid OOM on large datasets.

    ``progress(stage, done, total)`` is called as each section completes and
    periodically through the (dominant) locations scan, so the browser can show
    a real progress bar instead of an indeterminate spinner.
    """
    encoder = DjangoJSONEncoder()

    def report(stage, done=0, total=0):
        if progress:
            progress(stage, done, total)

    # Counted up front so the caller can weight the locations scan against the
    # small sections and turn elapsed time into a meaningful ETA.
    report('Counting locations')
    loc_total = Location.objects.filter(device__user=user).count()
    # Overlap-hidden points ride in the locations stream (tagged, see below), so
    # they count toward its progress and its `counts` entry.
    hidden_qs = (TrashedLocation.objects.filter(user=user, reason='overlap')
                 .order_by('timestamp'))
    loc_total += hidden_qs.count()

    report('Collecting devices')
    meta = {'version': 33, 'exported_at': timezone.now().isoformat(), 'username': user.username}
    devices = [{'device_id': d.device_id, 'name': d.name}
               for d in Device.objects.filter(user=user)]
    # The single backup builder: the scheduled S3 backup calls this too, so the
    # downloaded file and the automatic S3 backup contain identical data.
    report('Collecting adventures')
    adventures = _build_adventures_data(user)
    # The raw key is deliberately NOT exported. It is a live credential, and the
    # archive is written to disk and copied to S3; restore mints a new one under
    # the same name instead. Hardware tracker keys are left out entirely: a
    # restored copy would belong to no tracker (the tracker re-pairs anyway),
    # and app_api_key could then hand that orphan to the phone.
    api_keys = [
        {'name': k.name, 'is_active': k.is_active, 'created_at': k.created_at}
        for k in APIKey.objects.filter(user=user, hardware_tracker__isnull=True)
    ]
    report('Collecting journals')
    journals = _build_journals_data(user)
    report('Collecting places')
    custom_places = _build_custom_places_data(user)
    report('Collecting health')
    health_workouts = _build_health_workouts_data(user)
    report('Collecting activities')
    activities = _build_activities_data(user)
    report('Collecting family circles')
    family_circles = _build_family_data(user)
    device_overlaps = _build_device_overlaps_data(user)
    flights = _build_flights_data(user)
    edit_batches = _build_edit_batches_data(user)
    trip_blogs = _build_trip_blogs_data(user)
    health_total = HealthSample.objects.filter(user=user).count()
    cell_total = CellSample.objects.filter(user=user).count()

    f.write(b'{"meta":' + encoder.encode(meta).encode() + b',')
    f.write(b'"devices":' + encoder.encode(devices).encode() + b',')
    f.write(b'"adventures":' + encoder.encode(adventures).encode() + b',')
    f.write(b'"api_keys":' + encoder.encode(api_keys).encode() + b',')
    f.write(b'"journals":' + encoder.encode(journals).encode() + b',')
    f.write(b'"custom_places":' + encoder.encode(custom_places).encode() + b',')
    f.write(b'"health_workouts":' + encoder.encode(health_workouts).encode() + b',')
    f.write(b'"activities":' + encoder.encode(activities).encode() + b',')
    f.write(b'"family_circles":' + encoder.encode(family_circles).encode() + b',')
    f.write(b'"device_overlaps":' + encoder.encode(device_overlaps).encode() + b',')
    f.write(b'"flights":' + encoder.encode(flights).encode() + b',')
    f.write(b'"edit_batches":' + encoder.encode(edit_batches).encode() + b',')
    f.write(b'"trip_blogs":' + encoder.encode(trip_blogs).encode() + b',')
    f.write(b'"profile":' + encoder.encode(_build_profile_data(user)).encode() + b',')

    # Recorded activity tracks (v17+), one at a time — a long ride is hundreds
    # of KB, so building them all into one list first is the OOM the
    # locations section already learned to avoid. The blob is the phone's raw
    # recording, base64'd as-is; smoothing is a cache the restore recomputes.
    report('Writing activity tracks')
    f.write(b'"activity_tracks":[')
    track_count = 0
    for client_id, raw, raw_count, complete in (
            ActivityTrack.objects.filter(activity__user=user, raw_count__gt=0)
            .values_list('activity__client_id', 'raw', 'raw_count', 'complete')
            .iterator(chunk_size=20)):
        f.write((b',' if track_count else b'') + encoder.encode({
            'client_id': client_id,
            'raw': base64.b64encode(bytes(raw)).decode('ascii'),
            'raw_count': raw_count,
            'complete': complete,
        }).encode())
        track_count += 1
    f.write(b'],')

    report('Writing locations', 0, loc_total)
    f.write(b'"locations":[')
    first = True
    written = 0
    # Plain values, not model objects: building a Location (and its PostGIS
    # geometry, which is not even exported) per row was costly.
    columns = ('device__device_id', 'latitude', 'longitude', 'altitude', 'accuracy',
               'speed', 'battery', 'timestamp', 'city', 'state', 'country',
               'country_code', 'place_name')

    def point(device_id, latitude, longitude, altitude, accuracy, speed, battery,
              timestamp, city, state, country, country_code, place_name):
        return {
            'device_id': device_id,
            'latitude': _jf(latitude), 'longitude': _jf(longitude),
            'altitude': _jf(altitude), 'accuracy': _jf(accuracy),
            'speed': _jf(speed), 'battery': _jf(battery),
            'timestamp': timestamp,
            'city': city, 'state': state,
            'country': country, 'country_code': country_code,
            'place_name': place_name,
        }

    qs = (Location.objects.filter(device__user=user).order_by('timestamp')
          .values_list(*columns).iterator(chunk_size=5000))
    for row in qs:
        if not first:
            f.write(b',')
        first = False
        f.write(encoder.encode(point(*row)).encode())
        written += 1
        if written % 5000 == 0:
            report('Writing locations', written, loc_total)
    # Points hidden because another device recorded the same track (v18+). They
    # live in TrashedLocation, not Location, but they are user data rather than
    # trash, so they travel here tagged with `hidden: "overlap"` and restore
    # straight back into the hidden table instead of becoming visible again.
    for *row, overlap_id in (hidden_qs.values_list(*columns, 'overlap_id')
                             .iterator(chunk_size=5000)):
        if not first:
            f.write(b',')
        first = False
        f.write(encoder.encode(
            {**point(*row), 'hidden': 'overlap', 'overlap_ref': overlap_id}).encode())
        written += 1
        if written % 5000 == 0:
            report('Writing locations', written, loc_total)
    f.write(b'],')
    # Held aside because `written` is reused as the health-sample counter below.
    counted_locations = written
    report('Writing locations', loc_total, loc_total)

    # Health samples are the only health section large enough to matter, so they
    # stream row-by-row like locations rather than being materialised — a whole
    # history in memory is what OOM-killed the worker before locations streamed.
    report('Writing health', 0, health_total)
    f.write(b'"health_samples":[')
    first = True
    written = 0
    hqs = (HealthSample.objects.filter(user=user).order_by('start_time')
           .values_list('kind', 'value', 'start_time', 'end_time',
                        'zone_offset_seconds', 'source', 'device_id',
                        'external_id', 'last_modified')
           .iterator(chunk_size=5000))
    for kind, value, start_time, end_time, zone, source, device_id, ext_id, last_mod in hqs:
        if not first:
            f.write(b',')
        first = False
        f.write(encoder.encode({
            'kind': kind, 'value': _jf(value),
            'start_time': start_time, 'end_time': end_time,
            'zone_offset_seconds': zone, 'source': source,
            'device_id': device_id, 'external_id': ext_id,
            'last_modified': last_mod,
        }).encode())
        written += 1
        if written % 5000 == 0:
            report('Writing health', written, health_total)
    f.write(b'],')
    counted_health = written
    report('Writing health', health_total, health_total)

    # Streamed row-by-row like locations and health samples rather than going
    # through a list-builder in backup_tasks: with the phone-side gate this is
    # roughly the size of the locations section, and materialising it as Python
    # dicts is exactly the OOM the streaming path exists to prevent.
    report('Writing cell samples', 0, cell_total)
    f.write(b'"cell_samples":[')
    first = True
    written = 0
    cqs = (CellSample.objects.filter(user=user).order_by('timestamp')
           .values_list('device_id', 'client_id', 'timestamp', 'latitude', 'longitude',
                        'accuracy', 'rat', 'role', 'sim_slot', 'carrier', 'mcc', 'mnc',
                        'tac', 'cid', 'pci', 'earfcn', 'band', 'dbm', 'asu', 'level', 'rsrq')
           .iterator(chunk_size=5000))
    for (device_id, client_id, ts, lat, lng, acc, rat, role, sim_slot, carrier,
         mcc, mnc, tac, cid, pci, earfcn, band, dbm, asu, level, rsrq) in cqs:
        if not first:
            f.write(b',')
        first = False
        f.write(encoder.encode({
            'device_id': device_id, 'client_id': client_id, 'timestamp': ts,
            'latitude': _jf(lat), 'longitude': _jf(lng), 'accuracy': _jf(acc),
            'rat': rat, 'role': role, 'sim_slot': sim_slot, 'carrier': carrier,
            'mcc': mcc, 'mnc': mnc, 'tac': tac, 'cid': cid, 'pci': pci,
            'earfcn': earfcn, 'band': band, 'dbm': dbm, 'asu': asu,
            'level': level, 'rsrq': rsrq,
        }).encode())
        written += 1
        if written % 5000 == 0:
            report('Writing cell samples', written, cell_total)
    f.write(b'],')
    # Row counts, written last because they are only known once the streams are
    # done. A truncated download used to restore "successfully" with silently
    # fewer points; restore_backup compares these and says so.
    f.write(b'"counts":' + encoder.encode({
        'locations': counted_locations,
        'health_samples': counted_health,
        'cell_samples': written,
        'devices': len(devices),
        'adventures': len(adventures),
        'journals': len(journals),
        'custom_places': len(custom_places),
        'activities': len(activities),
        'activity_tracks': track_count,
        'family_circles': len(family_circles),
        'device_overlaps': len(device_overlaps),
        'flights': len(flights),
        'edit_batches': len(edit_batches),
        'trip_blogs': len(trip_blogs),
    }).encode() + b'}')
    report('Writing cell samples', cell_total, cell_total)


def _backup_tmp_path(job_id):
    return os.path.join(_backup_tmp_dir(), f'roamly_backup_{job_id}.zip')


# A running export refreshes its job record at least every _EXPORT_BEAT_S (a
# heartbeat thread beside the build, since one step, such as deflating a
# multi-GB backup.json, can go minutes without a progress callback). A record
# not refreshed for _EXPORT_STALE_S belongs to a worker that died (restart,
# OOM kill): its job is failed and its single-flight lock taken over, instead
# of every new start joining a dead job for the lock's full hour.
_EXPORT_BEAT_S = 60
_EXPORT_STALE_S = 300
_EXPORT_DIED_MESSAGE = 'The backup stopped (the server restarted while building it). Start it again.'


def _export_job_dead(job, now=None):
    if not isinstance(job, dict) or job.get('status') != 'running':
        return False
    seen = job.get('updated') or job.get('started') or 0
    return (now or time.time()) - seen > _EXPORT_STALE_S


@login_required
@require_POST
def export_backup_start(request):
    """Start async backup generation, return a job ID to poll.

    Produces a single .zip containing backup.json (all data) plus every media
    file under media/ (adventure covers, blurb/day-note photos & videos,
    journal photos, profile picture) — restore_backup reads both back out of
    it. Built by backup_tasks.build_backup_zip, the same function the S3
    auto-backup uploads from, so the two files are identical by construction.
    """
    job_id = str(uuid.uuid4())
    # One export per user at a time: each is a full copy of the history on
    # disk and a long DB read, and a double click (or a script) started as
    # many as it liked. A second start joins the running job instead.
    lock_key = f'backup_export_lock:{request.user.id}'
    if not cache.add(lock_key, job_id, timeout=3600):
        running = cache.get(lock_key)
        running_key = f'backup_job:{request.user.id}:{running}'
        job = cache.get(running_key) if running else None
        if job and not _export_job_dead(job):
            return JsonResponse({'job_id': running, 'already_running': True})
        if job:
            cache.set(running_key, {'status': 'error', 'message': _EXPORT_DIED_MESSAGE}, timeout=3600)
        cache.set(lock_key, job_id, timeout=3600)
    try:
        from .backup_tasks import sweep_old_backup_files
        sweep_old_backup_files()
    except OSError:
        pass
    tmp_path = _backup_tmp_path(job_id)
    key = f'backup_job:{request.user.id}:{job_id}'
    started = time.time()

    put_lock = threading.Lock()
    last = {}
    done = threading.Event()

    def put(payload):
        # Refreshes the TTL on every update, so a multi-hour backup of a huge
        # history can't have its own job record expire out from under it.
        # 'updated' is what _export_job_dead reads.
        with put_lock:
            last['payload'] = payload
            cache.set(key, dict(payload, updated=time.time()), timeout=3600)

    def heartbeat():
        while not done.wait(_EXPORT_BEAT_S):
            with put_lock:
                payload = last.get('payload')
                if not payload or payload.get('status') != 'running':
                    return
                cache.set(key, dict(payload, updated=time.time()), timeout=3600)

    put({'status': 'running', 'stage': 'Starting', 'pct': 0, 'started': started})

    user = request.user

    def generate():
        threading.Thread(target=heartbeat, daemon=True, name='backup-export-beat').start()
        try:
            def progress(stage, pct, done, total):
                put({'status': 'running', 'stage': stage, 'pct': round(pct, 1),
                     'done': done, 'total': total, 'started': started})

            result = build_backup_zip(user, tmp_path, include_media=True, progress=progress)
            put({'status': 'ready', 'stage': 'Ready', 'pct': 100, 'started': started,
                 'size': result['size'], 'file_count': result['file_count'],
                 'warning': result['warning']})
        except Exception as e:
            logger.error(f'Backup generation failed: {e}')
            put({'status': 'error', 'message': str(e)})
            try:
                os.unlink(tmp_path)   # a partial archive of the whole history
            except OSError:
                pass
        finally:
            done.set()
            if cache.get(lock_key) == job_id:
                cache.delete(lock_key)

    db_thread(generate).start()
    return JsonResponse({'job_id': job_id})


@login_required
def export_backup_status(request, job_id):
    """Poll backup generation progress."""
    job = cache.get(f'backup_job:{request.user.id}:{job_id}')
    if job is None:
        return JsonResponse({'status': 'not_found'}, status=404)
    if not isinstance(job, dict):  # a job started before this deploy
        return JsonResponse({'status': job})
    if _export_job_dead(job):
        job = {'status': 'error', 'message': _EXPORT_DIED_MESSAGE}
        cache.set(f'backup_job:{request.user.id}:{job_id}', job, timeout=3600)
    out = dict(job)
    out.pop('updated', None)
    pct = out.get('pct') or 0
    if out['status'] == 'running' and pct > 1:
        elapsed = time.time() - out.get('started', time.time())
        out['eta'] = max(0, round(elapsed * (100 - pct) / pct))
    out.pop('started', None)
    return JsonResponse(out)


@login_required
def export_backup_download(request, job_id):
    """Download a completed backup zip (backup.json + media/)."""
    job = cache.get(f'backup_job:{request.user.id}:{job_id}')
    status = job.get('status') if isinstance(job, dict) else job
    if status != 'ready':
        return HttpResponse('Backup not ready', status=404)
    tmp_path = _backup_tmp_path(job_id)
    if not os.path.exists(tmp_path):
        return HttpResponse('Backup file not found', status=404)
    filename = f'roamly_backup_{timezone.now().strftime("%Y-%m-%d")}.zip'
    cache.delete(f'backup_job:{request.user.id}:{job_id}')

    # A zip is already a real file on disk, so FileResponse gets a correct
    # Content-Length for free — none of the old gzip-streaming trickery needed.
    response = FileResponse(open(tmp_path, 'rb'), content_type='application/zip',
                             as_attachment=True, filename=filename)
    # Media inside is already compressed and the JSON is already deflated by
    # the zip itself; keep GZipMiddleware from wasting effort re-compressing it.
    response['Content-Encoding'] = 'identity'

    def _cleanup():
        time.sleep(60)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    threading.Thread(target=_cleanup, daemon=True).start()
    return response


_PIN_REF_RE = re.compile(r'\[\^pin:(\d+)\]')


def _remap_story_body_ids(body, blurb_id_map, photo_id_map):
    """Rewrite a restored Story body's blurb/photo id references (inline
    [^pin:ID] footnotes, location_card.place_id, photo_grid.photo_ids) from
    the backup's original ids to the newly-created rows.

    Without this, restoring into a fresh database recreates every blurb and
    photo with new auto-increment ids while the body JSON still carries the
    old ones verbatim — every pin footnote, location card and photo grid then
    points at a row that no longer exists. blurb_id_map/photo_id_map only
    have entries for backups new enough to carry an 'id' per blurb/photo
    (v9+); ids missing from the map are left untouched, same as before.
    """
    if not body:
        return body

    def sub_pin_refs(text):
        return _PIN_REF_RE.sub(
            lambda m: (f'[^pin:{blurb_id_map[int(m.group(1))].id}]'
                       if int(m.group(1)) in blurb_id_map else m.group(0)),
            text,
        )

    for block in body:
        if not isinstance(block, dict):
            continue
        content = block.get('content')
        if not isinstance(content, dict):
            continue
        btype = block.get('type')
        if btype in ('heading', 'paragraph', 'callout') and isinstance(content.get('text'), str):
            content['text'] = sub_pin_refs(content['text'])
        elif btype == 'location_card':
            old_id = content.get('place_id')
            if isinstance(old_id, int) and old_id in blurb_id_map:
                content['place_id'] = blurb_id_map[old_id].id
        elif btype == 'photo_grid':
            photo_ids = content.get('photo_ids')
            if isinstance(photo_ids, list):
                content['photo_ids'] = [
                    photo_id_map[pid].id if isinstance(pid, int) and pid in photo_id_map else pid
                    for pid in photo_ids
                ]
    return body


# Backup archives are attacker-authored input: a "restore" is just a file upload.
# Media entries are therefore filtered on the way out of the zip, not trusted.
_RESTORE_MEDIA_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif',
                       '.mp4', '.webm', '.mov', '.m4v', '.ogv', '.ogg'}
_RESTORE_MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024   # 4 GiB uncompressed, all entries
_RESTORE_MAX_RATIO = 100                            # per-entry compression ratio
_RESTORE_MAX_JSON_BYTES = 2 * 1024 * 1024 * 1024    # 2 GiB of backup.json


def _restore_media_dest(name):
    """Where a `media/...` zip entry may be written, or None to skip it.

    Two checks, each blocking a different attack:

    * **Extension allow-list.** Without it a `media/x.html` entry lands in
      MEDIA_ROOT and comes back as HTML on this origin — the same stored-XSS
      hole as a spoofed video upload, reached through the restore instead.
    * **Zip-slip.** The normalized, resolved path must stay inside MEDIA_ROOT.

    Whether an existing file may be replaced is _RestoreMedia.claim's call: it
    refuses any name another row already references.
    """
    rel = name[len('media/'):]
    if not rel or os.path.splitext(rel)[1].lower() not in _RESTORE_MEDIA_EXTS:
        return None
    norm = os.path.normpath(rel)
    if norm.startswith('..') or os.path.isabs(norm) or os.path.isabs(rel):
        return None
    root = os.path.realpath(settings.MEDIA_ROOT)
    dest = os.path.realpath(os.path.join(root, norm))
    if not (dest == root or dest.startswith(root + os.sep)):
        return None
    return dest


class _RestoreMedia:
    """The media names one restore may put on its rows, and so must extract.

    A name in a backup used to be accepted whenever it had the right folder and
    shape, so a hand-made archive could point its own row at another account's
    file, which a later "remove cover" then deleted. A name is now accepted only
    when this archive carries the file itself, and either nothing is at that
    path yet or what is there belongs to no row (a leftover from an earlier,
    interrupted restore, which this one replaces). Only accepted names are
    extracted: an archive cannot drop files that no restored row points at.

    A data-only zip or a legacy .json carries no files at all; restoring one
    onto a server whose MEDIA_ROOT still holds them (files copied over, or an
    account deleted and restored) used to drop every photo row, with its
    caption, order and Story photo_grid id. A name the archive does not carry
    is therefore also accepted when the file is already on disk and no row
    names it, the same "belongs to no row" rule. A name whose file is in
    neither place is still refused: a row pointing at a missing file shows a
    broken picture, and its free path could later be filled by another
    account's restore (claim accepts any free path).
    """

    def __init__(self, entries=()):
        self.entries = {}
        for zi in entries:
            self.entries.setdefault(zi.filename[len('media/'):], zi)
        self.accepted = {}   # name -> ZipInfo, extracted after the restore
        self.in_place = set()   # names already on disk, nothing to extract

    def claim(self, name):
        if name in self.accepted or name in self.in_place:
            return True
        from .media_cleanup import name_referenced
        zi = self.entries.get(name)
        if zi is None:
            dest = _restore_media_dest('media/' + name)
            if dest is None or not os.path.isfile(dest) or name_referenced(name):
                return False
            self.in_place.add(name)
            return True
        dest = _restore_media_dest(zi.filename)
        if dest is None:
            return False
        if os.path.exists(dest) and name_referenced(name):
            return False
        self.accepted[name] = zi
        return True


def _extract_media_entry(zf, zi, dest):
    """Write one zip entry to ``dest`` all-or-nothing.

    Copied to a temp file in the same folder and renamed into place, so a
    restore that dies mid-file (disk full, corrupt entry, killed worker) never
    leaves a truncated photo at the path its row names.
    """
    folder = os.path.dirname(dest)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.restore-', suffix='.part')
    try:
        with os.fdopen(fd, 'wb') as out, zf.open(zi) as src:
            shutil.copyfileobj(src, out)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# The running restore's _RestoreMedia (None outside a restore: accept nothing).
_restore_media_ctx = contextvars.ContextVar('roamly_restore_media', default=None)


# Characters Django's own storage ever produces in a saved name
# (get_valid_filename keeps word characters, '-', '_' and '.'), plus '/'.
_SAFE_MEDIA_NAME_RE = re.compile(r'^[\w./-]+$')


def _restored_media(model, field_name, name):
    """A file-field value from a backup, or '' when it cannot be trusted.

    Restore assigns these names straight onto ImageField/FileField rows, and
    Django does not validate a name assigned as a string. The backup export
    later opens os.path.join(MEDIA_ROOT, name), and an absolute name or a '..'
    escapes MEDIA_ROOT, so a hand-written backup naming '/proc/self/environ'
    put the server's environment (SECRET_KEY, DATABASE_URL) into the user's
    next export. A name must therefore sit under that field's own upload_to
    folder, with no '..' segment, only storage-safe characters (a quote in a
    name also became script in templates that build onclick handlers from
    photo URLs) and an extension the media restore itself would accept, and
    the archive must carry the file, or the file must already be on disk with
    no row naming it (see _RestoreMedia).
    """
    if not name or not isinstance(name, str) or len(name) > 255:
        return ''
    prefix = model._meta.get_field(field_name).upload_to
    if not name.startswith(prefix) or not _SAFE_MEDIA_NAME_RE.match(name):
        return ''
    if '..' in name.split('/') or '//' in name:
        return ''
    if os.path.splitext(name)[1].lower() not in _RESTORE_MEDIA_EXTS:
        return ''
    media = _restore_media_ctx.get()
    if media is None or not media.claim(name):
        return ''
    return name


# Sections streamed out of a zip backup rather than loaded whole. locations and
# cell_samples scale with tracking history, activity_tracks with recorded hours
# (a long ride is hundreds of KB); everything else scales with what the user
# wrote and is small enough to build normally.
_STREAMED_BACKUP_KEYS = ('locations', 'cell_samples', 'activity_tracks')

# What resize_photo writes for a boarding-pass photo (12 hex chars; Django may
# add a 7-char suffix on a name collision).
_BOARDING_PASS_PATH_RE = re.compile(r'^boarding_passes/[0-9a-f]{12}(_[A-Za-z0-9]{7})?\.jpg$')


def _open_backup_json(zf):
    """Read a zip backup's JSON as (small keys, locations, cell samples, activity tracks).

    The last three are iterators.

    The export was deliberately rewritten to stream row-by-row because holding a
    whole history in memory OOM-killed the worker — but the RESTORE still did
    json.loads() on the entire document, so a 400k-point archive (~45MB of JSON,
    several hundred MB of Python dicts) could not be restored on the same machine
    that produced it. A backup you cannot restore at the size where it matters is
    not a backup.

    Only the [_STREAMED_BACKUP_KEYS] arrays scale with tracking history;
    adventures, journals, health and the rest scale with what the user wrote,
    and are small enough to load normally. So the big arrays are streamed and
    every other key is built the ordinary way (see the comment below for why
    that is not one single pass).

    `cell_samples` has to be in that set for the same reason `locations` is: the
    phone's capture gate keeps it to roughly the size of the locations section,
    so loading it whole would restore exactly the OOM this function exists to
    avoid — on the one path nobody exercises until a real restore.

    Falls back to a plain json.loads when ijson is unavailable, so an instance
    that has not rebuilt yet behaves exactly as before.
    """
    try:
        import ijson
    except ImportError:
        with zf.open('backup.json') as jf:
            data = json.loads(jf.read().decode('utf-8-sig'))
        return (data, data.get('locations', []), data.get('cell_samples', []),
                data.get('activity_tracks', []))

    # NOT ijson.kvitems(jf, ''): it builds each value in full before yielding
    # it, so `locations` would be materialised in RAM and only then discarded by
    # the filter — peak memory identical to the json.loads this replaces, which
    # defeats the whole point. parse() emits raw events and builds nothing, so
    # scanning it for the top-level key names costs constant memory; each small
    # key is then extracted on its own pass. That re-reads the member once per
    # key, but every key except `locations` is tiny and a restore is rare.
    keys = []
    with zf.open('backup.json') as jf:
        for prefix, event, value in ijson.parse(jf):
            if prefix == '' and event == 'map_key':
                keys.append(value)

    data = {}
    for key in keys:
        if key in _STREAMED_BACKUP_KEYS:
            continue
        with zf.open('backup.json') as jf:
            for value in ijson.items(jf, key):
                data[key] = value
                break

    # One handle per stream. ZipFile supports concurrent open() calls on the
    # same member, and restore_backup consumes locations fully before it starts
    # on cell samples, so the two never interleave.
    def _stream(key):
        def gen():
            with zf.open('backup.json') as jf:
                for row in ijson.items(jf, f'{key}.item'):
                    yield row
        return gen()

    return data, _stream('locations'), _stream('cell_samples'), _stream('activity_tracks')

_RESTORE_JOB_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')


class _RestoreProgress:
    """Progress record for a running restore, polled by restore_backup_status.

    The restore itself stays a synchronous request — its response is still what
    carries the result or the error — so this only has to report how far along
    it is. The browser mints the job id and sends it with the upload, which is
    what lets it start polling before the (possibly long) request returns; the
    status view runs in another gthread concurrently. Cache writes are not part
    of the DB transaction, so they are visible mid-restore.

    Each stage owns a [lo, hi) slice of the bar; `tick` maps done/total into it
    and is throttled so a 400k-row restore does not do 400 cache round trips a
    second.
    """
    _MIN_INTERVAL_S = 0.5

    def __init__(self, user_id, job_id):
        self.key = f'restore_job:{user_id}:{job_id}' if job_id else None
        self.started = time.time()
        self._last = 0.0
        self.stage_name, self.lo, self.hi, self.total, self.unit = 'Reading backup', 0.0, 0.0, 0, ''
        self._write(0.0, 0)

    def _write(self, pct, done, status='running'):
        if not self.key:
            return
        try:
            cache.set(self.key, {
                'status': status, 'stage': self.stage_name, 'pct': round(pct, 1),
                'done': done, 'total': self.total, 'unit': self.unit,
                'started': self.started,
            }, 3600)
        except Exception:
            pass  # progress is best-effort; never fail a restore over it

    def stage(self, name, lo, hi, total=0, unit=''):
        self.stage_name, self.lo, self.hi = name, lo, hi
        self.total, self.unit = int(total or 0), unit
        self._last = time.time()
        self._write(lo, 0)

    def tick(self, done):
        now = time.time()
        if now - self._last < self._MIN_INTERVAL_S:
            return
        self._last = now
        frac = min(1.0, done / self.total) if self.total else 0.0
        self._write(self.lo + (self.hi - self.lo) * frac, done)

    def finish(self):
        self.stage_name = 'Done'
        self._write(100.0, self.total, status='done')


def _restore_row_total(expected, data, key):
    """Row count for a streamed section: the export's recorded count, or the
    list length when the section was loaded whole (legacy plain JSON)."""
    n = (expected or {}).get(key)
    if isinstance(n, int) and n >= 0:
        return n
    rows = data.get(key)
    return len(rows) if isinstance(rows, list) else 0


@login_required
def restore_backup_status(request, job_id):
    """Poll a running restore's progress (see _RestoreProgress)."""
    if not _RESTORE_JOB_RE.match(job_id):
        return JsonResponse({'status': 'not_found'}, status=404)
    job = cache.get(f'restore_job:{request.user.id}:{job_id}')
    if not isinstance(job, dict):
        # Normal while the upload is still in flight: the view has not run yet.
        return JsonResponse({'status': 'pending'})
    out = dict(job)
    pct = out.get('pct') or 0
    if out['status'] == 'running' and pct > 1:
        elapsed = time.time() - out.get('started', time.time())
        out['eta'] = max(0, round(elapsed * (100 - pct) / pct))
    out.pop('started', None)
    return JsonResponse(out)


@contextmanager
def _restore_savepoint(counts):
    """One restore row (or one record and its children) in its own savepoint.

    Without it a single rejected row marks the whole restore transaction for
    rollback: every later query fails, and the block then rolls back silently.
    The counts are put back too, so they never include rolled-back rows.
    """
    before = dict(counts)
    try:
        with transaction.atomic():
            yield
    except Exception:
        counts.update(before)
        raise


def _restore_bulk(model, rows, **kwargs):
    """Insert a restore batch; returns how many rows could not be written.

    The batch has one savepoint. Only if it fails is it retried row by row, so
    one bad value does not cost its neighbours.
    """
    try:
        with transaction.atomic():
            model.objects.bulk_create(rows, **kwargs)
        return 0
    except Exception as e:
        logger.warning(f"Backup restore {model.__name__} batch error: {e}")
    failed = 0
    for row in rows:
        row.pk = None
        try:
            with transaction.atomic():
                model.objects.bulk_create([row], **kwargs)
        except Exception:
            failed += 1
    return failed


def _restored_int(value, default, lo=None, hi=None):
    """An int from a backup value, or ``default`` when it is not one."""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        return default
    return n


def _restore_activity_versions(act, versions):
    """Put back an activity's version history (v28+).

    Numbers come from the file, so they can be missing, 0, repeated or not
    numbers at all; any of those broke unique_together(activity, number) and,
    because this ran inside the activity's savepoint, rolled back the activity
    itself. The versions keep their order and are renumbered 1..n, each in its
    own savepoint, with their original creation time.
    """
    if not isinstance(versions, list):
        return
    good = [v for v in versions if isinstance(v, dict) and isinstance(v.get('snapshot'), dict)]
    good.sort(key=lambda v: _restored_int(v.get('number'), 0))
    for number, v in enumerate(good, 1):
        try:
            with transaction.atomic():
                row = ActivityVersion.objects.create(
                    activity=act, number=number,
                    reason='restore' if v.get('reason') == 'restore' else 'edit',
                    snapshot=v['snapshot'])
                _restore_created_at(row, v)
        except Exception as e:
            logger.warning(f"Backup restore activity version error: {e}")


def _restored_choice(model, field_name, value, default):
    """``value`` if it is one of the field's declared choices, else ``default``.

    Backup files are user-supplied: a role such as 'creator' or a kind the
    app has no handling for must not reach the database just because the
    column is a free CharField underneath.
    """
    choices = {c[0] for c in model._meta.get_field(field_name).choices or ()}
    return value if isinstance(value, str) and value in choices else default


def _restored_adventure_pin(value):
    """A backup's adventure PIN as stored: format 29+ carries the hash, older
    formats the plain PIN, which is hashed here."""
    if not value or not isinstance(value, str):
        return ''
    from django.contrib.auth.hashers import make_password
    if _is_pin_hash(value):
        return value[:128]
    return make_password(value.strip()[:20]) if value.strip() else ''


def _restore_created_at(obj, record):
    """Put back a row's original creation time (auto_now_add ignores it on create)."""
    when = _parse_timestamp(record.get('created_at'))
    if when:
        type(obj).objects.filter(pk=obj.pk).update(created_at=when)


def _restore_profile(user, record):
    """Preferences and profile picture (v27+). Never credentials or admin rights."""
    if not isinstance(record, dict):
        return
    profile, _ = UserProfile.objects.get_or_create(user=user)
    for field in PROFILE_BACKUP_FLAGS:
        if field in record:
            setattr(profile, field, bool(record[field]))
    if record.get('distance_unit') in ('', 'kmh', 'mph'):
        profile.distance_unit = record['distance_unit']
    if record.get('road_provider') in ('', 'local', 'mapbox', 'osrm'):
        profile.road_provider = record['road_provider']
    if isinstance(record.get('alert_no_data_hours'), int):
        profile.alert_no_data_hours = min(max(record['alert_no_data_hours'], 1), 24 * 30)
    if isinstance(record.get('health_preferred_source'), str):
        profile.health_preferred_source = record['health_preferred_source'][:128]
    if record.get('appearance'):
        profile.appearance = sanitize_appearance(record['appearance'])
    for field in ('profile_picture', 'profile_picture_thumbnail'):
        name = _restored_media(UserProfile, field, record.get(field))
        if name and not getattr(profile, field):
            getattr(profile, field).name = name
    profile.save()


@login_required
@require_http_methods(["POST"])
def restore_backup(request):
    """Restore user data from a backup file — either the current .zip format
    (backup.json + media/, see export_backup_start) or a legacy plain/gzipped
    .json file from before media was included."""
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({'error': 'No file uploaded'}, status=400)
    err = _reject_oversize_upload(f)
    if err:
        return err

    job_id = request.POST.get('job_id') or ''
    progress = _RestoreProgress(request.user.id,
                                job_id if _RESTORE_JOB_RE.match(job_id) else None)

    zf = None
    media_entries = []
    try:
        header = f.read(4)
        f.seek(0)
        if header in (b'PK\x03\x04', b'PK\x05\x06'):  # zip (incl. empty-archive magic)
            zf = zipfile.ZipFile(f)
            # Both reads below are unbounded decompression, so check the
            # declared sizes first — a ~1 MB zip can otherwise fill the disk or
            # exhaust RAM.
            info = zf.getinfo('backup.json')
            if info.file_size > _RESTORE_MAX_JSON_BYTES:
                return JsonResponse({'error': 'Backup file is too large'}, status=413)
            media_entries = [zi for zi in zf.infolist()
                             if zi.filename.startswith('media/') and not zi.is_dir()]
            if sum(zi.file_size for zi in media_entries) > _RESTORE_MAX_TOTAL_BYTES:
                return JsonResponse({'error': 'Backup media is too large'}, status=413)
            # locations and cell samples stream; everything else loads normally.
            data, locations_iter, cell_iter, tracks_iter = _open_backup_json(zf)
        else:
            raw = f.read()
            # Old downloads were served gzipped over the wire; a client that
            # saved the compressed bytes without inflating them still restores.
            if raw[:2] == b'\x1f\x8b':
                raw = _gunzip_capped(raw, _RESTORE_MAX_JSON_BYTES)
            data = json.loads(raw.decode('utf-8-sig'))
            locations_iter = data.get('locations', [])
            cell_iter = data.get('cell_samples', [])
            tracks_iter = data.get('activity_tracks', [])
    except _InflatedTooLarge:
        return JsonResponse({'error': 'Backup file is too large'}, status=413)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, EOFError,
            zipfile.BadZipFile, KeyError, ValueError) as e:
        return JsonResponse({'error': f'Invalid backup file: {e}'}, status=400)

    meta = data.get('meta', {})
    if 'version' not in meta:
        return JsonResponse({'error': 'Not a valid Roamly backup file (missing meta.version)'}, status=400)

    user = request.user
    # Usernames in a backup that mean "the restoring user": their own, and the
    # name the backup was exported under. Every other name is someone else.
    # A restore never writes a row that acts for another existing account
    # (creator, author, membership, alert): the file is user-supplied, so
    # trusting its names let anyone attribute content to anyone, or enrol
    # them in circles and adventures. Authors map to the restoring user;
    # other people's memberships and alerts are dropped.
    self_names = {user.username}
    if isinstance(meta.get('username'), str) and meta['username']:
        self_names.add(meta['username'])

    def is_self(name):
        return isinstance(name, str) and name in self_names

    counts = {'devices': 0, 'locations': 0, 'trips': 0, 'trip_places': 0,
              'adventures': 0, 'api_keys': 0, 'journals': 0,
              'custom_places': 0, 'media_files': 0,
              'health_samples': 0, 'health_workouts': 0, 'activities': 0,
              'activity_tracks': 0, 'family_circles': 0, 'cell_samples': 0,
              'flights': 0, 'edit_batches': 0, 'trip_blogs': 0}
    errors = 0

    # Split the bar by rough cost: one unit per streamed row, the small
    # user-content sections together as a tenth of that, media a fixed share.
    expected_counts = data.get('counts') or {}
    n_loc = _restore_row_total(expected_counts, data, 'locations')
    n_cell = _restore_row_total(expected_counts, data, 'cell_samples')
    data_end = 75.0 if media_entries else 100.0
    w_other = max(0.1 * (n_loc + n_cell), 1)
    unit_pct = data_end / (n_loc + n_cell + 2 * w_other)
    loc_end = n_loc * unit_pct
    cell_lo = loc_end + w_other * unit_pct
    cell_hi = cell_lo + n_cell * unit_pct

    restore_media = _RestoreMedia(media_entries)
    media_token = _restore_media_ctx.set(restore_media)
    try:
        with transaction.atomic():
            progress.stage('Restoring devices', 0, 0)
            # Restore devices (small count, get_or_create is fine)
            device_map = {}
            all_device_ids = set()
            # Deliberately NOT a pass over locations: that array is a streaming
            # iterator now and can only be consumed once. Every device a location
            # references is listed in `devices` (both builders write it from
            # Device.objects.filter(user=...)), and the loop below creates any
            # device_id seen mid-stream that is somehow missing here.
            for t in data.get('trips', []):
                all_device_ids.add(t.get('device_id', ''))
            for a in data.get('adventures', []):
                all_device_ids.add(a.get('device_id', ''))
            for d in data.get('devices', []):
                all_device_ids.add(d.get('device_id', ''))
            all_device_ids.discard('')

            device_names = {d['device_id']: d.get('name', d['device_id']) for d in data.get('devices', [])}
            for device_id in all_device_ids:
                device, created = Device.objects.get_or_create(
                    user=user, device_id=device_id,
                    defaults={'name': device_names.get(device_id, device_id)}
                )
                device_map[device_id] = device
                if created:
                    counts['devices'] += 1

            # Device overlaps (v18+) before the locations stream, which tags the
            # overlap-hidden points with the `ref` they belong to.
            from .models import DeviceOverlap
            overlap_map = {}
            for ov in data.get('device_overlaps', []):
                try:
                    with _restore_savepoint(counts):
                        da = device_map.get(ov.get('device_a'))
                        db = device_map.get(ov.get('device_b'))
                        if not da or not db or da.id == db.id:
                            continue
                        if da.id > db.id:
                            da, db = db, da
                        hid = device_map.get(ov.get('hidden_device')) if ov.get('hidden_device') else None
                        status = ov.get('status') if ov.get('status') in ('pending', 'hidden', 'dismissed') else 'pending'
                        kind = ov.get('kind') if ov.get('kind') in ('same', 'apart') else 'same'   # pre-v19: 'same'
                        obj, _ = DeviceOverlap.objects.get_or_create(
                            user=user, device_a=da, device_b=db, kind=kind,
                            start_time=_parse_timestamp(ov['start_time']),
                            defaults={
                                'end_time': _parse_timestamp(ov['end_time']),
                                'status': status,
                                'hidden_device': hid,
                                'resolved_at': (_parse_timestamp(ov['resolved_at'])
                                                if ov.get('resolved_at') else None),
                            })
                        overlap_map[ov.get('ref')] = obj
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore device overlap error: {e}")
            # Re-restoring the same archive must not duplicate hidden points;
            # TrashedLocation has no unique constraint to lean on like Location.
            hidden_seen = set(
                TrashedLocation.objects.filter(user=user, reason='overlap')
                .values_list('device_id', 'timestamp', 'latitude', 'longitude'))
            hidden_batch = []
            hidden_total = 0

            # Restore locations using bulk_create with ignore_conflicts
            BATCH_SIZE = 1000
            loc_batch = []
            loc_seen = 0
            progress.stage('Restoring locations', 0, loc_end, n_loc, 'locations')
            # Counted from the table, before and after: bulk_create with
            # ignore_conflicts hands back every object it was given.
            own_locations = Location.objects.filter(device__user=user)
            loc_before = own_locations.count()
            for loc in locations_iter:
                loc_seen += 1
                progress.tick(loc_seen)
                try:
                    device = device_map.get(loc.get('device_id'))
                    if not device:
                        # A device_id that was not in `devices`. Create it rather
                        # than dropping the point — the old code could rely on a
                        # pre-pass over locations to catch these.
                        did = (loc.get('device_id') or '').strip()
                        if not did:
                            errors += 1
                            continue
                        device, created = Device.objects.get_or_create(
                            user=user, device_id=did, defaults={'name': did})
                        device_map[did] = device
                        if created:
                            counts['devices'] += 1
                    ts = _parse_timestamp(loc['timestamp'])
                    if loc.get('hidden') == 'overlap':
                        key = (device.id, ts, float(loc['latitude']), float(loc['longitude']))
                        if key not in hidden_seen:
                            hidden_seen.add(key)
                            hidden_batch.append(TrashedLocation(
                                user=user, device=device, original_id=0,
                                latitude=loc['latitude'], longitude=loc['longitude'],
                                timestamp=ts, altitude=loc.get('altitude'),
                                accuracy=loc.get('accuracy'), speed=loc.get('speed'),
                                battery=loc.get('battery'), city=loc.get('city', ''),
                                state=loc.get('state', ''), country=loc.get('country', ''),
                                country_code=loc.get('country_code', ''),
                                place_name=loc.get('place_name', ''),
                                reason='overlap',
                                overlap=overlap_map.get(loc.get('overlap_ref'))))
                            if len(hidden_batch) >= BATCH_SIZE:
                                failed = _restore_bulk(TrashedLocation, hidden_batch)
                                errors += failed
                                hidden_total += len(hidden_batch) - failed
                                hidden_batch = []
                        continue
                    loc_obj = Location(
                        device=device,
                        latitude=loc['latitude'],
                        longitude=loc['longitude'],
                        timestamp=ts,
                        altitude=loc.get('altitude'),
                        accuracy=loc.get('accuracy'),
                        speed=loc.get('speed'),
                        battery=loc.get('battery'),
                        city=loc.get('city', ''),
                        state=loc.get('state', ''),
                        country=loc.get('country', ''),
                        country_code=loc.get('country_code', ''),
                        place_name=loc.get('place_name', ''),
                    )
                    if HAS_POSTGIS and Point:
                        loc_obj.location = Point(float(loc['longitude']), float(loc['latitude']), srid=4326)
                    loc_batch.append(loc_obj)
                    if len(loc_batch) >= BATCH_SIZE:
                        errors += _restore_bulk(Location, loc_batch, ignore_conflicts=True)
                        loc_batch = []
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore location error: {e}")
            if loc_batch:
                errors += _restore_bulk(Location, loc_batch, ignore_conflicts=True)
            if hidden_batch:
                failed = _restore_bulk(TrashedLocation, hidden_batch)
                errors += failed
                hidden_total += len(hidden_batch) - failed
            # Hidden points are part of the exported `locations` count, so they
            # count here too or a clean restore would read as a shortfall.
            counts['locations'] = own_locations.count() - loc_before + hidden_total

            progress.stage('Restoring adventures, journals & health', loc_end, cell_lo)

            # Restore trips (small count, get_or_create is fine)
            trip_map = {}
            for t in data.get('trips', []):
                try:
                    with _restore_savepoint(counts):
                        device = device_map.get(t.get('device_id'))
                        if not device:
                            errors += 1
                            continue
                        start = _parse_timestamp(t['start_time'])
                        end = _parse_timestamp(t['end_time'])
                        trip, created = Adventure.objects.get_or_create(
                            device=device,
                            name=t['name'],
                            start_time=start,
                            defaults={
                                'description': t.get('description', ''),
                                'end_time': end,
                            }
                        )
                        trip_key = (t['device_id'], t['name'], str(start))
                        trip_map[trip_key] = trip
                        if created:
                            counts['trips'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore trip error: {e}")

            # Restore trip places
            for tp in data.get('trip_places', []):
                try:
                    with _restore_savepoint(counts):
                        trip_key = (tp['trip_device_id'], tp['trip_name'], str(_parse_timestamp(tp['trip_start_time'])))
                        trip = trip_map.get(trip_key)
                        if not trip:
                            errors += 1
                            continue
                        _, created = AdventureBlurb.objects.get_or_create(
                            adventure=trip,
                            title=(tp.get('name') or '')[:200],
                            latitude=tp['latitude'],
                            longitude=tp['longitude'],
                            defaults={
                                'author': trip.creator or user,
                                'text': tp.get('notes', ''),
                            }
                        )
                        if created:
                            counts['trip_places'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore trip place error: {e}")

            # Restore API keys — by NAME, with a freshly minted secret.
            #
            # Taking the key value from the file was an existence oracle: `key`
            # is unique across all users, so get_or_create raised IntegrityError
            # when another account already held that value, and the returned
            # `errors` count distinguished "exists elsewhere" from "created".
            # It also let a crafted backup pin a chosen secret. APIKey.save()
            # generates a token when key is blank, so a restore recreates the
            # *set* of keys and the user re-pairs their devices.
            for k in data.get('api_keys', []):
                try:
                    with _restore_savepoint(counts):
                        name = k.get('name', 'Restored Key')
                        if APIKey.objects.filter(user=user, name=name).exists():
                            continue
                        APIKey.objects.create(
                            user=user, name=name,
                            is_active=k.get('is_active', True),
                        )
                        counts['api_keys'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore API key error: {e}")

            # datetime, used by the restore blocks below. (Legacy
            # backups may carry a top-level "pals" key from the removed Pals
            # feature — it is deliberately ignored; everything else still restores.)
            import datetime  # noqa: F401 (kept for parity with legacy restore paths)

            # Restore adventures (rich nested format, v4+). Legacy v2/v3 backups
            # carry their adventures under "trips"/"trip_places" (handled above);
            # this block is a no-op for those.
            for a in data.get('adventures', []):
                try:
                    with _restore_savepoint(counts):
                        device = device_map.get(a.get('device_id'))
                        if not device:
                            errors += 1
                            continue
                        start = _parse_timestamp(a['start_time'])
                        end = _parse_timestamp(a.get('end_time')) or start
                        creator = user
                        adv, adv_created = Adventure.objects.get_or_create(
                            device=device, name=a['name'], start_time=start,
                            defaults={
                                'description': a.get('description', ''),
                                'subtitle': a.get('subtitle', ''),
                                'access_pin': _restored_adventure_pin(a.get('access_pin')),
                                'end_time': end,
                                'creator': creator,
                                'public_slug': a.get('public_slug') or None,
                                'body': _clean_body(a.get('body')) if isinstance(a.get('body'), list) else [],
                            }
                        )
                        covers = {f: _restored_media(Adventure, f, a.get(f))
                                  for f in ('cover_image', 'cover_image_thumbnail')}
                        covers = {f: v for f, v in covers.items() if v and not getattr(adv, f)}
                        if covers:
                            Adventure.objects.filter(pk=adv.pk).update(**covers)
                            for f, v in covers.items():
                                getattr(adv, f).name = v
                        if adv_created:
                            counts['adventures'] += 1
                            _restore_created_at(adv, a)
                        else:
                            # Backfill the CMS body/subtitle onto a pre-existing adventure
                            # so re-importing an enriched backup fills in blank fields.
                            update_fields = []
                            if not adv.body and isinstance(a.get('body'), list) and a['body']:
                                adv.body = _clean_body(a['body'])
                                update_fields.append('body')
                            if not adv.subtitle and a.get('subtitle'):
                                adv.subtitle = a['subtitle']
                                update_fields.append('subtitle')
                            if update_fields:
                                adv.save(update_fields=update_fields)

                        # Places (legacy v4/v5 backups) restore as POIs (blurbs)
                        for p in a.get('places', []):
                            try:
                                with _restore_savepoint(counts):
                                    _, created = AdventureBlurb.objects.get_or_create(
                                        adventure=adv, title=(p.get('name') or '')[:200],
                                        latitude=p['latitude'], longitude=p['longitude'],
                                        defaults={
                                            'author': adv.creator or user,
                                            'text': p.get('notes', ''),
                                        }
                                    )
                                    if created:
                                        counts['trip_places'] += 1
                            except Exception as e:
                                errors += 1
                                logger.warning(f"Backup restore adventure place error: {e}")

                        # Members
                        for m in a.get('members', []):
                            if not is_self(m.get('username')):
                                continue
                            AdventureMember.objects.get_or_create(
                                adventure=adv, user=user,
                                defaults={
                                    'role': _restored_choice(AdventureMember, 'role', m.get('role'), 'member'),
                                    'accepted_at': (_parse_timestamp(m['accepted_at'])
                                                    if m.get('accepted_at') else None),
                                    'share_track': bool(m.get('share_track')),
                                }
                            )

                        # Blurbs + milestones only on freshly-created adventures (avoid dupes)
                        if adv_created:
                            blurb_by_key = {}   # (title, lat, lng) → blurb, for day-note place relinking
                            # Original id → newly-created row, for remapping the Story
                            # body's [^pin:ID] / location_card / photo_grid references
                            # below (only populated for v9+ backups that carry ids).
                            blurb_id_map = {}
                            photo_id_map = {}
                            for b in a.get('blurbs', []):
                                new_photo_ids = {}
                                try:
                                    with _restore_savepoint(counts):
                                        blurb = AdventureBlurb.objects.create(
                                            adventure=adv, author=user,
                                            title=(b.get('title') or '')[:200],
                                            text=b.get('text', ''),
                                            latitude=b.get('latitude'), longitude=b.get('longitude'),
                                            location_name=b.get('location_name', ''),
                                            rating=_clean_rating(b.get('rating')),
                                            category=_clean_category(b.get('category')),
                                        )
                                        _restore_created_at(blurb, b)
                                        for ph in b.get('photos', []):
                                            ph_image = _restored_media(AdventureBlurbPhoto, 'image', ph.get('image'))
                                            ph_video = _restored_media(AdventureBlurbPhoto, 'video', ph.get('video'))
                                            if ph_image or ph_video:
                                                photo_obj = AdventureBlurbPhoto.objects.create(
                                                    blurb=blurb,
                                                    media_type=ph.get('media_type', 'image'),
                                                    image=ph_image,
                                                    thumbnail=_restored_media(AdventureBlurbPhoto, 'thumbnail', ph.get('thumbnail')),
                                                    video=ph_video,
                                                    order=ph.get('order', 0),
                                                )
                                                if isinstance(ph.get('id'), int):
                                                    new_photo_ids[ph['id']] = photo_obj
                                        for c in b.get('comments', []):
                                            # Someone else's comment comes back as
                                            # a guest comment under their name.
                                            mine = is_self(c.get('author_username'))
                                            comment = AdventureComment.objects.create(
                                                blurb=blurb, author=user if mine else None,
                                                guest_name=('' if mine else str(c.get('guest_name')
                                                            or c.get('author_username') or '')[:100]),
                                                text=c.get('text', ''),
                                            )
                                            _restore_created_at(comment, c)
                                    blurb_by_key[(blurb.title, blurb.latitude, blurb.longitude)] = blurb
                                    if isinstance(b.get('id'), int):
                                        blurb_id_map[b['id']] = blurb
                                    photo_id_map.update(new_photo_ids)
                                except Exception as e:
                                    errors += 1
                                    logger.warning(f"Backup restore adventure blurb error: {e}")
                            for m in a.get('milestones', []):
                                try:
                                    with _restore_savepoint(counts):
                                        milestone = AdventureMilestone.objects.create(
                                            adventure=adv, author=user,
                                            title=m['title'], description=m.get('description', ''),
                                            emoji=m.get('emoji', '🏁'),
                                            date=_parse_timestamp(m['date']),
                                        )
                                        _restore_created_at(milestone, m)
                                except Exception as e:
                                    errors += 1
                                    logger.warning(f"Backup restore adventure milestone error: {e}")
                            # Planned stops (v7+ itinerary)
                            for s in a.get('planned_stops', []):
                                try:
                                    with _restore_savepoint(counts):
                                        PlannedStop.objects.create(
                                            adventure=adv,
                                            name=(s.get('name') or '')[:200],
                                            latitude=s.get('latitude'), longitude=s.get('longitude'),
                                            location_name=(s.get('location_name') or '')[:300],
                                            arrival_date=_parse_date_only(s.get('arrival_date')),
                                            nights=s.get('nights') or 0,
                                            transport=(s.get('transport') or '')[:30],
                                            notes=s.get('notes', ''),
                                            accommodation=(s.get('accommodation') or '')[:300],
                                            order=s.get('order') or 0,
                                        )
                                except Exception as e:
                                    errors += 1
                                    logger.warning(f"Backup restore planned stop error: {e}")
                            # Day notes (v8+ Day Log): each member may have several
                            # entries per day, so create each rather than upserting.
                            for n in a.get('day_notes', []):
                                try:
                                    with _restore_savepoint(counts):
                                        note_date = _parse_date_only(n.get('date'))
                                        if not note_date:
                                            continue
                                        place = None
                                        pref = n.get('place_ref')
                                        if pref:
                                            place = blurb_by_key.get((
                                                (pref.get('title') or '')[:200],
                                                pref.get('latitude'), pref.get('longitude')))
                                        note = AdventureDayNote.objects.create(
                                            adventure=adv, author=user, date=note_date,
                                            title=(n.get('title') or '')[:200],
                                            body=n.get('body', ''),
                                            place=place,
                                        )
                                        _restore_created_at(note, n)
                                        for ph in n.get('photos', []):
                                            ph_image = _restored_media(AdventureDayPhoto, 'image', ph.get('image'))
                                            ph_video = _restored_media(AdventureDayPhoto, 'video', ph.get('video'))
                                            if ph_image or ph_video:
                                                AdventureDayPhoto.objects.create(
                                                    day_note=note,
                                                    media_type=ph.get('media_type', 'image'),
                                                    image=ph_image,
                                                    thumbnail=_restored_media(AdventureDayPhoto, 'thumbnail', ph.get('thumbnail')),
                                                    video=ph_video,
                                                    order=ph.get('order', 0),
                                                )
                                except Exception as e:
                                    errors += 1
                                    logger.warning(f"Backup restore day note error: {e}")

                            # Now that every blurb/photo has its new id, rewrite the
                            # Story body's references to match (see
                            # _remap_story_body_ids) and persist the corrected copy —
                            # it was saved verbatim (old ids) in the get_or_create above.
                            if adv.body and (blurb_id_map or photo_id_map):
                                # Mutates adv.body's blocks in place.
                                _remap_story_body_ids(adv.body, blurb_id_map, photo_id_map)
                                adv.save(update_fields=['body'])
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore adventure error: {e}")

            # Restore journals
            for j in data.get('journals', []):
                try:
                    with _restore_savepoint(counts):
                        jdate = datetime.date.fromisoformat(str(j['date'])[:10])
                        entry, j_created = JournalEntry.objects.get_or_create(
                            user=user, date=jdate,
                            defaults={
                                'title': j.get('title', ''),
                                'body': j.get('body', ''),
                                'quick_note': j.get('quick_note', ''),
                                'mood': j.get('mood', ''),
                                'weather': j.get('weather', ''),
                                'is_favorite': j.get('is_favorite', False),
                                'pin_latitude': j.get('pin_latitude'),
                                'pin_longitude': j.get('pin_longitude'),
                                'location_name': j.get('location_name', ''),
                            }
                        )
                        if j_created:
                            counts['journals'] += 1
                            for ph in j.get('photos', []):
                                ph_image = _restored_media(JournalPhoto, 'image', ph.get('image'))
                                if ph_image:
                                    JournalPhoto.objects.create(
                                        entry=entry, image=ph_image,
                                        thumbnail=_restored_media(JournalPhoto, 'thumbnail', ph.get('thumbnail')),
                                        caption=ph.get('caption', ''),
                                        order=ph.get('order', 0),
                                    )
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore journal error: {e}")

            # Restore custom places (user-defined geofences). Idempotent on
            # (user, name, lat, lng); color falls back to the clay palette.
            for idx, cp in enumerate(data.get('custom_places', [])):
                try:
                    with _restore_savepoint(counts):
                        _, created = CustomPlace.objects.get_or_create(
                            user=user, name=cp['name'],
                            latitude=cp['latitude'], longitude=cp['longitude'],
                            defaults={
                                'radius_m': cp.get('radius_m', 150),
                                'color': cp.get('color') or _PLACE_COLORS[idx % len(_PLACE_COLORS)],
                                'notes': cp.get('notes', ''),
                            }
                        )
                        if created:
                            counts['custom_places'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore custom place error: {e}")

            # Restore Health Connect data (v10+). Older backups simply lack both
            # keys and restore exactly as before — no version branch needed, the
            # same way the v7/v8 additions are handled above.
            #
            # Both are idempotent on (user, external_id) via bulk_create's
            # ignore_conflicts, so a second restore of the same file is a no-op.
            # Note there is no geometry here, so unlike the locations loop above
            # nothing needs a manual Point() before the bulk insert.
            health_batch = []
            health_before = HealthSample.objects.filter(user=user).count()
            for hs in data.get('health_samples', []):
                try:
                    start = _parse_timestamp(hs.get('start_time'))
                    # v10 called this hc_id; v11 renamed it. Read either.
                    ext_id = hs.get('external_id') or hs.get('hc_id')
                    if not start or not ext_id or _restored_choice(HealthSample, 'kind', hs.get('kind'), None) is None:
                        errors += 1
                        continue
                    health_batch.append(HealthSample(
                        user=user,
                        kind=_restored_choice(HealthSample, 'kind', hs.get('kind'), None),
                        value=float(hs.get('value') or 0),
                        start_time=start,
                        end_time=_parse_timestamp(hs.get('end_time')) or start,
                        zone_offset_seconds=hs.get('zone_offset_seconds'),
                        source=hs.get('source', '') or '',
                        device_id=hs.get('device_id', '') or '',
                        external_id=ext_id,
                        last_modified=_parse_timestamp(hs.get('last_modified')),
                    ))
                    if len(health_batch) >= BATCH_SIZE:
                        errors += _restore_bulk(HealthSample, health_batch, ignore_conflicts=True)
                        health_batch = []
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore health sample error: {e}")
            if health_batch:
                errors += _restore_bulk(HealthSample, health_batch, ignore_conflicts=True)
            health_total = HealthSample.objects.filter(user=user).count() - health_before
            counts['health_samples'] = health_total

            # Cell samples. Consumed from the streaming iterator, not from
            # `data` — the section is roughly the size of the locations one, so
            # this is the whole reason _open_backup_json returns it separately.
            # Idempotent on (user, client_id) via ignore_conflicts, and there is
            # no geometry column, so unlike the locations loop above nothing
            # needs a manual Point() before the insert.
            #
            # Backups older than v16 simply lack the key and restore exactly as
            # before — no version branch needed.
            cell_batch = []
            cell_before = CellSample.objects.filter(user=user).count()
            cell_seen = 0
            progress.stage('Restoring cell samples', cell_lo, cell_hi, n_cell, 'samples')
            for cs in cell_iter:
                cell_seen += 1
                progress.tick(cell_seen)
                try:
                    ts = _parse_timestamp(cs.get('timestamp'))
                    client_id = cs.get('client_id')
                    lat, lng = cs.get('latitude'), cs.get('longitude')
                    if not ts or not client_id or lat is None or lng is None:
                        errors += 1
                        continue
                    cell_batch.append(CellSample(
                        user=user,
                        device_id=cs.get('device_id', '') or '',
                        client_id=str(client_id)[:32],
                        timestamp=ts,
                        latitude=float(lat), longitude=float(lng),
                        accuracy=cs.get('accuracy'),
                        rat=cs.get('rat', '') or '',
                        role=_restored_choice(CellSample, 'role', cs.get('role'), ''),
                        sim_slot=cs.get('sim_slot', -1),
                        carrier=cs.get('carrier', '') or '',
                        mcc=cs.get('mcc', '') or '', mnc=cs.get('mnc', '') or '',
                        tac=cs.get('tac'), cid=cs.get('cid'), pci=cs.get('pci'),
                        earfcn=cs.get('earfcn'), band=cs.get('band'),
                        dbm=cs.get('dbm'), asu=cs.get('asu'),
                        level=cs.get('level'), rsrq=cs.get('rsrq'),
                    ))
                    if len(cell_batch) >= BATCH_SIZE:
                        errors += _restore_bulk(CellSample, cell_batch, ignore_conflicts=True)
                        cell_batch = []
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore cell sample error: {e}")
            if cell_batch:
                errors += _restore_bulk(CellSample, cell_batch, ignore_conflicts=True)
            cell_total = CellSample.objects.filter(user=user).count() - cell_before
            counts['cell_samples'] = cell_total
            if cell_total:
                _bust_cell_cache(user.id)

            progress.stage('Restoring workouts & activities', cell_hi, data_end)

            for hw in data.get('health_workouts', []):
                try:
                    with _restore_savepoint(counts):
                        start = _parse_timestamp(hw.get('start_time'))
                        ext_id = hw.get('external_id') or hw.get('hc_id')
                        if not start or not ext_id:
                            errors += 1
                            continue
                        _, created = HealthWorkout.objects.get_or_create(
                            user=user, external_id=ext_id,
                            defaults={
                                'source': hw.get('source', '') or '',
                                'device_id': hw.get('device_id', '') or '',
                                'start_time': start,
                                'end_time': _parse_timestamp(hw.get('end_time')) or start,
                                'zone_offset_seconds': hw.get('zone_offset_seconds'),
                                'exercise_type': hw.get('exercise_type') or 0,
                                'exercise_slug': hw.get('exercise_slug', '') or '',
                                'title': hw.get('title', '') or '',
                                'notes': hw.get('notes', '') or '',
                                'duration_s': hw.get('duration_s') or 0,
                                'steps': hw.get('steps'),
                                'distance_m': hw.get('distance_m'),
                                'calories_kcal': hw.get('calories_kcal'),
                                'avg_heart_rate': hw.get('avg_heart_rate'),
                            }
                        )
                        if created:
                            counts['health_workouts'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore health workout error: {e}")

            # Activities (v12+). Older backups simply lack the key and restore
            # exactly as before — no version branch needed, same as v10 -> v11.
            for a in data.get('activities', []):
                try:
                    with _restore_savepoint(counts):
                        device = device_map.get(a.get('device_id'))
                        start = _parse_timestamp(a.get('start_time'))
                        end = _parse_timestamp(a.get('end_time')) or start
                        client_id = a.get('client_id')
                        if not device or not start or not client_id:
                            errors += 1
                            continue
                        restored_act, created = Activity.objects.get_or_create(
                            user=user, client_id=client_id,
                            defaults={
                                'device': device,
                                'kind': _restored_choice(Activity, 'kind', a.get('kind'), 'other'),
                                'title': a.get('title', '') or '',
                                'notes': a.get('notes', '') or '',
                                'start_time': start,
                                'end_time': end,
                                # Edits (v28+); older backups have none.
                                'recorded_start': _parse_timestamp(a.get('recorded_start')),
                                'recorded_end': _parse_timestamp(a.get('recorded_end')),
                                'pauses': a.get('pauses') if isinstance(a.get('pauses'), list) else [],
                                'cuts': a.get('cuts') if isinstance(a.get('cuts'), list) else [],
                                'revision': _restored_int(a.get('revision'), 0, lo=0),
                                # Left uncomputed on purpose: the first read derives
                                # the stats from whatever locations actually restored,
                                # rather than trusting figures from another database.
                                'stats_computed_at': None,
                            }
                        )
                        if created:
                            counts['activities'] += 1
                            _restore_activity_versions(restored_act, a.get('versions'))
                            # Photos (v32+).
                            for ph in a.get('photos') or []:
                                ph_image = _restored_media(ActivityPhoto, 'image', ph.get('image'))
                                if ph_image:
                                    ActivityPhoto.objects.create(
                                        activity=restored_act, image=ph_image,
                                        thumbnail=_restored_media(ActivityPhoto, 'thumbnail', ph.get('thumbnail')),
                                        caption=str(ph.get('caption') or '')[:300],
                                        order=_restored_int(ph.get('order'), 0, lo=0),
                                    )
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore activity error: {e}")

            # Recorded activity tracks (v17+), streamed. Matched to the activity
            # restored just above by client_id. ``mirrored`` is set because the
            # thinned history copy travels in the locations section — mirroring
            # again would be a no-op at best.
            for tr in tracks_iter:
                try:
                    with _restore_savepoint(counts):
                        act = Activity.objects.filter(
                            user=user, client_id=tr.get('client_id')).first()
                        if act is None or ActivityTrack.objects.filter(activity=act).exists():
                            continue
                        blob = base64.b64decode(tr.get('raw') or '')
                        rows = activity_track.unpack(blob)  # validates the blob
                        ActivityTrack.objects.create(
                            activity=act, raw=blob, raw_count=len(rows),
                            chunks_received=1, complete=bool(tr.get('complete', True)),
                            mirrored=True)
                        Activity.objects.filter(pk=act.pk).update(stats_computed_at=None)
                        # A pre-v28 backup carries no recorded span: the window was it.
                        Activity.objects.filter(pk=act.pk, recorded_start__isnull=True).update(
                            recorded_start=act.start_time, recorded_end=act.end_time)
                        counts['activity_tracks'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore activity track error: {e}")

            # Family Circles (v15+). Older backups simply lack the key and
            # restore exactly as before. Idempotent on (creator, name) — a
            # user only ever backs up circles they created (see
            # _build_family_data), so that pair is a stable natural key for
            # their own account.
            #
            # Membership consent follows the exact rule migration 0082 set
            # for AdventureMember, for the same reason: a backup is
            # attacker-authored input from the restoring user's point of
            # view, so only THEIR OWN membership may restore as accepted —
            # every other member restores pending regardless of what the
            # backup file claims.
            for fc in data.get('family_circles', []):
                try:
                    with _restore_savepoint(counts):
                        name = (fc.get('name') or '').strip()
                        if not name:
                            errors += 1
                            continue
                        circle, circle_created = FamilyCircle.objects.get_or_create(
                            creator=user, name=name[:200],
                        )
                        if circle_created:
                            counts['family_circles'] += 1

                        for m in fc.get('members', []):
                            if not is_self(m.get('username')):
                                continue
                            FamilyMembership.objects.get_or_create(
                                circle=circle, user=user,
                                defaults={
                                    'role': _restored_choice(FamilyMembership, 'role', m.get('role'), 'member'),
                                    'accepted_at': (_parse_timestamp(m['accepted_at'])
                                                    if m.get('accepted_at') else None),
                                    'share_location': bool(m.get('share_location')),
                                }
                            )

                        for p in fc.get('places', []):
                            place_creator = user
                            place, _ = FamilyPlace.objects.get_or_create(
                                circle=circle, name=(p.get('name') or '')[:200],
                                latitude=p['latitude'], longitude=p['longitude'],
                                defaults={
                                    'creator': place_creator,
                                    'radius_m': p.get('radius_m', 150),
                                    'color': p.get('color') or _PLACE_COLORS[0],
                                    'notes': p.get('notes', ''),
                                }
                            )
                            for al in p.get('alerts', []):
                                if not is_self(al.get('username')):
                                    continue
                                FamilyPlaceAlert.objects.get_or_create(
                                    place=place, user=user,
                                    defaults={
                                        'on_enter': bool(al.get('on_enter', True)),
                                        'on_exit': bool(al.get('on_exit', True)),
                                    }
                                )
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore family circle error: {e}")

            # Trip blogs (v25+). Idempotent on (creator, name, start_date); posts
            # are only recreated for a newly created blog. Same consent rule as
            # Family Circles: only the restoring account's own membership comes
            # back accepted. Media names go through _restored_media; an
            # unfinished video transcode is queued again.
            for tbd in data.get('trip_blogs', []):
                try:
                    with _restore_savepoint(counts):
                        from .models import (TripBlog, TripBlogMember, TripComment,
                                             TripPost, TripPostMedia)
                        name = (tbd.get('name') or '').strip()[:200]
                        start = date.fromisoformat(str(tbd.get('start_date'))[:10])
                        if not name:
                            errors += 1
                            continue
                        blog, blog_created = TripBlog.objects.get_or_create(
                            creator=user, name=name, start_date=start,
                            defaults={'subtitle': (tbd.get('subtitle') or '')[:300],
                                      'end_date': (date.fromisoformat(str(tbd['end_date'])[:10])
                                                   if tbd.get('end_date') else None),
                                      'invite_token': secrets.token_hex(12)})
                        if not blog_created:
                            continue
                        counts['trip_blogs'] += 1
                        blog.cover_image = _restored_media(TripBlog, 'cover_image', tbd.get('cover_image'))
                        blog.cover_thumbnail = _restored_media(TripBlog, 'cover_thumbnail', tbd.get('cover_thumbnail'))
                        restored = ['cover_image', 'cover_thumbnail']
                        # v31: the shared doc. It comes back as a fresh
                        # revision saved by nobody (the restore never acts
                        # for another account).
                        doc = tbd.get('doc')
                        if isinstance(doc, str) and doc:
                            blog.doc = doc[:50000]
                            blog.doc_revision = 1
                            blog.doc_updated_at = (_parse_timestamp(tbd['doc_updated_at'])
                                                   if tbd.get('doc_updated_at') else None) or timezone.now()
                            restored += ['doc', 'doc_revision', 'doc_updated_at']
                        blog.save(update_fields=restored)
                        own = next((m for m in tbd.get('members', [])
                                    if isinstance(m, dict) and is_self(m.get('username'))), None)
                        TripBlogMember.objects.get_or_create(blog=blog, user=user, defaults={
                            'role': 'owner',
                            'accepted_at': (_parse_timestamp(own.get('accepted_at')) if own and own.get('accepted_at')
                                            else None) or timezone.now(),
                            'share_location': bool(own.get('share_location')) if own else False,
                        })
                        for p in tbd.get('posts', []):
                            try:
                                with _restore_savepoint(counts):
                                    author = user
                                    ts = _parse_timestamp(p.get('taken_at')) or timezone.now()
                                    lat, lon = _safe_float(p.get('latitude')), _safe_float(p.get('longitude'))
                                    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                                        lat = lon = None
                                    post = TripPost.objects.create(
                                        blog=blog, author=author, text=str(p.get('text') or '')[:10000],
                                        taken_at=ts, latitude=lat, longitude=lon,
                                        place_name=str(p.get('place_name') or '')[:200],
                                        city=str(p.get('city') or '')[:200], state=str(p.get('state') or '')[:200],
                                        country=str(p.get('country') or '')[:200],
                                        country_code=str(p.get('country_code') or '')[:2],
                                        local_date=(date.fromisoformat(str(p['local_date'])[:10])
                                                    if p.get('local_date') else ts.date()),
                                        published=bool(p.get('published')),
                                        published_at=_parse_timestamp(p.get('published_at')) if p.get('published_at') else None)
                                    for m in p.get('media', [])[:30]:
                                        kind = 'video' if m.get('media_type') == 'video' else 'image'
                                        row = TripPostMedia(post=post, media_type=kind, order=int(m.get('order') or 0),
                                                            width=m.get('width'), height=m.get('height'),
                                                            duration_s=_safe_float(m.get('duration_s')))
                                        for fld in ('image', 'thumbnail', 'video', 'poster'):
                                            setattr(row, fld, _restored_media(TripPostMedia, fld, m.get(fld)))
                                        if kind == 'video':
                                            if not row.video:
                                                continue
                                            row.status = m.get('status') if m.get('status') in ('ready', 'failed') else 'pending'
                                        elif not row.image:
                                            continue
                                        row.save()
                                    for c in p.get('comments', [])[:2000]:
                                        text = str(c.get('text') or '').strip()[:2000]
                                        if not text:
                                            continue
                                        mine = is_self(c.get('member_username'))
                                        cm = TripComment.objects.create(
                                            post=post, member=user if mine else None,
                                            guest_name=('' if mine else str(c.get('guest_name')
                                                        or c.get('member_username') or '')[:60]),
                                            text=text)
                                        if c.get('created_at'):
                                            TripComment.objects.filter(pk=cm.pk).update(
                                                created_at=_parse_timestamp(c['created_at']) or cm.created_at)
                            except Exception as e:
                                errors += 1
                                logger.warning(f"Backup restore trip post error: {e}")
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore trip blog error: {e}")

            # Flight log (v20+). Older backups lack the key. Each row goes
            # through _apply_flight, the same validation the API applies, since
            # the file is user-supplied input. Idempotent on the natural key a
            # person would recognise as "the same flight".
            for fl in data.get('flights', []):
                try:
                    with _restore_savepoint(counts):
                        row = {k: (v.isoformat() if hasattr(v, 'isoformat') else v)
                               for k, v in fl.items()} if isinstance(fl, dict) else {}
                        flight = Flight(user=user)
                        if _apply_flight(flight, row):
                            errors += 1
                            continue
                        if Flight.objects.filter(user=user, flight_number=flight.flight_number,
                                                 date=flight.date, dep_iata=flight.dep_iata,
                                                 arr_iata=flight.arr_iata).exists():
                            continue
                        # The pass photo's path is taken from the file, so accept
                        # only the exact shape resize_photo writes: anything else
                        # could point this flight at another account's media.
                        img = row.get('boarding_pass_image') or ''
                        if _BOARDING_PASS_PATH_RE.match(img) and _restored_media(Flight, 'boarding_pass_image', img):
                            flight.boarding_pass_image.name = img
                        # Track link (v23+), resolved through this restore's own
                        # devices so it can only ever point at the user's points.
                        tdev = device_map.get(row.get('track_device__device_id') or '')
                        tstart = _parse_timestamp(row.get('track_start')) if row.get('track_start') else None
                        tend = _parse_timestamp(row.get('track_end')) if row.get('track_end') else None
                        if tdev and tstart and tend and tend > tstart:
                            flight.track_device, flight.track_start, flight.track_end = tdev, tstart, tend
                            flight.track_distance_km = _safe_float(row.get('track_distance_km'))
                        if row.get('track_auto') is False:
                            flight.track_auto = False
                        # OpenSky track (v24+), through the same cleaner a fetch uses.
                        if isinstance(row.get('opensky_track'), list):
                            from .opensky import _clean_path
                            track = _clean_path(row['opensky_track'])
                            if len(track) >= 2:
                                flight.opensky_track = track
                                flight.opensky_status = 'ok'
                                flight.opensky_message = (row.get('opensky_message') or '')[:200]
                        flight.save()
                        counts['flights'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore flight error: {e}")

            # Map-editor generated points (v21+), one EditBatch per edit so each
            # restored edit can still be undone as a unit. Idempotent on the
            # batch's first point: an InferredLocation on that device at that
            # instant in a batch of the same kind means this edit is already here.
            for eb in data.get('edit_batches', []):
                try:
                    with _restore_savepoint(counts):
                        device = device_map.get(eb.get('device_id'))
                        kind = eb.get('kind')
                        if not device or kind not in dict(EditBatch.KIND_CHOICES) or kind == 'delete':
                            errors += 1
                            continue
                        rows = []
                        for p in (eb.get('points') or [])[:5000]:
                            ts = _parse_timestamp(p[0]) if p else None
                            lat, lon = _safe_float(p[1]), _safe_float(p[2])
                            if ts and lat is not None and lon is not None \
                                    and -90 <= lat <= 90 and -180 <= lon <= 180:
                                # v30 adds the speed as a fourth value.
                                spd = _safe_float(p[3]) if len(p) > 3 else None
                                if spd is not None and not 0 <= spd <= 150:
                                    spd = None
                                rows.append((ts, lat, lon, spd))
                        if not rows:
                            continue
                        if InferredLocation.objects.filter(device=device, timestamp=rows[0][0],
                                                           batch__kind=kind, batch__undone=False).exists():
                            continue
                        batch = EditBatch.objects.create(
                            user=user, device=device, kind=kind, target='inferred',
                            note=(eb.get('note') or '')[:200], point_count=len(rows))
                        InferredLocation.objects.bulk_create([
                            InferredLocation(batch=batch, device=device, timestamp=ts,
                                             latitude=lat, longitude=lon, speed=spd)
                            for ts, lat, lon, spd in rows])
                        counts['edit_batches'] += 1
                except Exception as e:
                    errors += 1
                    logger.warning(f"Backup restore edit batch error: {e}")

            try:
                with transaction.atomic():
                    _restore_profile(user, data.get('profile'))
            except Exception as e:
                errors += 1
                logger.warning(f"Backup restore profile error: {e}")

            # A transaction already marked for rollback exits "successfully"
            # while writing nothing. Never report that as a restore.
            if transaction.get_rollback():
                raise RuntimeError('the database rejected part of the backup; nothing was restored')

    except Exception as e:
        logger.error(f"Backup restore failed: {e}")
        return JsonResponse({'error': f'Restore failed: {e}'}, status=500)
    finally:
        _restore_media_ctx.reset(media_token)

    # Media files (only present in the current .zip format). Extracted after
    # the DB transaction commits, at the same relative paths the just-restored
    # rows reference (Adventure.cover_image.name etc.), so the ImageField/
    # FileField values already written above resolve on disk without any
    # further linking. Only the entries a restored row claimed are written
    # (see _RestoreMedia); _restore_media_dest guards against zip-slip.
    claimed_entries = list(restore_media.accepted.values())
    if zf and not claimed_entries:
        zf.close()
    if zf and claimed_entries:
        progress.stage('Restoring media', data_end, 100, len(claimed_entries), 'files')
        try:
            for media_i, zi in enumerate(claimed_entries, 1):
                progress.tick(media_i)
                # A wildly compressible entry is a zip bomb, not a photo.
                if zi.compress_size and zi.file_size / zi.compress_size > _RESTORE_MAX_RATIO:
                    errors += 1
                    continue
                dest = _restore_media_dest(zi.filename)
                if dest is None:
                    errors += 1
                    continue
                try:
                    _extract_media_entry(zf, zi, dest)
                    counts['media_files'] += 1
                except (OSError, zipfile.BadZipFile, EOFError) as e:
                    errors += 1
                    logger.warning(f"Backup restore media file error: {e}")
        finally:
            zf.close()

    # Refresh the Places snapshot so restored custom places show immediately
    # rather than waiting for the nightly recompute.
    if counts['custom_places']:
        _bust_user_cache(user.id)
        _refresh_places_snapshot(user)

    # Health reads sit behind their own generation counter, so a restore has to
    # bust that one too — _bust_user_cache above does not cover it.
    if counts['activities']:
        _bust_activity_cache(user.id)
    if counts['health_samples'] or counts['health_workouts']:
        _bust_health_cache(user.id)

    # The user's local timezone is derived from their newest fix, which a restore
    # can move to a different continent. Its own cache is keyed separately from
    # cache_gen (a push must not invalidate it), so it needs busting by name.
    if counts['locations']:
        from .tz_utils import bust_user_timezone
        bust_user_timezone(user.id)

    # Compare against the counts the export recorded. A truncated or partly
    # corrupted archive used to restore "successfully" with silently fewer
    # points — the one failure mode a backup must never have.
    expected = data.get('counts') or {}
    shortfall = {}
    for key, got in (('locations', counts['locations']),
                     ('health_samples', counts['health_samples']),
                     ('cell_samples', counts['cell_samples']),
                     ('activities', counts['activities'])):
        want = expected.get(key)
        # Only flag a SHORTFALL. Restoring into a database that already holds
        # some of these rows legitimately creates fewer than the file contains,
        # so a lower count is only meaningful on a fresh restore — but a count
        # that is lower than the file claims AND had errors is worth saying.
        if isinstance(want, int) and got < want and errors:
            shortfall[key] = {'expected': want, 'restored': got}

    progress.finish()
    return JsonResponse({
        'status': 'ok', 'restored': counts, 'errors': errors,
        'expected': expected or None,
        'incomplete': shortfall or None,
    })


def _lat_lng(lat, lng):
    """``(lat, lng)`` as floats on the globe, or ValueError. Plain ``float()``
    takes "nan", "inf" and 1e9, which then sat in a FloatField and broke the
    radius queries and maps built on the point."""
    lat, lng = float(lat), float(lng)
    if not (math.isfinite(lat) and math.isfinite(lng)
            and -90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError('coordinates out of range')
    return lat, lng


def _safe_float(value):
    """Convert a value to float, returning None for empty/invalid/NaN values."""
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        result = float(value)
        if math.isnan(result) or math.isinf(result):
            return None
        return result
    except (ValueError, TypeError):
        return None


def _get_csv_field(row, *candidates):
    """Get a field from a CSV row, trying multiple possible column names."""
    for name in candidates:
        val = row.get(name)
        if val is not None and str(val).strip():
            return str(val).strip()
        for key in row:
            if key and key.strip().lower() == name.lower():
                val = row[key]
                if val is not None and str(val).strip():
                    return str(val).strip()
    return None


def _parse_date_only(value):
    """Parse a plain YYYY-MM-DD calendar date string into a date (or None)."""
    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None
    try:
        return datetime.strptime(value[:10], '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None


def _parse_timestamp(value):
    """Parse a timestamp string in various formats."""
    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None

    # Try ISO format first
    for fmt_value in [value, value.replace('Z', '+00:00')]:
        try:
            ts = datetime.fromisoformat(fmt_value)
            if timezone.is_naive(ts):
                # A naive timestamp in an import file is read as UTC, explicitly
                # and regardless of the user's active zone: reinterpreting it
                # locally would silently shift an entire imported history by the
                # importer's offset, and re-importing the same file after moving
                # country would place the same fixes at different instants.
                ts = timezone.make_aware(ts, dt_timezone.utc)
            return ts
        except (ValueError, TypeError):
            pass

    # Try common formats
    for fmt in [
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%dT%H:%M:%S',
        '%Y-%m-%d %H:%M:%S%z',
        '%Y-%m-%dT%H:%M:%S%z',
        '%Y/%m/%d %H:%M:%S',
        '%m/%d/%Y %H:%M:%S',
        '%d/%m/%Y %H:%M:%S',
        '%Y-%m-%d %H:%M',
        '%d-%m-%Y %H:%M:%S',
        '%d.%m.%Y %H:%M:%S',
        '%Y.%m.%d %H:%M:%S',
        '%Y-%m-%dT%H:%M:%S.%f',
        '%Y-%m-%dT%H:%M:%S.%f%z',
        '%a %b %d %H:%M:%S %Z %Y',
        '%Y-%m-%d',
        '%m/%d/%Y',
        '%d/%m/%Y',
    ]:
        try:
            ts = datetime.strptime(value, fmt)
            if timezone.is_naive(ts):
                ts = timezone.make_aware(ts, dt_timezone.utc)   # see above
            return ts
        except (ValueError, TypeError):
            pass

    # Try unix timestamp
    try:
        ts_float = float(value)
        if ts_float > 1e12:  # milliseconds
            ts_float /= 1000
        return datetime.fromtimestamp(ts_float, tz=dt_timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        pass

    return None


def _reject_oversize_upload(f):
    """413 when an uploaded file is larger than we are willing to hold in memory.

    Every importer does ``f.read()`` and then decodes or json.loads the result,
    which is roughly 2-4x the file size as live Python objects. Django spills
    the upload to a temp file past FILE_UPLOAD_MAX_MEMORY_SIZE, but read() pulls
    it straight back, so the spill saves nothing here. There was no size check
    at all: a multi-gigabyte upload simply OOM-killed the worker.
    """
    cap = getattr(settings, 'MAX_IMPORT_BYTES', 2 * 1024 * 1024 * 1024)
    size = getattr(f, 'size', None)
    if size is not None and size > cap:
        return JsonResponse(
            {'error': f'File too large (max {cap // (1024 * 1024)} MB).'}, status=413)
    return None


class _InflatedTooLarge(ValueError):
    """A compressed payload that expands past the caller's limit."""


# Ceilings on what a compressed upload may expand to. gzip.decompress() and
# ZipFile.read() have no limit of their own, so a few hundred KB of zeros
# inflated to gigabytes in a gunicorn worker and OOM-killed it.
_ACT_TRACK_INFLATE_MAX = 64 * 1024 * 1024     # one chunk is <= 5000 rows, ~0.5 MB
_HEALTH_IMPORT_INFLATE_MAX = 50 * 1024 * 1024  # years of daily rows is a few MB
_KMZ_INFLATE_MAX = 100 * 1024 * 1024


def _gunzip_capped(data, limit):
    """gzip.decompress with a ceiling: raises _InflatedTooLarge past `limit`
    bytes and ValueError on a truncated stream. Inflates incrementally, so a
    bomb costs at most `limit` bytes before it is refused."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(data, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        raise _InflatedTooLarge('decompressed size over limit')
    if not d.eof:
        raise ValueError('truncated gzip stream')
    return out


def _too_large_once_inflated():
    return JsonResponse({'error': 'File too large once decompressed'}, status=413)


class _ImportDeviceCache:
    """Memoises Device.get_or_create for one import run.

    The importers called get_or_create per ROW even though the device is almost
    always constant for a whole file — a SELECT plus a conditional INSERT per
    point. push_location_batch already keeps a dict for exactly this reason.
    """

    def __init__(self, user):
        self.user = user
        self._cache = {}

    def get(self, device_id):
        dev = self._cache.get(device_id)
        if dev is None:
            dev, _ = Device.objects.get_or_create(
                user=self.user, device_id=device_id, defaults={'name': device_id})
            self._cache[device_id] = dev
        return dev


class _ImportBuffer:
    """Batches Location rows into bulk_create rather than one get_or_create each.

    Location.unique_together is (device, latitude, longitude, timestamp), so
    bulk_create(ignore_conflicts=True) is exactly equivalent to the per-row
    get_or_create it replaces — the same strategy push_location_batch uses — but
    it is one statement per 1000 points instead of two per point. A 1M-point GPX
    was ~2M round-trips against a 300s worker timeout, so the worker was killed
    and the import left half-applied.

    bulk_create bypasses Location.save(), which is where the PostGIS `location`
    column is normally populated, so the Point is built here. That is the trap
    editor_tasks._make_location exists to avoid, and it has bitten this codebase
    before: a NULL location column is invisible to every spatial query.
    """

    CHUNK = 1000

    def __init__(self):
        self.rows = []
        self.inserted = 0     # rows actually written (duplicates excluded)
        self.failed = 0       # rows the database refused
        self.first_error = None

    def add(self, **kwargs):
        """Queue one fix. Raises ValueError for a row that must not be stored:
        no parsable time (it used to become "now", so a file without times
        piled its whole track onto the moment of import), or coordinates that
        are missing, not finite or out of range."""
        lat, lon, ts = kwargs.get('latitude'), kwargs.get('longitude'), kwargs.get('timestamp')
        if not isinstance(ts, datetime):
            raise ValueError('Missing or unreadable timestamp')
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            raise ValueError('Missing lat/lon')
        if not (math.isfinite(lat) and math.isfinite(lon)
                and -90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f'Coordinates out of range: lat={lat} lon={lon}')
        loc = Location(**kwargs)
        if HAS_POSTGIS and Point is not None:
            loc.location = Point(lon, lat, srid=4326)
        self.rows.append(loc)
        if len(self.rows) >= self.CHUNK:
            self.flush()

    @staticmethod
    def _key(loc):
        return (loc.device_id, loc.latitude, loc.longitude, loc.timestamp)

    def flush(self):
        """Write the queued rows. Never raises: one chunk is one savepoint, and
        a chunk the database refuses is retried row by row, so a bad row costs
        only itself instead of a 500 after earlier chunks were committed."""
        rows, self.rows = self.rows, []
        if not rows:
            return
        # bulk_create(ignore_conflicts=True) cannot say how many rows it
        # wrote, so count the ones already present (and repeats within the
        # chunk) first: "imported" is what was actually added.
        unique = {}
        for loc in rows:
            unique.setdefault(self._key(loc), loc)
        existing = set(
            Location.objects.filter(device_id__in={k[0] for k in unique},
                                    timestamp__in={k[3] for k in unique})
            .values_list('device_id', 'latitude', 'longitude', 'timestamp'))
        fresh = [loc for key, loc in unique.items() if key not in existing]
        if not fresh:
            return
        try:
            with transaction.atomic():
                Location.objects.bulk_create(fresh, ignore_conflicts=True)
            self.inserted += len(fresh)
            return
        except Exception as e:
            logger.warning(f"Import chunk failed, retrying row by row: {e}")
        for loc in fresh:
            loc.pk = None
            try:
                with transaction.atomic():
                    Location.objects.bulk_create([loc], ignore_conflicts=True)
                self.inserted += 1
            except Exception as e:
                self.failed += 1
                if self.first_error is None:
                    self.first_error = str(e)


def _finish_import(user, buf, errors, first_error, **extra):
    """Flush, refresh what an import changes, and build the response."""
    buf.flush()
    if buf.inserted:
        _bust_user_cache(user.id)
        ensure_auto_geocode(user.id)
    errors += buf.failed
    first_error = first_error or buf.first_error
    result = {"status": "ok", "imported": buf.inserted, "errors": errors, **extra}
    if first_error and errors > 0:
        result["first_error"] = first_error
    return result


@login_required
@require_http_methods(["POST"])
def import_csv(request):
    """Import locations from CSV."""
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({"error": "No file uploaded"}, status=400)
    err = _reject_oversize_upload(f)
    if err:
        return err

    try:
        decoded = f.read().decode('utf-8-sig')  # utf-8-sig handles BOM
    except UnicodeDecodeError:
        f.seek(0)
        decoded = f.read().decode('latin-1')

    reader = csv.DictReader(io.StringIO(decoded))
    count = 0
    errors = 0
    first_error = None
    override_device_id = request.POST.get('device_id', '').strip()
    devices = _ImportDeviceCache(request.user)
    buf = _ImportBuffer()

    for row in reader:
        try:
            device_id = override_device_id or (
                _get_csv_field(row, 'device', 'device_id', 'deviceId', 'Device') or 'import'
            )
            device = devices.get(device_id)

            lat = _safe_float(
                _get_csv_field(row, 'latitude', 'lat', 'Latitude', 'Lat',
                               'position_lat', 'y', 'Y', 'LATITUDE', 'LAT')
            )
            lon = _safe_float(
                _get_csv_field(row, 'longitude', 'lng', 'lon', 'long',
                               'Longitude', 'Lng', 'Lon', 'Long',
                               'position_long', 'x', 'X', 'LONGITUDE', 'LON')
            )

            if lat is None or lon is None:
                raise ValueError(
                    f"Missing lat/lon. Columns found: {list(row.keys())}"
                )

            ts_raw = _get_csv_field(
                row, 'timestamp', 'time', 'datetime', 'date', 'created_at',
                'Timestamp', 'Time', 'DateTime', 'Date', 'timestamp_iso',
                'local_timestamp', 'utc_timestamp', 'time_local', 'date_time',
                'recorded_at', 'starttime', 'date/time',
            )
            ts = _parse_timestamp(ts_raw)
            if ts is None:
                raise ValueError(f"Missing or unreadable timestamp: {ts_raw!r}")

            buf.add(
                device=device,
                latitude=lat,
                longitude=lon,
                timestamp=ts,
                **{
                    'altitude': _safe_float(
                        _get_csv_field(row, 'altitude', 'alt', 'elevation', 'ele',
                                       'altitude_m', 'enhanced_altitude', 'gps_altitude')
                    ),
                    'accuracy': _safe_float(
                        _get_csv_field(row, 'accuracy', 'acc', 'hdop', 'horizontal_accuracy',
                                       'position_accuracy', 'gps_accuracy')
                    ),
                    'speed': _safe_float(
                        _get_csv_field(row, 'speed', 'vel', 'velocity', 'speed_m_s',
                                       'enhanced_speed', 'ground_speed', 'speed_ms')
                    ),
                    'battery': _safe_float(
                        _get_csv_field(row, 'battery', 'batt', 'battery_level', 'battery_pct')
                    ),
                    'city': _get_csv_field(row, 'city', 'City', 'locality') or '',
                    'state': _get_csv_field(row, 'state', 'State', 'province', 'region', 'administrative_area') or '',
                    'country': _get_csv_field(row, 'country', 'Country', 'country_name') or '',
                    'country_code': _get_csv_field(row, 'country_code', 'countryCode', 'cc', 'iso_country') or '',
                }
            )
            count += 1
        except Exception as e:
            errors += 1
            if first_error is None:
                first_error = str(e)
            logger.warning(f"CSV import error on row {count + errors}: {e}")

    return JsonResponse(_finish_import(request.user, buf, errors, first_error))


@login_required
@require_http_methods(["POST"])
def import_gpx(request):
    """Import locations from GPX file."""
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({"error": "No file uploaded"}, status=400)
    err = _reject_oversize_upload(f)
    if err:
        return err

    import xml.etree.ElementTree as ET

    try:
        content = f.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        f.seek(0)
        content = f.read().decode('latin-1')

    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        return JsonResponse({"error": f"Invalid GPX XML: {e}"}, status=400)

    # Detect namespace from root element (supports GPX 1.0 and 1.1)
    root_tag = root.tag
    gpx_ns = ''
    if root_tag.startswith('{'):
        gpx_ns = root_tag.split('}')[0] + '}'

    device_id = request.POST.get('device_id', 'gpx-import')
    device, _ = Device.objects.get_or_create(
        user=request.user, device_id=device_id,
        defaults={'name': device_id}
    )
    buf = _ImportBuffer()

    count = 0
    errors = 0
    first_error = None

    def _find_points(tag):
        """Find elements by tag, trying detected namespace then bare tag."""
        if gpx_ns:
            pts = root.findall(f'.//{gpx_ns}{tag}')
            if pts:
                return pts
        return root.findall(f'.//{tag}')

    def _find_child(parent, tag):
        """Find child element, trying detected namespace then bare tag."""
        if gpx_ns:
            el = parent.find(f'{gpx_ns}{tag}')
            if el is not None:
                return el
        return parent.find(tag)

    # Collect track points, route points, and waypoints
    trkpts = list(_find_points('trkpt'))
    trkpts += list(_find_points('rtept'))
    trkpts += list(_find_points('wpt'))

    if not trkpts:
        return JsonResponse({
            "error": "No track points, route points, or waypoints found in GPX file",
            "imported": 0, "errors": 0,
        }, status=400)

    for pt in trkpts:
        try:
            lat = float(pt.get('lat'))
            lon = float(pt.get('lon'))

            time_el = _find_child(pt, 'time')
            ts = _parse_timestamp(time_el.text) if time_el is not None and time_el.text else None

            ele_el = _find_child(pt, 'ele')
            alt = float(ele_el.text) if ele_el is not None and ele_el.text else None

            buf.add(device=device, latitude=lat, longitude=lon, timestamp=ts,
                    altitude=alt)
            count += 1
        except Exception as e:
            errors += 1
            if first_error is None:
                first_error = str(e)
            logger.warning(f"GPX import error: {e}")

    return JsonResponse(_finish_import(request.user, buf, errors, first_error))


@login_required
@require_http_methods(["POST"])
def import_json(request):
    """Import locations from JSON (Google Takeout Location History or OwnTracks export)."""
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({"error": "No file uploaded"}, status=400)
    err = _reject_oversize_upload(f)
    if err:
        return err

    try:
        content = f.read().decode('utf-8-sig')
        data = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return JsonResponse({"error": f"Invalid JSON: {e}"}, status=400)

    override_device_id = request.POST.get('device_id', '').strip()
    devices = _ImportDeviceCache(request.user)
    buf = _ImportBuffer()
    count = 0
    errors = 0
    first_error = None

    def _import_one(lat, lon, ts, device_id_val, **kwargs):
        nonlocal count, errors, first_error
        try:
            if lat is None or lon is None:
                raise ValueError("Missing lat/lon")
            dev_id = override_device_id or device_id_val or 'json-import'
            buf.add(device=devices.get(dev_id), latitude=lat, longitude=lon,
                    timestamp=ts, **kwargs)
            count += 1
        except Exception as e:
            errors += 1
            if first_error is None:
                first_error = str(e)

    # Google Takeout Records format (new): {"locations": [...], "timelineObjects": [...]}
    # or {"semanticSegments": [...]}
    if isinstance(data, dict) and isinstance(data.get('locations'), list):
        for loc in data['locations']:
            if not isinstance(loc, dict):
                _import_one(None, None, None, None)
                continue
            lat = _takeout_coord(loc.get('latitudeE7') or loc.get('latitude'), 90)
            lon = _takeout_coord(loc.get('longitudeE7') or loc.get('longitude'), 180)
            ts_raw = loc.get('timestamp') or loc.get('timestampMs')
            ts = _parse_timestamp(ts_raw)
            _import_one(lat, lon, ts, 'google-takeout',
                        altitude=_safe_float(loc.get('altitude')),
                        accuracy=_safe_float(loc.get('accuracy') or loc.get('horizontalAccuracy')))

    # OwnTracks JSON array: [{"_type": "location", "lat": ..., "lon": ..., "tst": ...}, ...]
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        for loc in data:
            if not isinstance(loc, dict):
                _import_one(None, None, None, None)
                continue
            if loc.get('_type') == 'location' or ('lat' in loc and 'lon' in loc):
                lat = _safe_float(loc.get('lat') or loc.get('latitude'))
                lon = _safe_float(loc.get('lon') or loc.get('longitude'))
                ts_raw = loc.get('tst') or loc.get('timestamp') or loc.get('time')
                ts = _parse_timestamp(str(ts_raw)) if ts_raw else None
                device_id_val = str(loc.get('tid') or loc.get('device_id') or 'owntracks')
                _import_one(lat, lon, ts, device_id_val,
                            altitude=_safe_float(loc.get('alt') or loc.get('altitude')),
                            accuracy=_safe_float(loc.get('acc') or loc.get('accuracy')),
                            speed=_safe_float(loc.get('vel') or loc.get('speed')),
                            battery=_safe_float(loc.get('batt') or loc.get('battery')))
            elif 'latitude' in loc or 'lat' in loc:
                lat = _safe_float(loc.get('latitude') or loc.get('lat'))
                lon = _safe_float(loc.get('longitude') or loc.get('lon') or loc.get('lng'))
                ts = _parse_timestamp(str(loc.get('timestamp') or loc.get('time') or ''))
                _import_one(lat, lon, ts, 'json-import',
                            altitude=_safe_float(loc.get('altitude') or loc.get('alt')),
                            accuracy=_safe_float(loc.get('accuracy')),
                            speed=_safe_float(loc.get('speed')))
    else:
        return JsonResponse({"error": "Unrecognized JSON format. Expected Google Takeout {'locations':[...]} or OwnTracks array [{...}]."}, status=400)

    return JsonResponse(_finish_import(request.user, buf, errors, first_error))


def _takeout_coord(raw, limit):
    """A Takeout coordinate: E7 integers are scaled, decimals kept; None when
    unreadable (the row is then counted as an error, not a crash)."""
    val = _safe_float(raw)
    if val is None:
        return None
    return val / 1e7 if abs(val) > limit else val


def _parse_kml_upload(f, meta=None):
    """Parse an uploaded KML/KMZ (FlightRadar24, Google Earth, ...) into
    (lat, lon, coord_alt, ts, desc_alt, speed) tuples.

    Returns (points, None), or (None, error_response). Shared by the history
    import and the flight form's own KML upload, so both read a file the same
    way. Pass a dict as `meta` to also receive the flight details a
    Flightradar24 KML carries in its header (_fr24_kml_meta).
    """
    err = _reject_oversize_upload(f)
    if err:
        return None, err

    import xml.etree.ElementTree as ET
    import re as _re
    import zipfile as _zipfile
    import io as _io

    raw = f.read()
    # KMZ is a zip archive containing doc.kml (or the first *.kml entry).
    # Reading the entry is decompression, so it is capped at _KMZ_INFLATE_MAX
    # (declared size first, then the bytes actually read) — a small .kmz can
    # otherwise expand without limit.
    if f.name.lower().endswith('.kmz') or raw[:2] == b'PK':
        try:
            with _zipfile.ZipFile(_io.BytesIO(raw)) as zf:
                kml_names = [n for n in zf.namelist() if n.lower().endswith('.kml')]
                if not kml_names:
                    return None, JsonResponse({"error": "No .kml file found inside KMZ archive"}, status=400)
                # Prefer doc.kml; otherwise take the first one
                entry = next((n for n in kml_names if n.lower() == 'doc.kml'), kml_names[0])
                _info = zf.getinfo(entry)
                if _info.file_size > _KMZ_INFLATE_MAX:
                    return None, _too_large_once_inflated()
                # Read at most one byte past the cap rather than trusting the
                # declared size in the header.
                with zf.open(entry) as _kml:
                    raw = _kml.read(_KMZ_INFLATE_MAX + 1)
                if len(raw) > _KMZ_INFLATE_MAX:
                    return None, _too_large_once_inflated()
        except _zipfile.BadZipFile as e:
            return None, JsonResponse({"error": f"Invalid KMZ archive: {e}"}, status=400)

    try:
        content = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        content = raw.decode('latin-1')

    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        return None, JsonResponse({"error": f"Invalid KML XML: {e}"}, status=400)

    # Detect KML namespace from root element tag
    root_tag = root.tag
    kml_ns = ''
    if root_tag.startswith('{'):
        kml_ns = root_tag[:root_tag.index('}') + 1]

    GX_NS = '{http://www.google.com/kml/ext/2.2}'

    if meta is not None:
        # The <Document>'s own name + description: the first of each in
        # document order, before any Placemark's.
        doc_name = next((el.text for el in root.iter() if el.tag in (f'{kml_ns}name', 'name')), '') or ''
        doc_desc = next((el.text for el in root.iter() if el.tag in (f'{kml_ns}description', 'description')), '') or ''
        meta.update(_fr24_kml_meta(doc_name, doc_desc))

    def _ns(tag):
        """Try element search with detected KML namespace, then bare tag."""
        return f'{kml_ns}{tag}' if kml_ns else tag

    def _iter_either(parent, tag):
        """Iterate elements matching tag with or without KML namespace."""
        results = list(parent.iter(_ns(tag)))
        if not results and kml_ns:
            results = list(parent.iter(tag))
        return results

    def _parse_kml_coord(text):
        """Parse a single KML coordinate string: lon,lat[,alt] → (lat, lon, alt)."""
        parts = text.strip().split(',')
        if len(parts) < 2:
            return None
        lon = _safe_float(parts[0])
        lat = _safe_float(parts[1])
        alt = _safe_float(parts[2]) if len(parts) > 2 else None
        if lat is None or lon is None:
            return None
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            return None
        return lat, lon, alt

    points = []  # list of (lat, lon, alt_or_None, ts_or_None)

    def _parse_fr24_description(text):
        """Extract altitude (m) and speed (m/s) from FlightRadar24 CDATA HTML.

        FR24 embeds these as labelled <span> pairs inside the description, e.g.:
          <b>Altitude:</b> <span>35000 ft</span>
          <b>Speed:</b>    <span>450 kt</span>
        """
        if not text:
            return None, None
        alt_m = None
        speed_ms = None
        # FR24 wraps the label in its own span — `<span><b>Altitude:</b></span>
        # <span>35,975 ft</span>` — so the value follows any run of tags, not
        # one closing tag. Requiring exactly one (as this used to) matched
        # nothing, and every FR24 point lost its altitude and speed.
        alt_match = _re.search(
            r'Altitude:?\s*(?:<[^>]+>\s*)*([\d.,]+)\s*ft\b', text, _re.IGNORECASE
        )
        if alt_match:
            ft = _safe_float(alt_match.group(1).replace(',', ''))
            if ft is not None:
                alt_m = ft / 3.28084
        speed_match = _re.search(
            r'Speed:?\s*(?:<[^>]+>\s*)*([\d.,]+)\s*kt\b', text, _re.IGNORECASE
        )
        if speed_match:
            kt = _safe_float(speed_match.group(1).replace(',', ''))
            if kt is not None:
                speed_ms = kt * 0.514444
        return alt_m, speed_ms

    # Points are (lat, lon, coord_alt, ts, desc_alt, speed).
    # desc_alt wins over coord_alt when present (FR24 reports ft in description;
    # coord alt may be 0 for all points). speed is None for non-FR24 sources.

    # Strategy 1: gx:Track (Google Earth track exports).
    # Direct children alternate between <when> and <gx:coord> in order.
    for track in root.iter(f'{GX_NS}Track'):
        children = list(track)
        whens = [el.text for el in children
                 if el.tag == _ns('when') or el.tag == 'when']
        coords = [el.text for el in children if el.tag == f'{GX_NS}coord']
        for w, c in zip(whens, coords):
            if not c:
                continue
            parsed = _parse_kml_coord(c)
            if parsed:
                points.append((*parsed, _parse_timestamp(w) if w else None, None, None))

    # Strategy 2: <Placemark><Point><coordinates> with optional <TimeStamp><when>.
    # FlightRadar24 uses this format with speed/altitude in the <description> CDATA.
    if not points:
        for pm in _iter_either(root, 'Placemark'):
            ts = None
            for ts_el in _iter_either(pm, 'when'):
                ts = _parse_timestamp(ts_el.text)
                break
            desc_alt, speed = None, None
            for desc_el in _iter_either(pm, 'description'):
                desc_alt, speed = _parse_fr24_description(desc_el.text or '')
                break
            for pt in _iter_either(pm, 'Point'):
                for coord_el in _iter_either(pt, 'coordinates'):
                    if coord_el.text:
                        parsed = _parse_kml_coord(coord_el.text.strip())
                        if parsed:
                            points.append((*parsed, ts, desc_alt, speed))

    # Strategy 3: <LineString><coordinates> — space-separated lon,lat[,alt] tuples,
    # no per-point timestamps. Spread across LineStrings (e.g. route exports).
    if not points:
        for ls in _iter_either(root, 'LineString'):
            for coord_el in _iter_either(ls, 'coordinates'):
                if not coord_el.text:
                    continue
                for token in _re.split(r'\s+', coord_el.text.strip()):
                    token = token.strip()
                    if not token:
                        continue
                    parsed = _parse_kml_coord(token)
                    if parsed:
                        points.append((*parsed, None, None, None))

    if not points:
        return None, JsonResponse(
            {"error": "No track points found in KML file", "imported": 0, "errors": 0},
            status=400,
        )
    return points, None


def _fr24_kml_meta(name, desc):
    """The flight details in a Flightradar24 KML's header, as Flight fields.

    FR24 names the document `IB342/IBE03CY` (flight / callsign) and puts an
    HTML card in its description: airline, departure/arrival airport links,
    STD/ATD/STA/ATA (and ETA) in UTC, aircraft type and registration. Anything
    not found is simply absent. Times are aware UTC datetimes.
    """
    import re as _re
    out = {}
    num = (name or '').split('/')[0].strip().upper().replace(' ', '')
    if _FLIGHT_NO_RE.match(num):
        out['flight_number'] = num
    if not desc or 'flightradar24' not in desc.lower():
        return out
    m = _re.search(r'</span>\s*/\s*[A-Z0-9]+\s*<br\s*/?>\s*([^<]+?)\s*</div>', desc)
    if m:
        out['airline_name'] = m.group(1).strip()[:120]
    m = _re.search(r'/airport/([a-z0-9]{3})/departures', desc, _re.I)
    if m:
        out['dep_iata'] = m.group(1).upper()
    m = _re.search(r'/airport/([a-z0-9]{3})/arrivals', desc, _re.I)
    if m:
        out['arr_iata'] = m.group(1).upper()
    fields = {('Scheduled', 'Departure'): 'sched_dep', ('Actual', 'Departure'): 'actual_dep',
              ('Scheduled', 'Arrival'): 'sched_arr', ('Actual', 'Arrival'): 'actual_arr'}
    for kind, leg, when in _re.findall(
            r'title="(Scheduled|Actual|Estimated) Time of (Departure|Arrival)"[^>]*>[^<]*</span>\s*'
            r'<span title="(\d{4}-\d{2}-\d{2} \d{2}:\d{2})"', desc):
        key = fields.get((kind, leg))
        if key:
            try:
                out[key] = datetime.strptime(when, '%Y-%m-%d %H:%M').replace(tzinfo=dt_timezone.utc)
            except ValueError:
                pass
    m = _re.search(r'Aircraft\s*<span[^>]*>\(([A-Z0-9]{2,4})\)</span>\s*<br\s*/?>\s*<span[^>]*>([^<]+)</span>', desc)
    if m:
        out['aircraft_type'] = m.group(1)
        out['aircraft_model'] = m.group(2).strip()[:120]
    m = _re.search(r'/reg/[^"]+"[^>]*>\s*([A-Z0-9-]{3,10})\s*</a>', desc, _re.I)
    if m:
        out['registration'] = m.group(1).upper()
    return out


def _parse_track_csv(f):
    """A track CSV as the same point tuples _parse_kml_upload returns.

    Flightradar24's CSV export is `Timestamp,UTC,Callsign,Position,Altitude,
    Speed,Direction`, with Position a quoted "lat,lon" pair, altitude in feet
    and speed in knots. Anything else goes through the location importer's
    column aliases (lat/lon/time/altitude/speed).
    """
    err = _reject_oversize_upload(f)
    if err:
        return None, err
    raw = f.read()
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('latin-1')
    reader = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower() for h in (reader.fieldnames or []) if h}
    fr24 = 'position' in headers
    points = []
    for row in reader:
        if fr24:
            pos = (_get_csv_field(row, 'Position') or '').split(',')
            lat = _safe_float(pos[0]) if len(pos) == 2 else None
            lon = _safe_float(pos[1]) if len(pos) == 2 else None
            ts = _parse_timestamp(_get_csv_field(row, 'UTC'))
            if ts is None:
                # The unix column, through the same parser so a junk or huge
                # value is skipped rather than overflowing into a 500.
                ts = _parse_timestamp(_get_csv_field(row, 'Timestamp'))
            ft = _safe_float(_get_csv_field(row, 'Altitude'))
            kt = _safe_float(_get_csv_field(row, 'Speed'))
            alt = ft / 3.28084 if ft is not None else None
            speed = kt * 0.514444 if kt is not None else None
        else:
            lat = _safe_float(_get_csv_field(row, 'latitude', 'lat', 'y'))
            lon = _safe_float(_get_csv_field(row, 'longitude', 'lng', 'lon', 'long', 'x'))
            ts = _parse_timestamp(_get_csv_field(row, 'timestamp', 'time', 'datetime', 'utc', 'date'))
            alt = _safe_float(_get_csv_field(row, 'altitude', 'alt', 'elevation', 'ele'))
            speed = _safe_float(_get_csv_field(row, 'speed', 'velocity', 'ground_speed'))
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        points.append((lat, lon, None, ts, alt, speed))
    if not points:
        return None, JsonResponse({'error': 'No track points found in that CSV. It needs latitude and '
                                            'longitude columns (or Flightradar24\'s Position).'}, status=400)
    return points, None


def _read_track_upload(f):
    """(points, meta, error_response) for an uploaded KML, KMZ or CSV track.
    `meta` is what a Flightradar24 KML's header says about the flight."""
    name = (getattr(f, 'name', '') or '').lower()
    head = f.read(512)
    f.seek(0)
    if name.endswith('.csv') or (b'<' not in head and b',' in head):
        points, err = _parse_track_csv(f)
        return points, {}, err
    meta = {}
    points, err = _parse_kml_upload(f, meta=meta)
    return points, meta, err


def _attach_track_file(user, f, points, meta):
    """Store an uploaded flight track and make it this flight's recording.

    Fills only blank fields from a Flightradar24 header, and warns instead
    when the file is for a different route. Returns the response payload.
    """
    from . import flight_detect
    if not flight_detect.matches_points(f, [(p[3], p[0], p[1]) for p in points if p[3]]):
        return {'flight': _flight_payload(f), 'imported': 0, 'errors': 0, 'filled': [],
                'warning': "Nothing was imported: the file's points don't line up with this flight's "
                           "airports and times."}
    device, _ = Device.objects.get_or_create(
        user=user, device_id=_FLIGHT_KML_DEVICE, defaults={'name': 'Imported flight tracks'})
    count, errors, _first = _store_kml_points(user, device, points)
    _bust_user_cache(user.id)
    filled, mismatch = [], None
    if meta.get('dep_iata') and meta.get('arr_iata') and \
            (meta['dep_iata'], meta['arr_iata']) != (f.dep_iata, f.arr_iata):
        mismatch = f"This file is for {meta['dep_iata']} → {meta['arr_iata']}, not {f.dep_iata} → {f.arr_iata}."
    else:
        for field in ('flight_number', 'airline_name', 'aircraft_model', 'registration',
                      'sched_dep', 'sched_arr', 'actual_dep', 'actual_arr'):
            if meta.get(field) and not getattr(f, field):
                setattr(f, field, meta[field])
                filled.append(field)
        if filled:
            f.save()
    _match_flight_track(f, force=True)
    f.refresh_from_db()
    return {'flight': _flight_payload(f), 'imported': count, 'errors': errors,
            'filled': filled, 'warning': mismatch}


def _store_kml_points(user, device, points):
    """Save parsed KML points under `device`. Returns (count, errors, first_error)."""
    buf = _ImportBuffer()
    count = 0
    errors = 0
    first_error = None

    for lat, lon, coord_alt, ts, desc_alt, speed in points:
        # Prefer description altitude (ft→m) over the coordinate field, which
        # FlightRadar24 leaves as 0 for every point even during cruise.
        alt = desc_alt if desc_alt is not None else coord_alt
        try:
            buf.add(device=device, latitude=lat, longitude=lon,
                    timestamp=ts, altitude=alt, speed=speed)
            count += 1
        except Exception as e:
            errors += 1
            if first_error is None:
                first_error = str(e)
            logger.warning(f"KML import error: {e}")
    result = _finish_import(user, buf, errors, first_error)
    return result['imported'], result['errors'], result.get('first_error')


@login_required
@require_http_methods(["POST"])
def import_kml(request):
    """Import locations from KML file (FlightRadar24, Google Earth, etc.)."""
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({"error": "No file uploaded"}, status=400)
    meta = {}
    points, err = _parse_kml_upload(f, meta=meta)
    if err:
        return err
    device_id = request.POST.get('device_id', '')
    name = device_id
    if not device_id:
        # A Flightradar24 KML (its header names the flight) is somebody's flight path, not
        # the user on the ground: file it under the imported-flight-tracks device so no
        # ground-visit aggregate reads it (flight_points.py). Anything else keeps its old home.
        if meta.get('flight_number') or (meta.get('dep_iata') and meta.get('arr_iata')):
            device_id, name = FLIGHT_KML_DEVICE, 'Imported flight tracks'
        else:
            device_id = name = 'kml-import'
    device, _ = Device.objects.get_or_create(
        user=request.user, device_id=device_id,
        defaults={'name': name}
    )
    count, errors, first_error = _store_kml_points(request.user, device, points)
    result = {"status": "ok", "imported": count, "errors": errors}
    if first_error and errors > 0:
        result["first_error"] = first_error
    return JsonResponse(result)


# ---------------------------------------------------------------------------
# API Keys Management
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def create_api_key(request):
    name = request.POST.get('name', 'My Device')
    api_key = APIKey(user=request.user, name=name)
    api_key.save()
    _log_action(request, 'api_key_create', description=name[:200])
    return JsonResponse({"status": "ok", "key": api_key.key, "name": api_key.name, "id": api_key.id})


@login_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
def app_api_key(request):
    """Return the caller's single app tracking key, creating one only if absent.

    Idempotent by design: the mobile app calls this to obtain the one durable
    key it pushes locations with. Logging in repeatedly therefore never spawns
    duplicate keys — there is just one, and it works forever (keys don't expire).
    Reuses the oldest active key if any already exist (e.g. created via the web)."""
    err = _require_api_intent(request)
    if err:
        return err
    # Never a hardware tracker's key: unpairing the tracker deletes its key,
    # which would silently stop a phone that had adopted it from tracking.
    api_key = (
        APIKey.objects.filter(user=request.user, is_active=True, hardware_tracker__isnull=True)
        .order_by('created_at')
        .first()
    )
    if api_key is None:
        api_key = APIKey(user=request.user, name="Roamly Android")
        api_key.save()
    return JsonResponse({"status": "ok", "key": api_key.key, "name": api_key.name, "id": api_key.id})


@login_required
@require_http_methods(["POST", "DELETE"])
def delete_api_key(request, key_id):
    api_key = get_object_or_404(APIKey, id=key_id, user=request.user)
    key_name = api_key.name
    api_key.delete()
    _log_action(request, 'api_key_delete', description=(key_name or '')[:200])
    return JsonResponse({"status": "ok"})


@login_required
@require_http_methods(["POST"])
def rename_api_key(request, key_id):
    api_key = get_object_or_404(APIKey, id=key_id, user=request.user)
    name = (request.POST.get('name') or '').strip()
    if not name:
        return JsonResponse({"error": "Name cannot be empty"}, status=400)
    api_key.name = name[:100]
    api_key.save(update_fields=['name'])
    return JsonResponse({"status": "ok", "name": api_key.name})


# ---------------------------------------------------------------------------
# Devices Management
# ---------------------------------------------------------------------------

@login_required
def devices_api(request):
    """Get list of user's devices."""
    devices = Device.objects.filter(user=request.user).order_by('-created_at')
    return JsonResponse({
        "devices": [
            {
                "id": d.id,
                "device_id": d.device_id,
                "name": d.name or d.device_id,
            }
            for d in devices
        ]
    })


# ---------------------------------------------------------------------------
# Account / Danger zone
# ---------------------------------------------------------------------------

def _require_destructive_reauth(request, body, phrase):
    """Gate an irreversible deletion behind password + 2FA + a typed phrase.

    Deleting a location history is not undoable and not recoverable: these rows
    are the primary record, there is no trash for a bulk delete, and the only
    copy is whatever backup the user happens to have taken. It was previously
    one click of a confirm dialog away, with no re-authentication at all — so an
    unattended session or a stray click was enough.

    Three checks, each catching something the others do not:

    * **the account password**, which re-proves it is the account owner and not
      whoever walked up to an open laptop. (This is the same reasoning behind
      totp/disable/ requiring a password rather than a code.)
    * **a TOTP code when 2FA is on**, via the login path's own
      _verify_totp_or_backup so a backup code works too and the logic cannot
      drift. Skipped entirely when 2FA is off — nobody is locked out of their
      own account.
    * **a typed phrase**, which is the only one of the three that defends
      against the actual common case: meaning to delete a week and deleting
      everything.

    Returns an error response, or None to proceed.
    """
    user = request.user
    typed = str(body.get('confirm_text') or '').strip()
    if typed != phrase:
        return JsonResponse(
            {'error': f'Type "{phrase}" exactly to confirm.', 'need': 'confirm_text'},
            status=400)

    return _require_password_and_2fa(user, body)


def _require_password_and_2fa(user, body):
    """The account password, then a TOTP or backup code when 2FA is on.
    Returns an error response naming the missing piece ('need'), or None."""
    password = str(body.get('password') or '')
    if not password or not user.check_password(password):
        return JsonResponse({'error': 'That password is not correct.', 'need': 'password'},
                            status=403)

    profile = UserProfile.objects.filter(user=user).first()
    if profile and profile.totp_enabled:
        code = str(body.get('totp_code') or '').strip()
        if not code:
            return JsonResponse(
                {'error': 'Enter a code from your authenticator app.', 'need': 'totp_code'},
                status=403)
        if not _verify_totp_or_backup(profile, code):
            return JsonResponse({'error': 'That code is not valid.', 'need': 'totp_code'},
                                status=403)
    return None


@login_required
def delete_data_preview_api(request):
    """How many points a given range would delete, and over what dates.

    So the confirmation can say what will actually happen rather than asking the
    user to take "all time" on trust.
    """
    range_val = request.GET.get('range', 'all')
    qs = Location.objects.filter(device__user=request.user)
    if range_val != 'all':
        try:
            days = int(range_val)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid range'}, status=400)
        qs = qs.filter(timestamp__gte=timezone.now() - timedelta(days=days))
    agg = qs.aggregate(n=Count('id'), first=Min('timestamp'), last=Max('timestamp'))
    return JsonResponse({
        'count': agg['n'] or 0,
        'first': agg['first'].isoformat() if agg['first'] else None,
        'last': agg['last'].isoformat() if agg['last'] else None,
    })


@login_required
@require_http_methods(["POST"])
def delete_location_data(request):
    """Delete location data for the authenticated user within a time range."""
    try:
        body = _json_object(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    range_val = body.get("range", "all")
    if _rate_limited(request, 'destructive', 5, 900, identifier=str(request.user.id)):
        return JsonResponse({"error": "Too many attempts. Please wait a few minutes."}, status=429)
    err = _require_destructive_reauth(request, body, 'DELETE MY DATA')
    if err:
        return err

    locations = Location.objects.filter(device__user=request.user)

    if range_val != "all":
        try:
            days = int(range_val)
        except (ValueError, TypeError):
            return JsonResponse({"error": "Invalid range"}, status=400)
        cutoff = timezone.now() - timedelta(days=days)
        locations = locations.filter(timestamp__gte=cutoff)

    count, _ = locations.delete()
    if count:
        # The single-point delete busts the cache; this one never did, so the
        # map, stats and visits went on showing the deleted history.
        _bust_user_cache(request.user.id, force_slow=True)
        try:
            from .stats_tasks import start_stats_compute
            start_stats_compute(request.user.id)
        except Exception:
            logger.exception('Stats recompute after a data delete failed to start')
    _log_action(request, 'delete_data', description=f"range={range_val}, deleted={count}")
    return JsonResponse({"status": "ok", "deleted": count})


@login_required
@csrf_exempt
@require_http_methods(["DELETE"])
def delete_location(request, location_id):
    """Delete a single location point."""
    err = _require_api_intent(request)
    if err:
        return err
    deleted, _ = Location.objects.filter(
        id=location_id, device__user=request.user
    ).delete()
    if not deleted:
        return JsonResponse({"error": "Not found"}, status=404)
    _bust_user_cache(request.user.id)
    return JsonResponse({"status": "ok"})


@login_required
@require_http_methods(["POST"])
def delete_account(request):
    """Delete the user's account and all associated data."""
    user = request.user
    try:
        body = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        body = request.POST
    if not isinstance(body, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    if _rate_limited(request, 'destructive', 5, 900, identifier=str(user.id)):
        return JsonResponse({"error": "Too many attempts. Please wait a few minutes."}, status=429)
    # The phrase is the username: an account deletion should be impossible to
    # trigger by muscle memory on the wrong tab.
    err = _require_destructive_reauth(request, body, user.username)
    if err:
        return err
    username = user.username
    # Log with user=None (the row must outlive the account) before deletion, so
    # the async writer doesn't insert a now-dangling FK after the user is gone.
    _log_action(request, 'delete_account', description=f"username={username}", user=False)
    logout(request)
    delete_user_and_media(user)
    return JsonResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

_CLUSTER_MAX_DEG = 1.0  # ~111 km — POIs within this spread share one bbox query


def _cluster_pois(pois):
    """Group POIs into geographic clusters so each cluster fits within _CLUSTER_MAX_DEG degrees.

    Reduces the number of Location DB queries from one-per-POI down to one-per-cluster.
    """
    clusters = []
    for poi in sorted(pois, key=lambda p: (p.latitude, p.longitude)):
        for cluster in clusters:
            lats = [p.latitude for p in cluster]
            lngs = [p.longitude for p in cluster]
            if (max(max(lats), poi.latitude) - min(min(lats), poi.latitude) <= _CLUSTER_MAX_DEG
                    and max(max(lngs), poi.longitude) - min(min(lngs), poi.longitude) <= _CLUSTER_MAX_DEG):
                cluster.append(poi)
                break
        else:
            clusters.append([poi])
    return clusters


def _search_local_pois(query, user_locations_qs, radius_m=150):
    """Search POIs against user history. Uses pre-computed Visit table when
    available (fast); falls back to on-the-fly proximity scan otherwise."""
    from rapidfuzz import fuzz as _fuzz
    from django.db.models import Q

    query = query.strip()
    if not query:
        return []
    q_lower = query.lower()
    _FUZZY_THRESHOLD = 65

    uid_row = user_locations_qs.values('device__user_id').first()
    if not uid_row:
        return []
    user_id = uid_row['device__user_id']

    # --- Fast path: pre-computed Visit table ---
    from .models import Visit
    words = [w for w in query.split() if len(w) >= 4]
    vfilter = Q(poi__name__icontains=query)
    for w in words:
        vfilter |= Q(poi__name__icontains=w[:4])

    visits = list(
        Visit.objects.filter(vfilter, device__user_id=user_id, poi__isnull=False)
        .select_related('poi')
        .order_by('poi_id', 'start_time')
    )

    has_any_visits = visits or Visit.objects.filter(device__user_id=user_id).exists()

    if visits:
        # Score POI names with fuzzy matching
        poi_scores = {}
        for v in visits:
            if v.poi_id not in poi_scores:
                sc = _fuzz.token_set_ratio(q_lower, v.poi.name.lower())
                poi_scores[v.poi_id] = (sc, v.poi)

        matching_ids = {pid for pid, (sc, _) in poi_scores.items() if sc >= _FUZZY_THRESHOLD}
        if matching_ids:
            from collections import defaultdict
            poi_days = defaultdict(lambda: defaultdict(lambda: {'count': 0, 'time_spent': 0.0}))
            for v in visits:
                if v.poi_id not in matching_ids:
                    continue
                date_str = timezone.localtime(v.start_time).date().isoformat()
                dur = (v.end_time - v.start_time).total_seconds()
                poi_days[v.poi_id][date_str]['count'] += v.point_count
                poi_days[v.poi_id][date_str]['time_spent'] += dur

            results = []
            for poi_id, days in poi_days.items():
                sc, poi = poi_scores[poi_id]
                day_list = [
                    {'date': d, 'count': s['count'], 'time_spent': int(s['time_spent'])}
                    for d, s in days.items() if s['time_spent'] >= 300
                ]
                if not day_list:
                    continue
                day_list.sort(key=lambda d: d['date'], reverse=True)
                total_time = sum(d['time_spent'] for d in day_list)
                total_pts = sum(d['count'] for d in day_list)
                display = f"{poi.name}, {poi.address}" if poi.address else poi.name
                rank = 0 if (sc == 100 and poi.name.lower() == q_lower) else (1 if sc >= 85 else 2)
                results.append({
                    'place_name': display,
                    'lat': poi.latitude,
                    'lng': poi.longitude,
                    'days': day_list,
                    'total_points': total_pts,
                    '_sort': (rank, -total_time, -total_pts, display),
                })
            results.sort(key=lambda r: r['_sort'])
            for r in results:
                r.pop('_sort', None)
            return results

    # --- Fallback: on-the-fly proximity scan (used before visit computation runs) ---
    if has_any_visits:
        # Visit computation has run but returned nothing for this query.
        return []

    # No visits at all yet — scan location history directly.
    cfilter = Q(name__icontains=query)
    for w in words:
        cfilter |= Q(name__icontains=w[:4])
    candidates = list(POI.objects.filter(cfilter).distinct()[:400])
    if not candidates:
        return []

    scored = [(s, p) for p in candidates
              for s in [_fuzz.token_set_ratio(q_lower, p.name.lower())]
              if s >= _FUZZY_THRESHOLD]
    if not scored:
        return []
    scored.sort(key=lambda x: -x[0])
    matching_pois = [p for _, p in scored]
    for sc, p in scored:
        p.match_rank = 0 if (sc == 100 and p.name.lower() == q_lower) else (1 if sc >= 85 else 2)

    if not matching_pois:
        return []

    delta = radius_m / 111000.0
    results = []

    for cluster in _cluster_pois(matching_pois):
        min_lat = min(p.latitude for p in cluster) - delta
        max_lat = max(p.latitude for p in cluster) + delta
        min_lng = min(p.longitude for p in cluster) - delta
        max_lng = max(p.longitude for p in cluster) + delta

        # One query per cluster instead of one per POI.
        bbox_locs = list(
            user_locations_qs.filter(
                latitude__gte=min_lat, latitude__lte=max_lat,
                longitude__gte=min_lng, longitude__lte=max_lng,
            ).order_by('timestamp').values(
                'timestamp', 'latitude', 'longitude', 'city', 'state', 'device__name'
            )
        )

        if not bbox_locs:
            continue

        for poi in cluster:
            nearby = [
                loc for loc in bbox_locs
                if abs(loc['latitude'] - poi.latitude) <= delta
                and abs(loc['longitude'] - poi.longitude) <= delta
            ]
            if not nearby:
                continue

            day_data = _group_by_day_dicts(nearby)
            day_data = [d for d in day_data if d['time_spent'] >= 300]
            if not day_data:
                continue

            total_points = sum(d['count'] for d in day_data)
            total_time_spent = sum(d['time_spent'] for d in day_data)
            display = f"{poi.name}, {poi.address}" if poi.address else poi.name
            results.append({
                'place_name': display,
                'lat': poi.latitude,
                'lng': poi.longitude,
                'days': day_data,
                'total_points': total_points,
                'total_time_spent': total_time_spent,
                'match_rank': poi.match_rank,
            })

    results.sort(
        key=lambda r: (r['match_rank'], -r['total_time_spent'], -r['total_points'], r['place_name'])
    )
    for r in results:
        r.pop('total_time_spent', None)
        r.pop('match_rank', None)
    return results


def _find_nearby_locations(base_qs, lat, lng, radius_m):
    """Filter a Location queryset to points within radius_m of (lat, lng).

    __dwithin, not __distance_lte. Django maps distance_lte to
    ``ST_Distance(a, b) <= x``, and PostGIS cannot use a GiST index for
    ST_Distance — only ST_DWithin is index-accelerated. So the old form was a
    sequential scan of the user's whole history computing a spheroid distance
    per row, and this helper has eight call sites, several of them inside a loop
    over the user's custom places: the yearly overview alone ran ~20 full-history
    scans in one request.

    Location.location is a geography column, so ST_DWithin's third argument is
    already metres — which is exactly what D(m=...) yields.
    """
    if HAS_POSTGIS and Point:
        from django.contrib.gis.measure import D
        ref = Point(lng, lat, srid=4326)
        return base_qs.filter(location__dwithin=(ref, D(m=radius_m)))
    else:
        delta = radius_m / 111000.0
        return base_qs.filter(
            latitude__gte=lat - delta, latitude__lte=lat + delta,
            longitude__gte=lng - delta, longitude__lte=lng + delta,
        )


_DAY_GAP_CAP_S = 600  # below this a gap is ordinary sampling, not a tracking hole


def _calc_dwell_time(qs, max_gap=_DAY_GAP_CAP_S):
    """Dwell time from a queryset already scoped to one place's radius.

    A gap under `max_gap` is ordinary sampling and counts in full. A longer one
    used to be dropped outright on the assumption the user left and came back —
    but every point here is inside the place, so a hole between two of them is
    tracking that stopped and resumed on the spot, not a departure. That is
    `credit_gap_in_place`'s job; the caller must keep this queryset
    place-scoped for it to hold.
    """
    timestamps = list(qs.order_by('timestamp').values_list('timestamp', flat=True))
    if len(timestamps) < 2:
        return 0
    total = 0
    for i in range(1, len(timestamps)):
        total += credit_gap_in_place(
            (timestamps[i] - timestamps[i - 1]).total_seconds(), max_gap)
    return int(total)


def _group_by_day(qs, in_place=False):
    """Group a Location queryset by date, returning summary dicts.

    `in_place` says the queryset is already scoped to one place's radius, so a
    long hole between two of its points is a phone that was off rather than a
    trip away — see `credit_gap_in_place`. Left false (a text or date search,
    where the day's points can be anywhere) the two ends of a long gap have to
    earn the credit on distance.
    """
    by_day = {}

    rows = qs.order_by('timestamp').values_list(
        'timestamp', 'city', 'state', 'device__name', 'latitude', 'longitude'
    )

    for ts, city, state, device_name, lat, lon in rows.iterator(chunk_size=5000):
        day_str = timezone.localtime(ts).date().isoformat()
        day = by_day.get(day_str)
        if day is None:
            day = {
                'date': day_str,
                'count': 0,
                'first_ts': ts,
                'last_ts': ts,
                'time_spent': 0,
                'cities_set': set(),
                'cities': [],
                'devices_set': set(),
                'devices': [],
                'prev_ts': None,
                'prev_pos': None,
            }
            by_day[day_str] = day

        day['count'] += 1
        day['last_ts'] = ts

        if day['prev_ts'] is not None:
            gap = (ts - day['prev_ts']).total_seconds()
            if in_place:
                day['time_spent'] += credit_gap_in_place(gap, _DAY_GAP_CAP_S)
            else:
                pl = day['prev_pos']
                day['time_spent'] += credit_gap(
                    gap, _DAY_GAP_CAP_S, pl[0] if pl else None,
                    pl[1] if pl else None, lat, lon)
        day['prev_ts'] = ts
        day['prev_pos'] = (lat, lon)

        city_key = (city or '', state or '')
        if city and city_key not in day['cities_set'] and len(day['cities']) < 5:
            day['cities_set'].add(city_key)
            day['cities'].append({'city': city, 'state': state or ''})

        if device_name and device_name not in day['devices_set'] and len(day['devices']) < 5:
            day['devices_set'].add(device_name)
            day['devices'].append(device_name)

    result = []
    for day_str in sorted(by_day.keys(), reverse=True)[:100]:
        day = by_day[day_str]
        result.append({
            'date': day['date'],
            'count': day['count'],
            'first_ts': day['first_ts'].isoformat() if day['first_ts'] else None,
            'last_ts': day['last_ts'].isoformat() if day['last_ts'] else None,
            'time_spent': day['time_spent'],
            'cities': day['cities'],
            'devices': day['devices'],
        })
    return result


def _compute_day_detail(user, date_str, tz_offset=0):
    """Everything recorded on one local calendar day: every city/state/country,
    named POIs, custom places entered, distance, and the active time range.
    Read-only; used by the AI `get_day_detail` tool so it can name specific stops
    rather than only a state-level match. ``tz_offset`` (browser minutes) bounds
    the day to the user's local midnight rather than the server's UTC day."""
    try:
        d = date.fromisoformat(str(date_str))
    except (ValueError, TypeError):
        return {"error": "date must be YYYY-MM-DD"}

    start, end = _journal_day_bounds(d, tz_offset)
    base = Location.objects.filter(device__user=user, timestamp__gte=start, timestamp__lte=end)
    total = base.count()
    if not total:
        return {"date": str(date_str), "point_count": 0,
                "note": "No location points were recorded that day."}

    first = base.order_by('timestamp').values_list('timestamp', flat=True).first()
    last = base.order_by('-timestamp').values_list('timestamp', flat=True).first()

    # order_by() on each: Location's Meta.ordering ['-timestamp'] otherwise leaks
    # into these DISTINCTs (timestamp forced into the SELECT), breaking them — the
    # .distinct()[:50] ones in particular would return duplicate, incomplete rows.
    cities = [
        {"city": r['city'], "state": r['state'], "country": r['country']}
        for r in base.exclude(city='').order_by().values('city', 'state', 'country').distinct()[:50]
    ]
    states = sorted({s for s in base.exclude(state='').order_by().values_list('state', flat=True).distinct()})[:50]
    countries = sorted({c for c in base.exclude(country='').order_by().values_list('country', flat=True).distinct()})
    pois = [p for p in base.filter(poi__isnull=False).order_by().values_list('poi__name', flat=True).distinct()[:50] if p]

    # Custom places whose geofence contains any of the day's points.
    custom = [p.name for p in CustomPlace.objects.filter(user=user)
              if _find_nearby_locations(base, p.latitude, p.longitude, p.radius_m).exists()]

    distance = _compute_distance_from_qs(base)
    return {
        "date": str(date_str),
        "point_count": total,
        "first_ts": first.isoformat() if first else None,
        "last_ts": last.isoformat() if last else None,
        "distance_km": distance.get("total_km", 0),
        "cities": cities,
        "states": states,
        "countries": countries,
        "pois": pois,
        "custom_places": custom,
    }


def _group_by_day_dicts(locs):
    """Like _group_by_day but takes a pre-fetched list of dicts (sorted by timestamp).

    Used by _search_local_pois so no extra DB query is needed per POI — and
    therefore always place-scoped, so it credits a hole the way `in_place`
    does.
    """
    by_day = {}
    for loc in locs:
        ts = loc['timestamp']
        day_str = timezone.localtime(ts).date().isoformat()
        day = by_day.get(day_str)
        if day is None:
            day = {
                'date': day_str,
                'count': 0,
                'first_ts': ts,
                'last_ts': ts,
                'time_spent': 0,
                'cities_set': set(),
                'cities': [],
                'devices_set': set(),
                'devices': [],
                'prev_ts': None,
            }
            by_day[day_str] = day

        day['count'] += 1
        day['last_ts'] = ts

        if day['prev_ts'] is not None:
            day['time_spent'] += credit_gap_in_place(
                (ts - day['prev_ts']).total_seconds(), _DAY_GAP_CAP_S)
        day['prev_ts'] = ts

        city = loc.get('city') or ''
        state = loc.get('state') or ''
        device_name = loc.get('device__name') or ''

        city_key = (city, state)
        if city and city_key not in day['cities_set'] and len(day['cities']) < 5:
            day['cities_set'].add(city_key)
            day['cities'].append({'city': city, 'state': state})

        if device_name and device_name not in day['devices_set'] and len(day['devices']) < 5:
            day['devices_set'].add(device_name)
            day['devices'].append(device_name)

    result = []
    for day_str in sorted(by_day.keys(), reverse=True)[:100]:
        day = by_day[day_str]
        result.append({
            'date': day['date'],
            'count': day['count'],
            'first_ts': day['first_ts'].isoformat() if day['first_ts'] else None,
            'last_ts': day['last_ts'].isoformat() if day['last_ts'] else None,
            'time_spent': day['time_spent'],
            'cities': day['cities'],
            'devices': day['devices'],
        })
    return result


def _parse_date_search_query(query):
    """Parse common date query formats into [start, end) datetimes."""
    text = (query or '').strip()
    if not text:
        return None

    lower = text.lower()
    now = timezone.now()

    if lower == 'today':
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return {'start': start, 'end': end, 'kind': 'day'}

    if lower == 'yesterday':
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=1)
        return {'start': start, 'end': end, 'kind': 'day'}

    day_formats = [
        '%Y-%m-%d',
        '%Y/%m/%d',
        '%b %d %Y',
        '%B %d %Y',
    ]
    month_formats = [
        '%Y-%m',
        '%Y/%m',
        '%b %Y',
        '%B %Y',
    ]

    for fmt in day_formats:
        try:
            d = datetime.strptime(text, fmt)
            start = aware_local(datetime(d.year, d.month, d.day, 0, 0, 0))
            end = start + timedelta(days=1)
            return {'start': start, 'end': end, 'kind': 'day'}
        except ValueError:
            continue

    for fmt in month_formats:
        try:
            d = datetime.strptime(text, fmt)
            start = aware_local(datetime(d.year, d.month, 1, 0, 0, 0))
            if d.month == 12:
                end = aware_local(datetime(d.year + 1, 1, 1, 0, 0, 0))
            else:
                end = aware_local(datetime(d.year, d.month + 1, 1, 0, 0, 0))
            return {'start': start, 'end': end, 'kind': 'month'}
        except ValueError:
            continue

    if text.isdigit() and len(text) == 4:
        year = int(text)
        if 1900 <= year <= 2100:
            start = aware_local(datetime(year, 1, 1, 0, 0, 0))
            end = aware_local(datetime(year + 1, 1, 1, 0, 0, 0))
            return {'start': start, 'end': end, 'kind': 'year'}

    return None


@login_required
def search_view(request):
    return render(request, 'tracker/search.html')


@login_required
def search_api(request):
    """Search location history by text, current location, or place name."""
    mode = request.GET.get('mode', 'text')
    q = request.GET.get('q', '').strip()
    locations = Location.objects.filter(device__user=request.user)
    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)

    if mode == 'here':
        try:
            lat, lng = _lat_lng(request.GET['lat'], request.GET['lng'])
        except (KeyError, ValueError):
            return JsonResponse({'error': 'lat and lng required'}, status=400)
        try:
            radius_m = float(request.GET.get('radius', 100))
        except ValueError:
            radius_m = 100.0
        # The same bounds a saved place's radius has; NaN fails both
        # comparisons and lands on the default.
        radius_m = min(50000.0, max(10.0, radius_m)) if math.isfinite(radius_m) else 100.0

        cache_key = (
            f"search:{request.user.id}:{gen}:here:"
            f"{round(lat, 5)}:{round(lng, 5)}:{int(radius_m)}"
        )
        cached = cache.get(cache_key)
        if cached is not None:
            return JsonResponse(cached)

        nearby = _find_nearby_locations(locations, lat, lng, radius_m)
        days = _group_by_day(nearby, in_place=True)
        payload = {
            'mode': 'here',
            'results': days,
            'total_days': len(days),
            'total_points': sum(d['count'] for d in days),
        }
        cache.set(cache_key, payload, timeout=120)
        return JsonResponse(payload)

    if not q:
        return JsonResponse({'error': 'q parameter required'}, status=400)

    cache_key = f"search:{request.user.id}:{gen}:text:{q.lower()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    payload = _run_history_search(request.user, q)
    cache.set(cache_key, payload, timeout=120)
    return JsonResponse(payload)


def _run_history_search(user, q):
    """Core text/date history search shared by the search_api view and the AI
    `search_history` tool. Returns the payload dict search_api serializes for
    text/date queries (the `mode == 'here'` proximity branch stays in the view).
    Caller is responsible for caching."""
    locations = Location.objects.filter(device__user=user)
    parsed_date = _parse_date_search_query(q)

    # Location name results (city/state/place_name matches)
    if parsed_date:
        filtered = locations.filter(
            timestamp__gte=parsed_date['start'],
            timestamp__lt=parsed_date['end'],
        )
    else:
        filtered = locations.filter(
            Q(city__icontains=q) | Q(state__icontains=q) | Q(place_name__icontains=q)
        )
    days = _group_by_day(filtered)

    # For text-based town/state/place searches, show the searched term in the location column
    # so each result row reflects the query rather than listing all nearby cities for that day.
    if not parsed_date:
        for d in days:
            d['matched_query'] = q
            d['cities'] = [{'city': q, 'state': ''}]

    # Place results (from local POI database)
    place_results = []
    needs_download = False
    places_checked = 0
    if not parsed_date and POI.objects.count() > 0:
        place_results = _search_local_pois(q, locations)
        places_checked = len(place_results)
    elif not parsed_date:
        needs_download = True

    # User-defined custom places matching the query rank above OSM POIs.
    if not parsed_date:
        custom_matches = []
        for p in CustomPlace.objects.filter(user=user, name__icontains=q):
            nearby = _find_nearby_locations(locations, p.latitude, p.longitude, p.radius_m)
            p_days = _group_by_day(nearby, in_place=True)
            if not p_days:
                continue
            custom_matches.append({
                'place_name': p.name,
                'lat': _jf(p.latitude),
                'lng': _jf(p.longitude),
                'total_points': sum(d['count'] for d in p_days),
                'days': p_days,
                'is_custom': True,
            })
        place_results = custom_matches + place_results
        places_checked = len(place_results)

    return {
        'query': q,
        'query_type': 'date' if parsed_date else 'text',
        'location_results': days,
        'total_days': len(days),
        'total_points': sum(d['count'] for d in days),
        'place_results': place_results,
        'places_checked': places_checked,
        'needs_download': needs_download,
    }


# ---------------------------------------------------------------------------
# Custom Places (user-defined named geofences)
# ---------------------------------------------------------------------------

# Auto-assigned accent colors, cycled by the user's place count (Field Journal palette).
_PLACE_COLORS = ['#e8763d', '#7f9b6d', '#7ba3b8', '#a888a0', '#cf9a44']


def _serialize_place(place):
    return {
        'id': place.id,
        'name': place.name,
        'lat': _jf(place.latitude),
        'lng': _jf(place.longitude),
        'radius_m': _jf(place.radius_m),
        'color': place.color or _PLACE_COLORS[0],
        'notes': place.notes or '',
        'notify_arrive': place.notify_arrive,
        'notify_leave': place.notify_leave,
    }


def _place_membership(places, lat, lng):
    """Return the nearest CustomPlace (from a small in-memory list) that contains
    (lat, lng), or None. Used to label data-table rows without a spatial join."""
    best = None
    best_dist = None
    for p in places:
        # bbox prefilter, then exact haversine
        delta = (p.radius_m / 111000.0) + 1e-6
        if abs(p.latitude - lat) > delta or abs(p.longitude - lng) > delta:
            continue
        dist_m = _haversine_km(lat, lng, p.latitude, p.longitude) * 1000.0
        if dist_m <= p.radius_m and (best_dist is None or dist_m < best_dist):
            best, best_dist = p, dist_m
    return best


def _create_custom_place(user, name, lat, lng, radius_m=150.0, notes=''):
    """Create a CustomPlace and refresh what depends on it. Shared by the
    Places page and an approved Ask proposal."""
    radius_m = max(10.0, min(float(radius_m), 50000.0))
    count = CustomPlace.objects.filter(user=user).count()
    place = CustomPlace.objects.create(
        user=user, name=name[:200], latitude=lat, longitude=lng,
        radius_m=radius_m, color=_PLACE_COLORS[count % len(_PLACE_COLORS)],
        notes=notes or '',
    )
    _bust_user_cache(user.id)
    # The new place may cover a suggested cluster — drop it from the queue now
    # rather than leaving a confirmed place sitting there for the TTL.
    cache.delete(f"suggestions:{user.id}")
    # Synchronous on purpose: the client re-fetches the list the instant the
    # POST returns, and a background refresh loses that race (stale snapshot).
    try:
        _refresh_places_snapshot(user)
    except Exception:
        logger.exception("places snapshot refresh failed")
    return place


@login_required
@require_http_methods(["GET", "POST"])
def places_api(request):
    """List the user's custom places (with light stats) or create a new one."""
    if request.method == "POST":
        try:
            data = _json_object(request.body or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'error': 'invalid JSON'}, status=400)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name required'}, status=400)
        try:
            lat, lng = _lat_lng(data['lat'], data['lng'])
            radius_m = float(data.get('radius_m', 150))
        except (KeyError, ValueError, TypeError):
            return JsonResponse({'error': 'lat, lng required'}, status=400)
        place = _create_custom_place(request.user, name, lat, lng, radius_m)
        return JsonResponse(_serialize_place(place))

    # GET list → serve the precomputed snapshot when available.
    snap = _get_snapshot_or_kick(request.user)
    if snap:
        return _snapshot_response(snap, 'places_json')

    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"places:{request.user.id}:{gen}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    payload = _compute_places_payload(request.user)
    cache.set(cache_key, payload, timeout=300)
    return JsonResponse(payload)


def _compute_places_payload(user, place_stats=None):
    """Custom-places list with per-place point_count + last_seen.

    `place_stats` (``{place_id: {'n': int, 'last': iso-or-None}}``) lets the
    snapshot's partials cache supply the two aggregates instead of running a
    radius scan per place. ``None`` computes them live, as before.
    """
    base = Location.objects.filter(device__user=user)
    places = []
    for p in CustomPlace.objects.filter(user=user):
        item = _serialize_place(p)
        if place_stats is not None:
            st = place_stats.get(p.id) or {}
            item['point_count'] = st.get('n', 0)
            item['last_seen'] = st.get('last')
        else:
            nearby = _find_nearby_locations(base, p.latitude, p.longitude, p.radius_m)
            agg = nearby.aggregate(n=Count('id'), last=Max('timestamp'))
            item['point_count'] = agg['n'] or 0
            item['last_seen'] = agg['last'].isoformat() if agg['last'] else None
        places.append(item)
    return {'places': places}


def _refresh_places_snapshot(user):
    """Keep the places list fresh right after a place is added/edited/deleted.
    The snapshot is otherwise only refreshed nightly, but a just-created place
    must appear immediately — and recomputing just the places list is cheap."""
    snap = StatsSnapshot.objects.filter(user=user).first()
    if snap and snap.status == 'done':
        snap.places_json = _compute_places_payload(user)
        snap.save(update_fields=['places_json'])


@login_required
@require_http_methods(["POST"])
def stats_recompute_api(request):
    """Kick an on-demand recompute of the user's stats snapshot (the per-page
    'recalculate now' button and Settings → Background Jobs)."""
    from .stats_tasks import start_stats_compute, get_status
    start_stats_compute(request.user.id)
    return JsonResponse(get_status(request.user.id))


@login_required
def stats_recompute_status_api(request):
    """Snapshot status + last-computed time for the recalculate UI."""
    from .stats_tasks import get_status
    return JsonResponse(get_status(request.user.id))


# ── Achievements (Data → Achievements) ────────────────────────────────────────
# Served from the per-user AchievementSnapshot, never computed on a request —
# the road-coverage phase alone takes far longer than a request may. See
# achievement_tasks.py.

@login_required
def achievements_view(request):
    from .achievement_stats import stat_label_map
    return render(request, layout_templates(request, 'achievements'), {'stat_labels': stat_label_map()})


def _achievements_payload(request):
    """The snapshot's payload with status/job, or a 'pending' JsonResponse while
    the first scan runs."""
    from .achievement_tasks import get_status, start_achievement_scan
    snap = (AchievementSnapshot.objects.filter(user=request.user)
            .only('id', 'status', 'computed_at').first())
    if not snap or not snap.computed_at:
        st = get_status(request.user.id)
        if st['status'] not in ('running',):
            start_achievement_scan(request.user.id)
            st = get_status(request.user.id)
        return JsonResponse({'status': 'pending', 'job': st})
    payload = dict(AchievementSnapshot.objects.filter(pk=snap.pk)
                   .values_list('payload_json', flat=True).first() or {})
    from . import achievement_defs as _adefs
    game = payload.get('game')
    if isinstance(game, dict):
        stale = (game.get('schema') or 0) < _adefs.SCHEMA
        _adefs.compat_game(game)
        if (stale and get_status(request.user.id)['status'] != 'running'
                # One kick per schema per day, so a scan that keeps failing
                # cannot start another on every page load and app open.
                and cache.add(f'ach_schema_kick:{request.user.id}:{_adefs.SCHEMA}', 1, 86400)):
            # Badge set changed since this snapshot: serve it patched, and have
            # one scan bring the new badges in rather than waiting for tonight.
            start_achievement_scan(request.user.id)
    payload['computed_at'] = snap.computed_at.isoformat()
    payload['status'] = 'ready'
    payload['job'] = get_status(request.user.id)
    return payload


def _achievements_json(payload):
    resp = JsonResponse(payload)
    resp['Cache-Control'] = 'private, no-cache'
    return resp


@login_required
def achievements_api(request):
    payload = _achievements_payload(request)
    if isinstance(payload, JsonResponse):
        return payload
    if request.GET.get('only') == 'game':
        # The phone only draws the badge side; the full payload carries every
        # county and region polygon, which is megabytes it would throw away.
        payload = {k: payload.get(k) for k in ('status', 'game', 'computed_at', 'job')}
    return _achievements_json(payload)


# What the Android app's Achievements screen draws: the badges plus the
# Explorer, Regulars, Speed & Distance, Extremes, Big Days and Seasons & Years
# sections. No map geometry (the county and region outlines are most of the
# full payload's size).
_ACH_APP_KEYS = ('status', 'computed_at', 'job', 'game', 'metrics', 'explorer', 'places',
                 'speed', 'distance', 'extremes', 'big_days', 'years')


@login_required
def achievements_app_api(request):
    """The app's Achievements payload. A separate path rather than another
    ``only=`` value: a server without it answers 404 and the app falls back to
    ``?only=game``, where an unknown ``only`` would send the multi-MB payload."""
    payload = _achievements_payload(request)
    if isinstance(payload, JsonResponse):
        return payload
    out = {k: payload.get(k) for k in _ACH_APP_KEYS}
    out['explorer'] = {k: v for k, v in (payload.get('explorer') or {}).items()
                       if k not in ('county_geo', 'abroad_geo')}
    return _achievements_json(out)


@login_required
@require_POST
def achievements_rescan_api(request):
    from .achievement_tasks import get_status, start_achievement_scan
    start_achievement_scan(request.user.id)
    return JsonResponse(get_status(request.user.id))


@login_required
def achievements_status_api(request):
    from .achievement_tasks import get_status
    return JsonResponse(get_status(request.user.id))


@login_required
@require_POST
def achievements_stop_api(request):
    from .achievement_tasks import get_status, stop_achievement_scan
    stop_achievement_scan(request.user.id)
    return JsonResponse(get_status(request.user.id))


@login_required
def boundary_status_api(request):
    """Admin panel → Downloads → Boundaries: which countries have region data."""
    err = _require_admin(request)
    if err:
        return err
    from . import boundary_download_tasks as bdt
    return JsonResponse(bdt.status())


@login_required
@require_POST
def boundary_download_api(request):
    """Load the US town boundaries the geocoder needs, then every qualifying
    country's regions (a background job; poll ``boundary_status_api``)."""
    err = _require_admin(request)
    if err:
        return err
    from . import boundary_download_tasks as bdt
    return JsonResponse({'ok': True, 'job': bdt.start_job()})


@login_required
@require_POST
def boundary_delete_api(request):
    err = _require_admin(request)
    if err:
        return err
    from . import boundary_download_tasks as bdt
    n = bdt.delete_all()
    return JsonResponse({'ok': True, 'deleted': n})


@login_required
def place_detail_api(request, place_id):
    """Full stats for one custom place: points, days, time spent, cities, sample track."""
    place = get_object_or_404(CustomPlace, id=place_id, user=request.user)
    if request.GET.get('async'):
        # The Chronicle page: never scans on the request, polls while `computing`.
        data = _place_detail_cached(request.user, place)
    else:
        # Every other client expects the finished payload in one response.
        data = _place_detail_peek_fresh(request.user, place)
        if data is None:
            gen = _slow_gen(request.user.id)   # before the scan, as the job does
            data = _compute_place_detail(request.user, place)
            _place_detail_store(request.user.id, place, data, gen)
    resp = JsonResponse(data)
    resp['Cache-Control'] = 'private, no-store'
    return resp


# ── Place detail: stale-while-revalidate ──────────────────────────────────────
# The aggregate is a full ordered scan of every point inside the geofence, so a
# heavily-visited place took many seconds on every open. The result is now kept
# in the cache (no migration) under a key that carries the place geometry, with
# the coarse cache generation recorded inside the entry. A request:
#   * fresh entry (same generation)  -> served as is
#   * older generation               -> served as is + a background refresh
#   * no entry                       -> a background compute is started and the
#                                       response is `{pending: true, ...place}`
# The response carries `computing: true` while a job is in flight, and the page
# polls until it clears. `_slow_gen` moves at most once per _SLOW_GEN_DEBOUNCE_S
# of new data, so a busy tracker still gets a warm hit between bumps.
_PLACE_DETAIL_TTL = 86400 * 30
_PLACE_DETAIL_LOCK_TTL = 600
# How long a request waits for a just-started job before answering `pending`:
# a small place finishes inside this, so it opens complete without a second poll.
_PLACE_DETAIL_WAIT_S = 1.0


def _place_detail_key(user_id, place):
    return "place_detail:%s:%s:%.6f,%.6f,%d" % (
        user_id, place.id, place.latitude, place.longitude, int(round(place.radius_m or 0)))


def _place_detail_lock_key(user_id, place_id):
    return "place_detail_lock:%s:%s" % (user_id, place_id)


def _place_detail_store(user_id, place, data, gen):
    cache.set(_place_detail_key(user_id, place),
              {'data': data, 'gen': gen, 'at': time.time()}, _PLACE_DETAIL_TTL)


def _place_detail_peek_fresh(user, place):
    """The stored payload only if it is from the current generation."""
    entry = cache.get(_place_detail_key(user.id, place))
    if entry and entry.get('gen') == _slow_gen(user.id):
        data = dict(entry['data'])
        data.update(_serialize_place(place))
        return data
    return None


def _place_detail_job(user_id, place_id):
    """Compute one place's detail and store it. Runs on a background thread;
    always releases the in-flight lock, and a failure leaves any old entry in place."""
    try:
        place = CustomPlace.objects.select_related('user').filter(id=place_id, user_id=user_id).first()
        if place is None:
            return
        gen = _slow_gen(user_id)   # read before the scan: data landing mid-scan must read as stale
        data = _compute_place_detail(place.user, place)
        _place_detail_store(user_id, place, data, gen)
    except Exception:
        logging.getLogger(__name__).exception('place detail compute failed (place %s)', place_id)
    finally:
        cache.delete(_place_detail_lock_key(user_id, place_id))


def _start_place_detail_compute(user_id, place_id):
    """Start the background compute unless one is already running for this place.
    Returns True when this call started it. (Tests replace this to run inline.)"""
    if not cache.add(_place_detail_lock_key(user_id, place_id), 1, _PLACE_DETAIL_LOCK_TTL):
        return False
    try:
        db_thread(_place_detail_job, args=(user_id, place_id), name='place-detail').start()
    except Exception:
        cache.delete(_place_detail_lock_key(user_id, place_id))
        raise
    return True


def _place_detail_cached(user, place):
    """The detail payload for the API: never scans on the request thread."""
    entry = cache.get(_place_detail_key(user.id, place))
    gen = _slow_gen(user.id)
    if entry is None or entry.get('gen') != gen:
        _start_place_detail_compute(user.id, place.id)
        if entry is None:
            deadline = time.monotonic() + _PLACE_DETAIL_WAIT_S
            while True:
                entry = cache.get(_place_detail_key(user.id, place))
                if entry is not None or time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
    if entry is None:
        data = _serialize_place(place)
        data.update({'pending': True, 'computing': True})
        return data
    data = dict(entry['data'])
    data.update(_serialize_place(place))   # name / notes / alerts are never stale
    data['pending'] = False
    data['computing'] = (entry.get('gen') != _slow_gen(user.id)
                         and bool(cache.get(_place_detail_lock_key(user.id, place.id))))
    return data


def _place_detail_peek(user, place):
    """A stored detail payload for this place, or None (the AI tool uses it to skip a rescan)."""
    entry = cache.get(_place_detail_key(user.id, place))
    return dict(entry['data']) if entry else None


_PLACE_GAP_CAP_S = 600   # a gap this short is ordinary sampling — credit it in full


def _compute_place_detail(user, place):
    """Stats for one custom place: points, days, time spent, cities.

    Deliberately lightweight so the detail modal pops open fast even for a place
    that holds hundreds of thousands of points. Cities come from a DB `GROUP BY`
    (only the top handful transfer), and the per-day counts + dwell time from a
    **timestamps-only** ordered scan — one narrow column, no lat/lon/city rows.
    The map's point sample is no longer built here: it streams separately from
    `place_points_api`, off the modal's critical path. Shared by the
    `place_detail_api` view and the AI `get_custom_place_detail` tool."""
    base = Location.objects.filter(device__user=user)
    nearby = _find_nearby_locations(base, place.latitude, place.longitude, place.radius_m)

    # Cities: aggregate in the DB — only the top 12 rows come back, no Python
    # pass over every inside point.
    cities = [
        {'city': r['city'], 'state': r['state'] or '', 'count': r['n']}
        for r in (
            nearby.exclude(city='')
            .values('city', 'state')
            .annotate(n=Count('id'))
            .order_by('-n')[:12]
        )
    ]

    # Per-day counts + dwell from a single timestamps-only scan.
    by_day = {}
    total = 0
    total_dwell = 0
    first_ts = last_ts = None
    prev_ts = None

    def _credit(gap_s):
        """Seconds of `gap_s` to count as time inside the place.

        A gap under _PLACE_GAP_CAP_S is normal sampling and counts in full.
        Anything longer used to count as nothing at all — which is why a stay
        with tracking off for an afternoon reported only the tracked minutes
        either side of the hole. Every point this scan reads is inside the
        place, so membership is the proof the person never left and only the
        ceiling applies; see `credit_gap_in_place`, which is also why the scan
        can stay timestamps-only however wide the geofence is.
        """
        return credit_gap_in_place(gap_s, _PLACE_GAP_CAP_S)

    for row in nearby.order_by('timestamp').values_list('timestamp').iterator(chunk_size=10000):
        ts = row[0]
        total += 1
        if first_ts is None:
            first_ts = ts
        last_ts = ts
        d = timezone.localtime(ts).date().isoformat()
        day = by_day.get(d)
        if day is None:
            day = {'date': d, 'count': 0, 'time_spent': 0, 'prev': None}
            by_day[d] = day
        day['count'] += 1
        if day['prev'] is not None:
            day['time_spent'] += _credit((ts - day['prev']).total_seconds())
        day['prev'] = ts
        if prev_ts is not None:
            total_dwell += _credit((ts - prev_ts).total_seconds())
        prev_ts = ts

    # Every day, newest first. This used to stop at 100, which made the page say
    # "100+" for any well-visited place; `day_count` is the true figure.
    days = sorted(
        ({'date': v['date'], 'count': v['count'], 'time_spent': v['time_spent']} for v in by_day.values()),
        key=lambda x: x['date'], reverse=True,
    )

    data = _serialize_place(place)
    data.update({
        'point_count': total,
        'first_seen': first_ts.isoformat() if first_ts else None,
        'last_seen': last_ts.isoformat() if last_ts else None,
        'time_spent': total_dwell,
        'day_count': len(days),
        'days': days,
        'cities': cities,
    })
    return data


@login_required
def place_points_api(request, place_id):
    """Stream the detail map's decimated point sample as newline-delimited JSON.

    A big place can hold hundreds of thousands of inside points; building the
    whole sample before responding is what used to make the modal's map lag. So
    this does one ordered scan, decimates to ~3000 points (stride from the total
    count), and yields them in small chunks as they're read — the client paints
    each chunk onto the map as it arrives, so points fill in progressively
    instead of appearing all at once after a long wait."""
    place = get_object_or_404(CustomPlace, id=place_id, user=request.user)
    base = Location.objects.filter(device__user=request.user)
    nearby = _find_nearby_locations(base, place.latitude, place.longitude, place.radius_m)

    total = nearby.count()
    stride = max(1, total // 3000)

    def gen():
        chunk = []
        for i, (lat, lon) in enumerate(
            nearby.order_by('timestamp')
            .values_list('latitude', 'longitude')
            .iterator(chunk_size=10000)
        ):
            if i % stride:
                continue
            chunk.append([_jf(lon), _jf(lat)])
            if len(chunk) >= 400:
                yield json.dumps(chunk) + '\n'
                chunk = []
        if chunk:
            yield json.dumps(chunk) + '\n'

    resp = StreamingHttpResponse(gen(), content_type='application/x-ndjson')
    resp['Cache-Control'] = 'no-store'
    resp['X-Accel-Buffering'] = 'no'  # let chunks flush past nginx buffering
    return resp


@login_required
@require_http_methods(["POST"])
def place_update(request, place_id):
    place = get_object_or_404(CustomPlace, id=place_id, user=request.user)
    try:
        data = _json_object(request.body or '{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'invalid JSON'}, status=400)
    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name required'}, status=400)
        place.name = name[:200]
    if 'lat' in data and 'lng' in data:
        try:
            place.latitude, place.longitude = _lat_lng(data['lat'], data['lng'])
        except (ValueError, TypeError):
            return JsonResponse({'error': 'invalid lat/lng'}, status=400)
    if 'radius_m' in data:
        try:
            place.radius_m = max(10.0, min(float(data['radius_m']), 50000.0))
        except (ValueError, TypeError):
            return JsonResponse({'error': 'invalid radius'}, status=400)
    if 'notes' in data:
        place.notes = (data.get('notes') or '')[:10000]
    # Arrival/departure notifications. Changing either resets last_inside to
    # NULL — "never evaluated" — so switching one on while already standing at
    # the place does not immediately claim you just arrived.
    if 'notify_arrive' in data or 'notify_leave' in data:
        if 'notify_arrive' in data:
            place.notify_arrive = bool(data.get('notify_arrive'))
        if 'notify_leave' in data:
            place.notify_leave = bool(data.get('notify_leave'))
        place.last_inside = None
        place.last_notified_at = None
    place.save()
    _bust_user_cache(request.user.id)
    # Only the geometry/name affect the cards + snapshot list; a notes-only
    # autosave must not trigger the heavy per-place recompute.
    if any(k in data for k in ('name', 'lat', 'lng', 'radius_m')):
        # Moving or resizing changes which clusters this place covers.
        cache.delete(f"suggestions:{request.user.id}")
        db_thread(_refresh_places_snapshot, args=(request.user,)).start()
    return JsonResponse(_serialize_place(place))


@login_required
@require_http_methods(["POST"])
def place_delete(request, place_id):
    place = get_object_or_404(CustomPlace, id=place_id, user=request.user)
    place.delete()
    _bust_user_cache(request.user.id)
    # Deleting a place can re-expose the cluster it covered as a suggestion.
    cache.delete(f"suggestions:{request.user.id}")
    db_thread(_refresh_places_snapshot, args=(request.user,)).start()
    return JsonResponse({'deleted': True})


# ---------------------------------------------------------------------------
# Place suggestions — recurring stays the user hasn't named yet
# ---------------------------------------------------------------------------

# Repeat visits to one spot land within a stone's throw of each other (the Visit
# worker already clusters each stay at 150m), so merge candidates at the same
# radius it used.
_SUGGEST_RADIUS_M = 150.0
_SUGGEST_CELL_DEG = 0.004        # ~440m; a 3×3 neighbourhood covers the radius
_SUGGEST_MIN_VISITS = 3          # a spot you stopped at 3 separate times…
_SUGGEST_MIN_HOURS = 1.0         # …for an hour all told, is somewhere that matters
_SUGGEST_LIMIT = 30


def _cluster_visits(rows):
    """Greedily merge Visit rows into place candidates within _SUGGEST_RADIUS_M.

    Grid-indexed so this stays linear-ish rather than comparing every visit to
    every cluster. `rows` are dicts of latitude/longitude/start_time/end_time/
    place_name/city.
    """
    grid = defaultdict(list)     # cell -> [cluster]
    clusters = []

    for r in rows:
        lat, lon = r['latitude'], r['longitude']
        cy, cx = int(lat / _SUGGEST_CELL_DEG), int(lon / _SUGGEST_CELL_DEG)
        best, best_d = None, _SUGGEST_RADIUS_M
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for c in grid.get((cy + dy, cx + dx), ()):
                    d = _haversine_km(c['lat'], c['lon'], lat, lon) * 1000.0
                    if d <= best_d:
                        best_d, best = d, c
        hours = max(0.0, (r['end_time'] - r['start_time']).total_seconds() / 3600.0)
        if best is None:
            c = {
                'lat': lat, 'lon': lon, 'lat_sum': lat, 'lon_sum': lon, 'n': 1,
                'hours': hours, 'last_seen': r['end_time'],
                'names': Counter(), 'cities': Counter(),
            }
            clusters.append(c)
            grid[(cy, cx)].append(c)
            best = c
        else:
            best['lat_sum'] += lat
            best['lon_sum'] += lon
            best['n'] += 1
            best['hours'] += hours
            best['lat'] = best['lat_sum'] / best['n']
            best['lon'] = best['lon_sum'] / best['n']
            if r['end_time'] > best['last_seen']:
                best['last_seen'] = r['end_time']
        if r.get('place_name'):
            best['names'][r['place_name']] += 1
        if r.get('city'):
            best['cities'][r['city']] += 1

    return clusters


@login_required
def place_suggestions_api(request):
    """Recurring stays that aren't inside a custom place yet.

    Suggestions are clustered from Visit rows on the fly rather than stored:
    confirming one just creates a CustomPlace, which then covers the cluster and
    drops it from this list on its own, so there is no confirm state to keep in
    sync. Only dismissals need persisting.
    """
    cache_key = f"suggestions:{request.user.id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    rows = list(
        Visit.objects.filter(device__user=request.user)
        .order_by()
        .values('latitude', 'longitude', 'start_time', 'end_time', 'place_name', 'city')
    )
    clusters = _cluster_visits(rows)

    places = list(CustomPlace.objects.filter(user=request.user)
                  .values('latitude', 'longitude', 'radius_m'))
    dismissed = list(request.user.dismissed_suggestions.values('latitude', 'longitude'))

    out = []
    for c in clusters:
        if c['n'] < _SUGGEST_MIN_VISITS or c['hours'] < _SUGGEST_MIN_HOURS:
            continue
        # Already named — the place covering it is the confirmation.
        if any(_haversine_km(p['latitude'], p['longitude'], c['lat'], c['lon']) * 1000.0 <= p['radius_m']
               for p in places):
            continue
        if any(_haversine_km(d['latitude'], d['longitude'], c['lat'], c['lon']) * 1000.0 <= _SUGGEST_RADIUS_M
               for d in dismissed):
            continue
        name = c['names'].most_common(1)[0][0] if c['names'] else ''
        city = c['cities'].most_common(1)[0][0] if c['cities'] else ''
        out.append({
            'lat': round(c['lat'], 6),
            'lng': round(c['lon'], 6),
            'visits': c['n'],
            'hours': round(c['hours'], 1),
            'last_seen': c['last_seen'].isoformat() if c['last_seen'] else None,
            'suggested_name': name,
            'city': city,
            'radius_m': _SUGGEST_RADIUS_M,
        })

    # Most-frequented first — the places worth naming float to the top.
    out.sort(key=lambda s: (-s['visits'], -s['hours']))
    result = {'suggestions': out[:_SUGGEST_LIMIT], 'total': len(out)}
    cache.set(cache_key, result, timeout=1800)
    return JsonResponse(result)


@login_required
@require_http_methods(["POST"])
def place_suggestion_dismiss_api(request):
    """Reject a suggestion so it stops resurfacing.

    Records only that the user doesn't want a place here — the underlying Visit
    rows are untouched, so Stats/Search/AI keep seeing the stays.
    """
    try:
        data = _json_object(request.body or '{}')
        lat, lng = _lat_lng(data['lat'], data['lng'])
    except (ValueError, TypeError, KeyError):
        return JsonResponse({'error': 'lat, lng required'}, status=400)

    DismissedSuggestion.objects.create(user=request.user, latitude=lat, longitude=lng)
    cache.delete(f"suggestions:{request.user.id}")
    return JsonResponse({'dismissed': True})


# ---------------------------------------------------------------------------
# POI Download — admin-only, instance-wide (see Admin panel -> Downloads).
# POI has no user FK; the job now covers every user's combined travel area.
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def poi_download_api(request):
    """Start downloading POIs for the whole instance's travel area."""
    err = _require_admin(request)
    if err:
        return err
    job = start_poi_download()
    return JsonResponse({
        'status': job.status,
        'total': job.total,
    })


@login_required
def poi_status_api(request):
    """Check POI download status."""
    err = _require_admin(request)
    if err:
        return err
    return JsonResponse(get_poi_status())


@login_required
@require_http_methods(["POST"])
def poi_stop_api(request):
    """Stop a running POI download."""
    err = _require_admin(request)
    if err:
        return err
    stopped = stop_poi_download()
    return JsonResponse({'stopped': stopped})


@login_required
@require_http_methods(["POST"])
def poi_delete_api(request):
    """Delete all downloaded POIs.

    POI is instance-wide reference data (like RoadSegment/RailSegment/
    Boundary — no user FK), so this clears it for everyone on the instance,
    same as road_data_delete_api/subway_data_delete_api. Safe to do: it is
    re-downloadable cache-like data. Any running download is stopped first so
    it can't keep inserting rows behind the delete.
    """
    err = _require_admin(request)
    if err:
        return err
    stop_poi_download()
    deleted = POI.objects.count()
    if deleted:
        if connection.vendor == 'postgresql':
            with connection.cursor() as cur:
                cur.execute(f'TRUNCATE TABLE {POI._meta.db_table}')
        else:
            POI.objects.all().delete()
    # Coverage tracking must reset with the data it describes — otherwise a
    # re-download (manual or the auto-download sweep) would see every city
    # as "already covered" and silently do nothing.
    DownloadedRegion.objects.filter(kind='poi').delete()
    return JsonResponse({'status': 'ok', 'deleted': deleted})


@login_required
@require_http_methods(["POST"])
def poi_match_api(request):
    """Start matching the nearest POI to every point (data Place column)."""
    from .poi_match_tasks import start_poi_match
    job = start_poi_match(request.user.id)
    return JsonResponse({'status': job.status, 'total': job.total})


@login_required
def poi_match_status_api(request):
    """Check POI-match progress."""
    from .poi_match_tasks import get_poi_match_status
    return JsonResponse(get_poi_match_status(request.user.id))


@login_required
@require_http_methods(["POST"])
def poi_match_stop_api(request):
    """Stop a running POI-match job."""
    from .poi_match_tasks import stop_poi_match
    return JsonResponse({'stopped': stop_poi_match(request.user.id)})


# ---------------------------------------------------------------------------
# Transport mode detection
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def transport_detect_api(request):
    """Start labelling every point with how the user was moving."""
    from .transport_tasks import start_transport_detect
    job = start_transport_detect(request.user.id)
    return JsonResponse({'status': job.status, 'total': job.total})


@login_required
@require_http_methods(["POST"])
def transport_detect_recent_api(request):
    """Label the last 24 hours, synchronously, for the map's transport filter.

    The nightly pass (classify_backlog, run with the stats snapshot) leaves
    everything recorded since then unclassified, so filtering today by mode
    needs this first. Skipped when no point has arrived since the last run
    (cache_gen unchanged), and single-flighted so the map's reloads can't stack.
    """
    from .transport_tasks import classify_since, RECENT_WINDOW_S
    uid = request.user.id
    done_key = f"transport_recent:{uid}"
    if cache.get(done_key) == cache.get(f"cache_gen:{uid}", 0):
        return JsonResponse({'classified': 0, 'skipped': True})
    lock = f"transport_recent_lock:{uid}"
    if not cache.add(lock, 1, 120):
        return JsonResponse({'classified': 0, 'skipped': True, 'busy': True})
    try:
        n = classify_since(uid, timezone.now() - timedelta(seconds=RECENT_WINDOW_S))
        # After the run: labelling bumps cache_gen itself.
        cache.set(done_key, cache.get(f"cache_gen:{uid}", 0), 86400)
    finally:
        cache.delete(lock)
    return JsonResponse({'classified': n, 'skipped': False})


@login_required
def transport_status_api(request):
    """Check transport-detection progress."""
    from .transport_tasks import get_transport_status
    return JsonResponse(get_transport_status(request.user.id))


@login_required
@require_http_methods(["POST"])
def transport_stop_api(request):
    """Stop a running transport-detection job."""
    from .transport_tasks import stop_transport_detect
    return JsonResponse({'stopped': stop_transport_detect(request.user.id)})


@login_required
def transport_breakdown_api(request):
    """Distance and time split by transport mode, for the Stats page.

    Distance reuses the same gated segments as distance_api, so the totals here
    agree with the headline number instead of being a second, rawer estimate.
    """
    device_id = request.GET.get("device_id")
    all_time = request.GET.get("all")
    start_date = request.GET.get("start_date")
    end_date = request.GET.get("end_date")
    start_date, end_date = _checked_range(start_date, end_date)

    # Default all-time view (no filters) → serve the precomputed snapshot instantly.
    if all_time and not device_id and not (start_date and end_date):
        snap = _get_snapshot_or_kick(request.user)
        if snap:
            return _snapshot_response(snap, 'transport_json')

    # Coarse generation: this is a whole-history aggregate, so it must not be
    # invalidated by every GPS push (see _bust_user_cache).
    gen = _slow_gen(request.user.id)
    cache_key = f"transport:{request.user.id}:{gen}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = Location.objects.filter(device__user=request.user)

    # Same range parsing as distance_api, so the Stats toolbar drives both alike.
    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            qs = qs.filter(timestamp__gte=start, timestamp__lte=end)
        except (ValueError, TypeError):
            pass
    elif not all_time:
        hours = _hours_param(request.GET.get("hours", 24))
        qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=hours))

    if device_id:
        qs = qs.filter(device__device_id=device_id)

    result = _compute_transport_breakdown_from_qs(qs)
    cache.set(cache_key, result, timeout=1800)
    return JsonResponse(result)


# ---------------------------------------------------------------------------
# Automatic backups (S3-compatible)
# ---------------------------------------------------------------------------


def _s3_fields(data):
    """The S3 form's text fields, stripped and held to the model's lengths.
    A null, a number or a 300-character bucket name was a 500 (``.strip()``
    on None, or Postgres refusing the value), not a message."""
    return (json_body.text(data, 'endpoint_url', 500, strip=True),
            json_body.text(data, 'bucket_name', 200, strip=True),
            json_body.text(data, 'access_key', 200, strip=True),
            json_body.text(data, 'secret_key', 200, strip=True),
            json_body.text(data, 'prefix', 200, strip=True) if 'prefix' in data else 'roamly-backups/',
            json_body.text(data, 'region', 100, strip=True) if 'region' in data else 'auto')


@login_required
@require_http_methods(["GET", "POST"])
def backup_config_api(request):
    """Get or save S3 backup configuration."""
    if request.method == 'GET':
        try:
            config = BackupConfig.objects.get(user=request.user)
            return JsonResponse({
                'configured': True,
                'endpoint_url': config.endpoint_url,
                'bucket_name': config.bucket_name,
                'access_key': config.access_key,
                'secret_key': '••••••••' if config.secret_key else '',
                'prefix': config.prefix,
                'region': config.region,
                'interval': config.interval,
                'max_backups': config.max_backups,
                'include_media': config.include_media,
            })
        except BackupConfig.DoesNotExist:
            return JsonResponse({'configured': False})

    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    # The media toggle autosaves on its own. Saving it alone, rather than
    # re-posting the whole form, keeps half-edited credentials in the fields
    # above from being saved as a side effect of flipping a switch.
    if set(data) == {'include_media'}:
        updated = BackupConfig.objects.filter(user=request.user).update(
            include_media=bool(data['include_media']))
        if not updated:
            return JsonResponse({'error': 'Save your S3 settings first.'}, status=400)
        return JsonResponse({'status': 'ok'})

    # Missing means True, so a page from before this toggle existed can't
    # silently switch media off by omission.
    include_media = bool(data.get('include_media', True))

    try:
        endpoint_url, bucket_name, access_key, secret_key, prefix, region = _s3_fields(data)
        max_backups = int(json_body.finite_float(data.get('max_backups'), 'max_backups', 0, 10_000) or 0)
    except json_body.BadBody as e:
        return e.response()
    interval = data.get('interval', 'disabled')

    if not endpoint_url or not bucket_name or not access_key:
        return JsonResponse({'error': 'Endpoint URL, bucket name, and access key are required'}, status=400)

    try:
        validate_outbound_url(endpoint_url, label='S3 endpoint URL')
    except OutboundURLError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    if interval not in ('disabled', 'daily', 'weekly', 'monthly'):
        return JsonResponse({'error': 'Invalid interval'}, status=400)

    config, created = BackupConfig.objects.get_or_create(
        user=request.user,
        defaults={
            'endpoint_url': endpoint_url,
            'bucket_name': bucket_name,
            'access_key': access_key,
            'secret_key': secret_key,
            'prefix': prefix,
            'region': region,
            'interval': interval,
            'max_backups': max_backups,
            'include_media': include_media,
        }
    )

    if not created:
        config.endpoint_url = endpoint_url
        config.bucket_name = bucket_name
        config.access_key = access_key
        # Only update secret if it's not the masked placeholder
        if secret_key and secret_key != '••••••••':
            config.secret_key = secret_key
        config.prefix = prefix
        config.region = region
        config.interval = interval
        config.max_backups = max_backups
        config.include_media = include_media
        config.save()

    return JsonResponse({'status': 'ok'})


@login_required
@require_http_methods(["POST"])
def backup_test_api(request):
    """Test S3 connection with the saved or provided credentials."""
    try:
        data = _json_object(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    # Build a temporary config-like object for testing
    config = BackupConfig(user=request.user)
    try:
        (config.endpoint_url, config.bucket_name, config.access_key, secret_key,
         config.prefix, config.region) = _s3_fields(data)
    except json_body.BadBody as e:
        return e.response()
    if config.endpoint_url:
        try:
            validate_outbound_url(config.endpoint_url, label='S3 endpoint URL')
        except OutboundURLError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    if secret_key == '••••••••':
        # Use the saved secret key
        try:
            saved = BackupConfig.objects.get(user=request.user)
            config.secret_key = saved.secret_key
        except BackupConfig.DoesNotExist:
            return JsonResponse({'error': 'No saved secret key — please enter one'}, status=400)
    else:
        config.secret_key = secret_key

    if not config.endpoint_url or not config.bucket_name or not config.access_key or not config.secret_key:
        return JsonResponse({'error': 'All connection fields are required'}, status=400)

    success, error = test_s3_connection(config)
    if success:
        return JsonResponse({'status': 'ok'})
    return JsonResponse({'error': error}, status=400)


@login_required
@require_http_methods(["POST"])
def backup_now_api(request):
    """Trigger an immediate backup."""
    try:
        BackupConfig.objects.get(user=request.user)
    except BackupConfig.DoesNotExist:
        return JsonResponse({'error': 'No backup configuration found. Save your S3 settings first.'}, status=400)

    result = run_backup_now(request.user.id)
    return JsonResponse({'status': result})


@login_required
def backup_status_api(request):
    """Get backup status."""
    return JsonResponse(get_backup_status(request.user.id))


@login_required
@require_POST
def backup_stop_api(request):
    """Force-stop a running backup."""
    stopped = stop_backup_now(request.user.id)
    return JsonResponse({'stopped': stopped})



# ---------------------------------------------------------------------------
# Profile Picture
# ---------------------------------------------------------------------------

@login_required
@require_http_methods(["POST"])
def upload_profile_picture(request):
    if 'picture' not in request.FILES:
        return JsonResponse({"error": "No file uploaded"}, status=400)
    pic = request.FILES['picture']
    if pic.size > 5 * 1024 * 1024:
        return JsonResponse({"error": "File too large (max 5MB)"}, status=400)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if profile.profile_picture:
        delete_file(profile.profile_picture)
    if profile.profile_picture_thumbnail:
        delete_file(profile.profile_picture_thumbnail)
    full = resize_image(pic, max_size=300)
    pic.seek(0)
    thumb = resize_image(pic, max_size=80)
    profile.profile_picture = full
    profile.profile_picture_thumbnail = thumb
    profile.save()
    return JsonResponse({
        "status": "ok",
        "picture_url": profile.profile_picture.url,
        "thumbnail_url": profile.profile_picture_thumbnail.url,
    })


@login_required
@require_http_methods(["POST"])
def delete_profile_picture(request):
    try:
        profile = request.user.profile
        if profile.profile_picture:
            delete_file(profile.profile_picture)
        if profile.profile_picture_thumbnail:
            delete_file(profile.profile_picture_thumbnail)
        profile.profile_picture = None
        profile.profile_picture_thumbnail = None
        profile.save()
    except UserProfile.DoesNotExist:
        pass
    return JsonResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# PAL (Shared Group Trips)
# ---------------------------------------------------------------------------

def _get_user_avatar(user):
    """Return avatar data for a user."""
    try:
        profile = user.profile
        if profile.profile_picture_thumbnail:
            return {
                'type': 'image',
                'url': profile.profile_picture_thumbnail.url,
                'full_url': profile.profile_picture.url if profile.profile_picture else None,
            }
    except UserProfile.DoesNotExist:
        pass
    colors = ['#e8763d', '#7f9b6d', '#7ba3b8', '#cf9a44', '#a888a0', '#c0553f', '#6b7fa3', '#4f8a7b']
    color = colors[hash(user.username) % len(colors)]
    initials = user.username[:2].upper()
    return {'type': 'initials', 'initials': initials, 'color': color}


# ---------------------------------------------------------------------------
# Journals (DayOne-style daily journaling with an on-this-day map)
# ---------------------------------------------------------------------------

def _journal_parse_date(date_str):
    """Parse an ISO YYYY-MM-DD string into a date, or None."""
    try:
        return datetime.fromisoformat(date_str).date()
    except (ValueError, TypeError):
        return None


def _journal_day_bounds(d, tz_offset=0):
    """Return timezone-aware (start, end) datetimes spanning the user's calendar day.

    ``tz_offset`` is the browser's ``Date.getTimezoneOffset()`` in minutes (UTC −
    local), so local midnight expressed in UTC is ``local_midnight + tz_offset``.
    With the default of 0 the bounds are the UTC calendar day (server TIME_ZONE).
    """
    try:
        # Real offsets are within ±14h; clamping keeps a junk value from
        # overflowing timedelta into a 500.
        tz_offset = max(-1440, min(int(tz_offset), 1440))
    except (TypeError, ValueError, OverflowError):
        tz_offset = 0
    start = datetime.combine(d, dt_time.min) + timedelta(minutes=tz_offset)
    end = datetime.combine(d, dt_time.max) + timedelta(minutes=tz_offset)
    # UTC explicitly. Adding tz_offset above has ALREADY expressed local midnight
    # as a UTC wall-clock, so the tzinfo attached here must be UTC or the offset
    # is applied twice. This was only accidentally right while the ambient zone
    # was UTC for every request; UserTimezoneMiddleware makes it load-bearing.
    if timezone.is_naive(start):
        start = timezone.make_aware(start, dt_timezone.utc)
    if timezone.is_naive(end):
        end = timezone.make_aware(end, dt_timezone.utc)
    return start, end


def _journal_day_activities(user, d, tz_offset=0):
    """The activities that started on a user's calendar day, for its journal page.

    Same day bounds as the day's track, so a late ride is on the day whose map
    shows it. Unwritten days have them too."""
    start, end = _journal_day_bounds(d, tz_offset)
    rows = list(Activity.objects.filter(user=user, start_time__gte=start, start_time__lte=end)
                .select_related('device').order_by('start_time'))
    for a in rows:
        _activity_stats(a)
    thumbs, _complete = _activity_thumbs(user.id, rows)
    return [{
        'id': a.id, 'kind': a.kind, 'title': a.title,
        'start': a.start_time.isoformat(), 'end': a.end_time.isoformat(),
        'distance_km': _jf(a.distance_km), 'moving_seconds': a.moving_seconds,
        'elapsed_seconds': a.elapsed_seconds,
        'computed_at': a.stats_computed_at.isoformat() if a.stats_computed_at else None,
        'thumb': thumbs.get(a.id),
    } for a in rows]


def _journal_activity_lines(user, days, tz_offset=0):
    """``{date: [{kind, distance_km}, ...]}`` for the entries in the feed. One
    query, and figures as they stand: the feed never waits for a recompute."""
    if not days:
        return {}
    first = _journal_day_bounds(min(days), tz_offset)[0]
    last = _journal_day_bounds(max(days), tz_offset)[1]
    out = {}
    for start, kind, km in (Activity.objects.filter(user=user, start_time__gte=first, start_time__lte=last)
                            .order_by('start_time').values_list('start_time', 'kind', 'distance_km')):
        # ``first`` is local midnight, so whole days since then are local days.
        day = min(days) + timedelta(days=(start - first).days)
        out.setdefault(day, []).append({'kind': kind, 'distance_km': _jf(km)})
    return out


def _journal_serialize_photo(photo):
    return {
        'id': photo.id,
        'url': photo.image.url if photo.image else None,
        'thumbnail': photo.thumbnail.url if photo.thumbnail else (photo.image.url if photo.image else None),
        'caption': photo.caption,
        'order': photo.order,
    }


def _journal_day_track(user, d, tz_offset=0):
    """Build the GPS track + summary stats for a user's calendar day.

    Returns a dict with decimated points, total distance (km), the distinct
    cities/places visited, the bounding centroid, and the raw point count.
    ``tz_offset`` (browser minutes) bounds the day to the user's local midnight.
    """
    # A gap larger than this (or a change of device) breaks the drawn line into
    # a new segment, so we never draw a straight "teleport" across a tracking
    # gap or zig-zag between two devices' interleaved points.
    SEGMENT_GAP_S = 20 * 60

    start, end = _journal_day_bounds(d, tz_offset)
    qs = (Location.objects
          .filter(device__user=user, timestamp__gte=start, timestamp__lte=end,
                  latitude__isnull=False, longitude__isnull=False)
          .order_by('device_id', 'timestamp')
          .values('latitude', 'longitude', 'timestamp', 'city', 'state', 'country', 'device_id', 'accuracy'))

    raw = list(qs)
    total = len(raw)
    if total == 0:
        return {
            'points': [], 'segments': [], 'point_count': 0, 'distance_km': 0.0,
            'places': [], 'cities': [], 'centroid': None,
            'start_ts': None, 'end_ts': None,
        }

    # Walk per-device, time-ordered points; split into contiguous segments and
    # only accumulate distance within a segment (never across a gap/device hop).
    # A teleport outlier (a single wildly-off GPS fix that implies an impossible
    # speed) is dropped outright so the drawn line doesn't spike out to it and
    # back — the cause of the "spaghetti" zig-zags.
    MAX_SPEED_MS = 305.0  # ~1100 km/h; faster than any plausible real travel
    segments = []         # list of lists of raw point dicts
    cur_seg = None
    prev = None
    for p in raw:
        new_segment = (
            prev is None
            or p['device_id'] != prev['device_id']
            or (p['timestamp'] - prev['timestamp']).total_seconds() > SEGMENT_GAP_S
        )
        if not new_segment:
            dt = (p['timestamp'] - prev['timestamp']).total_seconds()
            if dt > 0:
                dist_m = _haversine_km(prev['latitude'], prev['longitude'],
                                       p['latitude'], p['longitude']) * 1000.0
                if dist_m / dt > MAX_SPEED_MS:
                    continue  # teleport outlier — skip, keep prev as the anchor
            cur_seg.append(p)
        else:
            cur_seg = [p]
            segments.append(cur_seg)
        prev = p

    # Jitter-resistant distance: resample+gate each drawn segment the same way as
    # distance_api, so a stationary high-frequency log doesn't inflate the day's
    # mileage. The drawn polyline still uses every point; only this number is gated.
    distance_km = 0.0
    for seg in segments:
        seg_points = ((p['latitude'], p['longitude'], p['timestamp'], p.get('accuracy')) for p in seg)
        for _ts, km in _gated_distance_segments(seg_points):
            distance_km += km

    # Chronological order for start/end markers and centroid (device-agnostic).
    chrono = sorted(raw, key=lambda p: p['timestamp'])

    # Distinct ordered list of place labels visited that day.
    places = []
    seen = set()
    for p in chrono:
        city = (p['city'] or '').strip()
        if not city:
            continue
        label = city
        if p['state']:
            label = f"{city}, {p['state']}"
        key = label.lower()
        if key not in seen:
            seen.add(key)
            places.append({'name': label, 'city': city, 'state': p['state'], 'country': p['country']})

    # Decimate for display — cap at ~1500 points across all segments, keeping
    # each segment's first and last point so the line endpoints stay put.
    MAX_POINTS = 1500
    stride = max(1, total // MAX_POINTS) if total > MAX_POINTS else 1

    def _coords(seg):
        if stride == 1 or len(seg) <= 2:
            kept = seg
        else:
            kept = seg[::stride]
            if kept[-1] is not seg[-1]:
                kept.append(seg[-1])
        return [[_jf(p['longitude']), _jf(p['latitude'])] for p in kept]

    seg_coords = [c for c in (_coords(s) for s in segments) if len(c) >= 2]
    # Flat list of points (kept for back-compat / bounds fitting).
    points = [c for seg in seg_coords for c in seg]

    centroid = [
        sum(p['longitude'] for p in raw) / total,
        sum(p['latitude'] for p in raw) / total,
    ]

    return {
        'points': points,
        'segments': seg_coords,
        'point_count': total,
        'distance_km': round(distance_km, 2),
        'places': places,
        'cities': [pl['name'] for pl in places],
        'centroid': centroid,
        'start': [_jf(chrono[0]['longitude']), _jf(chrono[0]['latitude'])],
        'end': [_jf(chrono[-1]['longitude']), _jf(chrono[-1]['latitude'])],
        'start_ts': int(chrono[0]['timestamp'].timestamp()),
        'end_ts': int(chrono[-1]['timestamp'].timestamp()),
    }


def _journal_compute_streaks(dates):
    """Given a set/list of date objects, compute current + longest streaks and counts."""
    if not dates:
        return {'current': 0, 'longest': 0, 'total': 0}
    dateset = set(dates)
    today = timezone.localdate()

    # Current streak: walk back from today (or yesterday if today not journaled yet).
    current = 0
    cursor = today
    if today not in dateset:
        cursor = today - timedelta(days=1)
    while cursor in dateset:
        current += 1
        cursor -= timedelta(days=1)

    # Longest streak across all entries.
    longest = 0
    for d in dateset:
        if (d - timedelta(days=1)) not in dateset:  # start of a run
            run = 1
            n = d + timedelta(days=1)
            while n in dateset:
                run += 1
                n += timedelta(days=1)
            longest = max(longest, run)

    return {'current': current, 'longest': longest, 'total': len(dateset)}


_JOURNAL_RECAP_LIMIT = 12   # per account, per hour
_YEAR_AGO_LIMIT = 20        # provider calls per account per hour; cache hits don't count


@login_required
def journals_view(request):
    from . import journal_lock
    return render(request, layout_templates(request, 'journals'), {
        'basemaps': _user_basemaps(request),
        # The page still renders; its scripts show the lock panel and fetch
        # nothing until the unlock (the APIs answer 423 until then).
        'journal_locked': not journal_lock.is_unlocked(request),
    })


@login_required
@journal_unlock_required
def journal_search_api(request):
    q = request.GET.get('q', '').strip()
    if not q:
        return JsonResponse({'entries': [], 'count': 0})

    qs = JournalEntry.objects.filter(user=request.user).prefetch_related('photos')

    today = timezone.localdate()
    q_lower = q.lower()
    date_match = None
    if q_lower == 'today':
        date_match = today
    elif q_lower == 'yesterday':
        date_match = today - timedelta(days=1)
    else:
        for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%d/%m/%Y', '%B %d %Y', '%b %d %Y'):
            try:
                date_match = datetime.strptime(q, fmt).date()
                break
            except ValueError:
                pass

    if date_match:
        qs = qs.filter(date=date_match)
    else:
        qs = qs.filter(
            Q(title__icontains=q) |
            Q(body__icontains=q) |
            Q(quick_note__icontains=q) |
            Q(mood__icontains=q) |
            Q(weather__icontains=q) |
            Q(location_name__icontains=q)
        )

    qs = qs.order_by('-date')[:50]

    entries = []
    for e in qs:
        photos = list(e.photos.all())
        snippet = ''
        if e.body:
            idx = e.body.lower().find(q.lower())
            if idx >= 0:
                start = max(0, idx - 60)
                end = min(len(e.body), idx + len(q) + 60)
                snippet = ('…' if start > 0 else '') + e.body[start:end] + ('…' if end < len(e.body) else '')
            else:
                snippet = e.body.strip().split('\n')[0][:140]
        elif e.quick_note:
            snippet = e.quick_note.strip().split('\n')[0][:140]
        entries.append({
            'date': e.date.isoformat(),
            'title': e.title,
            'snippet': snippet,
            'quick_note': e.quick_note,
            'mood': e.mood,
            'weather': e.weather,
            'is_favorite': e.is_favorite,
            'photo_count': len(photos),
            'cover': (photos[0].thumbnail.url if photos[0].thumbnail else photos[0].image.url) if photos else None,
            'location_name': e.location_name,
        })
    return JsonResponse({'entries': entries, 'count': len(entries)})


def _journal_day_preview(user, d, tz_offset=0, n=150):
    """A coarse [[lat, lng], ...] of one day for the journal list's map snapshot
    (shown when the entry has no photo). Id-stride sampled in the database and
    cached, so a long list does not pay for each day's full track."""
    key = f'jprev:{n}:{user.id}:{d.isoformat()}:{tz_offset}'
    cached = cache.get(key)
    if cached is not None:
        return cached
    start, end = _journal_day_bounds(d, tz_offset)
    qs = Location.objects.filter(device__user=user, timestamp__gte=start, timestamp__lte=end,
                                 latitude__isnull=False, longitude__isnull=False)
    total = qs.count()
    out = []
    if total:
        stride = max(1, total // n)
        if stride > 1:
            qs = qs.annotate(_stride=F('id') % stride).filter(_stride=0)
        out = [[round(la, 5), round(lo, 5)]
               for la, lo in qs.order_by('timestamp').values_list('latitude', 'longitude')[:n * 2]]
    age_days = (timezone.localdate() - d).days
    cache.set(key, out, 3600 if age_days <= 1 else 12 * 3600)
    return out


@login_required
@journal_unlock_required
def journals_list_api(request):
    """List journal entries, optionally scoped to a year+month, for calendar rendering."""
    qs = JournalEntry.objects.filter(user=request.user)

    year = request.GET.get('year')
    month = request.GET.get('month')
    if year and month:
        try:
            y, m = int(year), int(month)
            qs = qs.filter(date__year=y, date__month=m)
        except ValueError:
            pass

    qs = qs.prefetch_related('photos').order_by('-date')
    try:
        tz_offset = int(request.GET.get('tz', 0))
    except (TypeError, ValueError):
        tz_offset = 0
    qs = list(qs)
    activities = _journal_activity_lines(request.user, [e.date for e in qs], tz_offset)
    entries = []
    # The calendar's month calls don't show covers, so only the unscoped list gets
    # previews: the newest 40 photo-less entries, the rest keep their emoji.
    previews_left = 0 if (year and month) else 40
    for e in qs:
        photos = list(e.photos.all())
        snippet = e.body.strip().split('\n')[0][:140] if e.body else ''
        track = None
        if not photos and previews_left > 0:
            previews_left -= 1
            track = _journal_day_preview(request.user, e.date, tz_offset)
        entries.append({
            'date': e.date.isoformat(),
            'title': e.title,
            'snippet': snippet,
            'quick_note': e.quick_note,
            'mood': e.mood,
            'weather': e.weather,
            'is_favorite': e.is_favorite,
            'photo_count': len(photos),
            'cover': (photos[0].thumbnail.url if photos[0].thumbnail else photos[0].image.url) if photos else None,
            'word_count': len(e.body.split()) if e.body else 0,
            'location_name': e.location_name,
            'track': track,
            'activities': activities.get(e.date, []),
        })
    return JsonResponse({'entries': entries})


@login_required
@require_POST
@journal_unlock_required
def journal_recap_api(request):
    """Write an AI recap of the past few days for the Journals side panel.

    POST rather than GET because every call spends the user's provider credits,
    so a prefetch must not be able to trigger one, and it is rate limited for
    the same reason. CSRF-checked, the page sends the token; the app has no
    caller here. The result goes back in this response and is stored nowhere."""
    from . import ai_tasks, journal_recap
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.ai_configured:
        return JsonResponse({'error': 'AI is not set up.', 'setup': True}, status=503)
    if _rate_limited(request, 'journal_recap', _JOURNAL_RECAP_LIMIT, 3600,
                     identifier=str(request.user.id), include_ip=False):
        return JsonResponse({'error': 'That is a lot of recaps for one hour. Try again later.'}, status=429)
    try:
        recap = journal_recap.build_recap(profile)
    except (ai_tasks.AIProviderError, journal_recap.RecapError) as e:
        return JsonResponse({'error': str(e)}, status=502)
    except Exception:
        logger.exception('journal_recap_api failed')
        return JsonResponse({'error': 'Something went wrong writing your recap.'}, status=500)
    response = JsonResponse(recap)
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@require_POST
def year_ago_api(request):
    """The header's "a year ago today" line.

    POST because a miss spends the user's provider credits, so a prefetch or
    link preview must not trigger one. Lines are normally written ahead of time
    by the 2am sweep (``year_ago_tasks``) and every line is saved
    (``YearAgoRecap``), so this usually just reads a row; only a miss counts
    toward the rate limit. AI not set up, or nothing recorded that day, is a
    quiet ``status`` (no error), because the header just shows nothing in both
    cases."""
    from . import ai_tasks, year_ago
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.ai_configured:
        return _no_store(JsonResponse({'status': 'unavailable'}))
    try:
        offset = int(request.POST.get('offset') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid offset.'}, status=400)
    day, offset = year_ago.target_day(timezone.localtime().date(), offset)
    known = year_ago.saved_line(profile, day) is not None or year_ago.is_known_empty(profile, day)
    if not known and _rate_limited(request, 'year_ago', _YEAR_AGO_LIMIT, 3600,
                                   identifier=str(request.user.id), include_ip=False):
        return JsonResponse({'error': 'Too many requests.'}, status=429)
    try:
        # Only the chip's own day marks the account as one that uses it.
        result = year_ago.build_year_ago(profile, offset, viewed=offset == 0)
    except (ai_tasks.AIProviderError, year_ago.YearAgoError) as e:
        return JsonResponse({'error': str(e)}, status=502)
    except Exception:
        logger.exception('year_ago_api failed')
        return JsonResponse({'error': 'Something went wrong.'}, status=500)
    return _no_store(JsonResponse(result))


def _no_store(response):
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@journal_unlock_required
def journal_stats_api(request):
    """Streaks + lifetime journaling stats."""
    dates = list(JournalEntry.objects.filter(user=request.user).values_list('date', flat=True))
    streaks = _journal_compute_streaks(dates)
    today = timezone.localdate()
    this_year = sum(1 for d in dates if d.year == today.year)
    this_month = sum(1 for d in dates if d.year == today.year and d.month == today.month)
    words = 0
    for body in JournalEntry.objects.filter(user=request.user).values_list('body', flat=True):
        if body:
            words += len(body.split())
    photos = JournalPhoto.objects.filter(entry__user=request.user).count()
    return JsonResponse({
        'current_streak': streaks['current'],
        'longest_streak': streaks['longest'],
        'total_entries': streaks['total'],
        'this_year': this_year,
        'this_month': this_month,
        'total_words': words,
        'total_photos': photos,
        'entry_dates': [d.isoformat() for d in sorted(dates)],
    })


@login_required
@journal_unlock_required
def journal_detail_api(request, date_str):
    """Return one entry (or an empty shell) plus that day's track + map stats."""
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)

    entry = JournalEntry.objects.filter(user=request.user, date=d).prefetch_related('photos').first()
    track = _journal_day_track(request.user, d, request.GET.get('tz', 0))

    if entry:
        entry_data = {
            'exists': True,
            'date': entry.date.isoformat(),
            'title': entry.title,
            'body': entry.body,
            'quick_note': entry.quick_note,
            'mood': entry.mood,
            'weather': entry.weather,
            'is_favorite': entry.is_favorite,
            'location_name': entry.location_name,
            'pin': [entry.pin_longitude, entry.pin_latitude] if entry.pin_latitude is not None else None,
            'photos': [_journal_serialize_photo(p) for p in entry.photos.all()],
            'created_at': entry.created_at.isoformat(),
            'updated_at': entry.updated_at.isoformat(),
        }
    else:
        entry_data = {
            'exists': False,
            'date': d.isoformat(),
            'title': '', 'body': '', 'quick_note': '', 'mood': '', 'weather': '',
            'is_favorite': False, 'location_name': '', 'pin': None, 'photos': [],
        }

    return JsonResponse({'entry': entry_data, 'track': track,
                         'activities': _journal_day_activities(request.user, d, request.GET.get('tz', 0))})


_JOURNAL_AUTOFILL_LIMIT = 40   # per account, per hour: each call spends provider credits
_JOURNAL_WEATHER_LIMIT = 120   # per account, per hour
_JOURNAL_SETTINGS = ('journal_auto_title', 'journal_auto_mood', 'journal_auto_weather')


def _journal_settings_payload(profile):
    out = {k.replace('journal_', ''): getattr(profile, k) for k in _JOURNAL_SETTINGS}
    out['ai_available'] = profile.ai_configured
    out['hide_quick_notes'] = profile.hide_quick_notes
    out['lock_enabled'] = profile.journal_lock_enabled
    return out


@login_required
@require_http_methods(["GET", "POST"])
def journal_settings_api(request):
    """The Journals settings cog. Each toggle autosaves alone, so a POST applies
    only the keys it carries."""
    profile = request.user.profile
    if request.method == 'POST':
        try:
            data = _json_object(request.body or b'{}')
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        changed = []
        for field in _JOURNAL_SETTINGS:
            key = field.replace('journal_', '')
            if key in data:
                setattr(profile, field, bool(data[key]))
                changed.append(field)
        if 'hide_quick_notes' in data:
            # Settings → Privacy: keep the day's quick note off the map.
            profile.hide_quick_notes = bool(data['hide_quick_notes'])
            changed.append('hide_quick_notes')
        if changed:
            profile.save(update_fields=changed)
    return JsonResponse(_journal_settings_payload(profile))


@login_required
@journal_unlock_required
def journal_weather_api(request, date_str):
    """A day's weather for a blank field. Reads only: the value is saved with the
    entry, so opening a day and leaving creates nothing."""
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)
    if not request.user.profile.journal_auto_weather:
        return JsonResponse({'weather': ''})
    if _rate_limited(request, 'journal_weather', _JOURNAL_WEATHER_LIMIT, 3600,
                     identifier=f'u{request.user.id}', include_ip=False):
        return JsonResponse({'weather': ''})
    from . import journal_assist
    entry = JournalEntry.objects.filter(user=request.user, date=d).first()
    return JsonResponse({'weather': journal_assist.weather_for(request.user, d, entry)})


@login_required
@require_POST
@journal_unlock_required
def journal_autofill_api(request, date_str):
    """Fill a saved entry's blank title / mood / daily note with the user's AI
    provider. ``?note=0`` leaves the note alone: the editor sends it when the
    note was touched in this sitting, and an empty note then counts as cleared,
    so the AI never fills it again (the night run included)."""
    from . import ai_tasks, journal_assist
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)
    profile = request.user.profile
    if not profile.ai_configured:
        return JsonResponse({'error': 'Set up an AI provider in Settings first.'}, status=400)
    entry = get_object_or_404(JournalEntry, user=request.user, date=d)
    if _rate_limited(request, 'journal_autofill', _JOURNAL_AUTOFILL_LIMIT, 3600,
                     identifier=f'u{request.user.id}', include_ip=False):
        return JsonResponse({'error': 'Too many requests. Try again later.'}, status=429)
    want_note = request.GET.get('note') != '0'
    if not want_note and profile.journal_auto_title and entry.body.strip() and not entry.quick_note.strip():
        journal_assist.mark_note_cleared(entry)
    try:
        return JsonResponse(journal_assist.autofill(profile, entry, note=want_note))
    except (ai_tasks.AIProviderError, journal_assist.AutofillError) as e:
        return JsonResponse({'error': str(e)}, status=502)


@login_required
@require_POST
@journal_unlock_required
def journal_title_missing_api(request):
    """Give untitled days a title (a few per call, newest first). Gated by the
    same "AI title" toggle as the on-close autofill, since it sends the entry
    to the user's provider."""
    from . import ai_tasks, journal_assist
    profile = request.user.profile
    if not (profile.ai_configured and profile.journal_auto_title):
        return JsonResponse({'titled': {}, 'remaining': 0})
    if _rate_limited(request, 'journal_autofill', _JOURNAL_AUTOFILL_LIMIT, 3600,
                     identifier=f'u{request.user.id}', include_ip=False):
        return JsonResponse({'error': 'Too many requests. Try again later.'}, status=429)
    try:
        titled, left = journal_assist.title_untitled(profile)
    except (ai_tasks.AIProviderError, journal_assist.AutofillError) as e:
        return JsonResponse({'error': str(e)}, status=502)
    return JsonResponse({'titled': titled, 'remaining': left})


@login_required
@require_POST
@journal_unlock_required
def journal_move_api(request, date_str):
    """Move an entry, with its photos, to another day. There is one entry per
    day, so a taken day is refused rather than merged."""
    d = _journal_parse_date(date_str)
    try:
        target = _journal_parse_date(str(json.loads(request.body or b'{}').get('date') or ''))
    except (json.JSONDecodeError, ValueError, AttributeError):
        target = None
    if d is None or target is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)
    entry = JournalEntry.objects.filter(user=request.user, date=d).first()
    if entry is None:
        return JsonResponse({'error': 'Nothing saved for this day yet.'}, status=404)
    if target == d:
        return JsonResponse({'status': 'ok', 'date': d.isoformat()})
    if JournalEntry.objects.filter(user=request.user, date=target).exists():
        return JsonResponse({'error': 'There is already an entry on that day.'}, status=409)
    # Weather that was filled in for the old day would now describe the wrong
    # one. A value that differs from the old day's lookup was typed: it stays.
    fields = ['date', 'updated_at']
    if entry.weather and request.user.profile.journal_auto_weather:
        from . import journal_assist
        if entry.weather == journal_assist.weather_for(request.user, d, entry):
            entry.weather = journal_assist.weather_for(request.user, target, entry)
            fields.append('weather')
    entry.date = target
    try:
        with transaction.atomic():
            entry.save(update_fields=fields)
    except IntegrityError:
        return JsonResponse({'error': 'There is already an entry on that day.'}, status=409)
    return JsonResponse({'status': 'ok', 'date': target.isoformat(), 'weather': entry.weather})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
@journal_unlock_required
def journal_save_api(request, date_str):
    """Create or update the entry for a day (idempotent upsert)."""
    err = _require_api_intent(request)
    if err:
        return err
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)

    # Every field is checked before the row is fetched or created, so a body
    # with a wrong type is a 400 and leaves no empty entry behind.
    try:
        data = json_body.object_body(request)
        fields = {}
        for key, max_len in (('title', 300), ('body', None), ('mood', 20),
                             ('weather', 60), ('location_name', 300)):
            if key in data:
                fields[key] = json_body.text(data, key, max_len)
        if 'quick_note' in data:
            fields['quick_note'] = json_body.text(data, 'quick_note', strip=True)[:_QUICK_NOTE_MAX]
        if 'is_favorite' in data:
            fields['is_favorite'] = bool(data.get('is_favorite'))
        if 'pin' in data:
            pin = data.get('pin')
            if pin and isinstance(pin, (list, tuple)) and len(pin) == 2:
                fields['pin_longitude'] = json_body.finite_float(pin[0], 'pin', -180, 180)
                fields['pin_latitude'] = json_body.finite_float(pin[1], 'pin', -90, 90)
            else:
                fields['pin_latitude'] = fields['pin_longitude'] = None
    except json_body.BadBody as e:
        return e.response()

    entry, _ = JournalEntry.objects.get_or_create(user=request.user, date=d)
    for key, value in fields.items():
        setattr(entry, key, value)
    touched = list(fields)
    # Only what this request carried: a full-row save wrote back every other
    # field as read above, so a quick-note save from the map and a journal
    # save from the editor racing each other lost one of the two.
    if touched:
        entry.save(update_fields=touched + ['updated_at'])

    return JsonResponse({'status': 'ok', 'date': entry.date.isoformat()})


@login_required
@csrf_exempt
@require_http_methods(["POST", "DELETE"])
@journal_unlock_required
def journal_delete_api(request, date_str):
    err = _require_api_intent(request)
    if err:
        return err
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)
    JournalEntry.objects.filter(user=request.user, date=d).delete()
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
@journal_unlock_required
def journal_photos_api(request, date_str):
    """Upload one or more photos to a day's entry (creates the entry if needed)."""
    err = _require_api_intent(request)
    if err:
        return err
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)

    entry, _ = JournalEntry.objects.get_or_create(user=request.user, date=d)
    existing = entry.photos.count()
    photos = request.FILES.getlist('photos')
    created = []
    for i, photo_file in enumerate(photos):
        if existing + len(created) >= 20:
            break
        if photo_file.size > 15 * 1024 * 1024:
            continue
        try:
            full_file, thumb_file = resize_photo(photo_file)
        except Exception:
            continue
        p = JournalPhoto.objects.create(
            entry=entry, image=full_file, thumbnail=thumb_file,
            order=existing + i,
        )
        created.append(_journal_serialize_photo(p))
    return JsonResponse({'status': 'ok', 'photos': created})


@login_required
@csrf_exempt
@require_http_methods(["POST", "DELETE"])
@journal_unlock_required
def journal_photo_delete_api(request, photo_id):
    err = _require_api_intent(request)
    if err:
        return err
    photo = get_object_or_404(JournalPhoto, id=photo_id, entry__user=request.user)
    photo.delete()
    return JsonResponse({'status': 'ok'})


# ---------------------------------------------------------------------------
# Quick notes ("what I did today")
# ---------------------------------------------------------------------------
# A day's quick note lives on its JournalEntry (``quick_note``), so Journals
# shows it on that day. The reverse is deliberately not true: these endpoints
# and the map only ever return the note, never the journal's title or body.

_QUICK_NOTE_MAX = 2000
_QUICK_NOTE_LIST_MAX = 400


def _quick_note_payload(entry):
    return {
        'date': entry.date.isoformat(),
        'note': entry.quick_note,
        'updated_at': entry.updated_at.isoformat(),
    }


def _journal_entry_is_blank(entry):
    """True when nothing but the (now empty) quick note made this entry. Weather
    is left out: Journals fills it in itself, so it is not something written."""
    return not (entry.quick_note.strip() or entry.title.strip() or entry.body.strip()
                or entry.mood or entry.is_favorite or entry.location_name
                or entry.pin_latitude is not None or entry.photos.exists())


@login_required
def quick_notes_list_api(request):
    """Notes with text between ``start`` and ``end`` (inclusive YYYY-MM-DD, either
    optional), newest first. The map asks for the days its range covers."""
    qs = JournalEntry.objects.filter(user=request.user).exclude(quick_note='')
    start = _journal_parse_date(request.GET.get('start') or '')
    end = _journal_parse_date(request.GET.get('end') or '')
    if (request.GET.get('start') and start is None) or (request.GET.get('end') and end is None):
        return JsonResponse({'error': 'Invalid date'}, status=400)
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    notes = [_quick_note_payload(e) for e in qs.order_by('-date')[:_QUICK_NOTE_LIST_MAX]]
    return JsonResponse({'notes': notes})


@login_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
def quick_note_api(request, date_str):
    """Read or write one day's note. POST ``{"note": "..."}``; an empty note
    clears it, and removes the entry too when the note was all it held."""
    d = _journal_parse_date(date_str)
    if d is None:
        return JsonResponse({'error': 'Invalid date'}, status=400)
    if request.method == 'GET':
        entry = JournalEntry.objects.filter(user=request.user, date=d).first()
        if entry is None:
            return JsonResponse({'date': d.isoformat(), 'note': '', 'updated_at': None})
        return JsonResponse(_quick_note_payload(entry))

    err = _require_api_intent(request)
    if err:
        return err
    try:
        data = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict) or not isinstance(data.get('note', ''), str):
        return JsonResponse({'error': 'note must be a string'}, status=400)
    note = (data.get('note') or '').strip()
    if len(note) > _QUICK_NOTE_MAX:
        return JsonResponse({'error': f'Keep it under {_QUICK_NOTE_MAX} characters.'}, status=400)

    if not note:
        entry = JournalEntry.objects.filter(user=request.user, date=d).first()
        if entry is not None:
            entry.quick_note = ''
            if _journal_entry_is_blank(entry):
                entry.delete()
            else:
                entry.save(update_fields=['quick_note', 'updated_at'])
                from . import journal_assist
                journal_assist.mark_note_cleared(entry)   # removed on purpose: no AI refill
        return JsonResponse({'date': d.isoformat(), 'note': '', 'updated_at': None})

    try:
        with transaction.atomic():
            entry, _ = JournalEntry.objects.get_or_create(user=request.user, date=d)
    except IntegrityError:
        # A second save for the same day raced this one: the row exists now.
        entry = JournalEntry.objects.get(user=request.user, date=d)
    entry.quick_note = note
    entry.save(update_fields=['quick_note', 'updated_at'])
    return JsonResponse(_quick_note_payload(entry))


# ---------------------------------------------------------------------------
# Admin panel
# ---------------------------------------------------------------------------

def _require_admin(request):
    """Return a 403 JsonResponse if the requesting user is not an admin, else None."""
    if not request.user.is_authenticated:
        from django.http import HttpResponseForbidden
        return HttpResponseForbidden()
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.is_admin:
        return JsonResponse({'error': 'Admin access required.'}, status=403)
    return None


@login_required
def admin_panel_view(request):
    """Instance admin panel — user management and the instance-wide custom JS snippet."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.is_admin:
        return redirect('tracker:settings')
    site_config = SiteConfig.load()
    return render(request, 'tracker/admin_panel.html', {
        'site_custom_js': site_config.custom_js,
        'site_contact_email': site_config.contact_email,
        'site_turnstile_enabled': site_config.turnstile_enabled,
        'site_turnstile_site_key': site_config.turnstile_site_key,
        'site_turnstile_secret_set': bool(site_config.turnstile_secret_key),
        'site_carto_api_key': site_config.carto_api_key,
        'site_fcm_project_id': site_config.fcm_project_id,
        'site_fcm_configured': bool(site_config.fcm_service_account_json),
        'site_aerodatabox_provider': site_config.aerodatabox_provider,
        'site_aerodatabox_set': bool(site_config.aerodatabox_key),
        'site_opensky_client_id': site_config.opensky_client_id,
        'site_opensky_secret_set': bool(site_config.opensky_client_secret),
        'site_web_search_provider': site_config.web_search_provider,
        'site_web_search_url': site_config.web_search_url,
        'site_web_search_key_set': bool(site_config.web_search_key),
        'opensky_usage': _opensky_usage(),
        'auto_download_roads': site_config.auto_download_roads,
        'auto_download_subway': site_config.auto_download_subway,
        'auto_download_pois': site_config.auto_download_pois,
        'auto_download_boundaries': site_config.auto_download_boundaries,
        'auto_download_water': site_config.auto_download_water,
    })


@login_required
def admin_users_api(request):
    """List all users with activity stats for the admin panel user management section."""
    err = _require_admin(request)
    if err:
        return err

    from django.contrib.auth.models import User as AuthUser
    users = list(
        AuthUser.objects.select_related('profile')
        .prefetch_related('devices')
        .order_by('date_joined')
        .values(
            'id', 'username', 'email', 'date_joined', 'last_login', 'is_active',
        )
    )
    # Annotate with location count and is_admin from profile.
    profiles = {p.user_id: p for p in UserProfile.objects.all()}
    loc_counts = dict(
        Location.objects.values('device__user').annotate(n=Count('id')).values_list('device__user', 'n')
    )
    device_counts = dict(
        Device.objects.values('user').annotate(n=Count('id')).values_list('user', 'n')
    )
    result = []
    for u in users:
        uid = u['id']
        profile = profiles.get(uid)
        result.append({
            'id': uid,
            'username': u['username'],
            'email': u['email'],
            'date_joined': u['date_joined'].isoformat() if u['date_joined'] else None,
            'last_login': u['last_login'].isoformat() if u['last_login'] else None,
            'is_active': u['is_active'],
            'is_admin': profile.is_admin if profile else False,
            'is_self': uid == request.user.id,
            'location_count': loc_counts.get(uid, 0),
            'device_count': device_counts.get(uid, 0),
        })
    return JsonResponse({'users': result}, encoder=DjangoJSONEncoder)


@login_required
@require_POST
def admin_toggle_admin_api(request, user_id):
    """Toggle the is_admin flag on another user. Self-demotion is blocked."""
    err = _require_admin(request)
    if err:
        return err
    if user_id == request.user.id:
        return JsonResponse({'error': 'Cannot change your own admin status.'}, status=400)
    from django.contrib.auth.models import User as AuthUser
    target = get_object_or_404(AuthUser, id=user_id)
    profile, _ = UserProfile.objects.get_or_create(user=target)
    profile.is_admin = not profile.is_admin
    profile.save(update_fields=['is_admin'])
    _log_action(request, 'admin_toggle',
                description=f"{target.username} -> is_admin={profile.is_admin}")
    return JsonResponse({'ok': True, 'is_admin': profile.is_admin})


def _admin_user_detail(target):
    """The fields the admin Edit-user dialog reads and writes."""
    profile, _ = UserProfile.objects.get_or_create(user=target)
    return {
        'id': target.id,
        'username': target.username,
        'email': target.email,
        'is_active': target.is_active,
        'has_password': target.has_usable_password(),
        'email_verified': profile.email_verified,
        'totp_enabled': profile.totp_enabled,
        'backup_codes_left': TOTPBackupCode.objects.filter(user=target, used_at__isnull=True).count(),
        'known_devices': KnownDevice.objects.filter(user=target).count(),
        'email_enabled': email_enabled(),
    }


@login_required
def admin_user_detail_api(request, user_id):
    """GET one user's account fields for the admin Edit-user dialog."""
    err = _require_admin(request)
    if err:
        return err
    from django.contrib.auth.models import User as AuthUser
    target = get_object_or_404(AuthUser, id=user_id)
    return JsonResponse({'user': _admin_user_detail(target), 'is_self': target.id == request.user.id})


@login_required
@require_POST
def admin_update_user_api(request, user_id):
    """Edit another account: username, email, verification, active flag,
    password, and the recovery levers for a locked-out user (turn off 2FA,
    forget trusted devices, email a reset link).

    Every key is optional — only what is present is changed. 2FA can only be
    turned *off* here: enabling it needs the user to scan a secret into their
    own authenticator app, which an admin cannot do for them.
    """
    err = _require_admin(request)
    if err:
        return err
    try:
        data = _json_object(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid JSON.'}, status=400)

    from django.contrib.auth.models import User as AuthUser
    target = get_object_or_404(AuthUser, id=user_id)
    is_self = target.id == request.user.id
    profile, _ = UserProfile.objects.get_or_create(user=target)
    changes = []
    user_fields = []
    profile_fields = []

    if 'username' in data:
        username = (data.get('username') or '').strip()
        if username != target.username:
            if not username or len(username) > 150:
                return JsonResponse({'error': 'Username must be 1-150 characters.'}, status=400)
            from django.contrib.auth.validators import UnicodeUsernameValidator
            from django.core.exceptions import ValidationError
            try:
                UnicodeUsernameValidator()(username)
            except ValidationError:
                return JsonResponse({'error': 'Username may only contain letters, digits and @/./+/-/_.'}, status=400)
            if AuthUser.objects.filter(username__iexact=username).exclude(id=target.id).exists():
                return JsonResponse({'error': 'That username is already taken.'}, status=400)
            changes.append(f'username {target.username}->{username}')
            target.username = username
            user_fields.append('username')

    if 'email' in data:
        email = (data.get('email') or '').strip()
        if email != target.email:
            if email:
                from django.core.validators import validate_email
                from django.core.exceptions import ValidationError
                try:
                    validate_email(email)
                except ValidationError:
                    return JsonResponse({'error': 'Enter a valid email address.'}, status=400)
                # Same rule as SignUpForm.clean_email, so email login stays unambiguous.
                if AuthUser.objects.filter(email__iexact=email).exclude(id=target.id).exists():
                    return JsonResponse({'error': 'Another account already uses that email.'}, status=400)
            changes.append(f'email -> {email or "(none)"}')
            target.email = email
            user_fields.append('email')

    if 'is_active' in data:
        active = bool(data.get('is_active'))
        if active != target.is_active:
            if is_self and not active:
                return JsonResponse({'error': 'Cannot deactivate your own account.'}, status=400)
            target.is_active = active
            user_fields.append('is_active')
            changes.append(f'is_active={active}')

    password = data.get('password') or ''
    if password:
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError
        try:
            validate_password(password, target)
        except ValidationError as e:
            return JsonResponse({'error': ' '.join(e.messages)}, status=400)
        # set_password rotates the session auth hash, so the user's existing
        # sessions are signed out by it.
        target.set_password(password)
        user_fields.append('password')
        changes.append('password set')

    if 'email_verified' in data:
        verified = bool(data.get('email_verified'))
        if verified != profile.email_verified:
            profile.email_verified = verified
            profile_fields.append('email_verified')
            changes.append(f'email_verified={verified}')

    if data.get('disable_totp') and (profile.totp_enabled or profile.totp_secret):
        profile.totp_enabled = False
        profile.totp_secret = ''
        profile_fields += ['totp_enabled', 'totp_secret']
        TOTPBackupCode.objects.filter(user=target).delete()
        changes.append('2FA disabled')

    if data.get('forget_devices'):
        n, _ = KnownDevice.objects.filter(user=target).delete()
        changes.append(f'forgot {n} trusted devices')

    if user_fields:
        target.save(update_fields=user_fields)
    if profile_fields:
        profile.save(update_fields=list(dict.fromkeys(profile_fields)))
    if 'password' in user_fields and is_self:
        from django.contrib.auth import update_session_auth_hash
        update_session_auth_hash(request, target)

    reset_sent = False
    if data.get('send_reset'):
        if not email_enabled():
            return JsonResponse({'error': 'SMTP is not configured on this instance.'}, status=400)
        if not target.email:
            return JsonResponse({'error': 'This account has no email address.'}, status=400)
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.http import urlsafe_base64_encode
        from django.utils.encoding import force_bytes
        uid = urlsafe_base64_encode(force_bytes(target.pk))
        token = default_token_generator.make_token(target)
        url = request.build_absolute_uri(f'/reset/{uid}/{token}/')
        send_password_reset_email(target.email, url, target.username)
        reset_sent = True
        changes.append('reset link emailed')

    if changes:
        _log_action(request, 'admin_edit_user',
                    description=f"{target.username}: " + '; '.join(changes))
    return JsonResponse({'ok': True, 'user': _admin_user_detail(target), 'reset_sent': reset_sent})


@login_required
@require_POST
def admin_delete_user_api(request, user_id):
    """Delete another user and all their data. Self-deletion is blocked."""
    err = _require_admin(request)
    if err:
        return err
    if user_id == request.user.id:
        return JsonResponse(
            {'error': 'Cannot delete your own account here. Use Settings → Danger zone.'},
            status=400,
        )
    from django.contrib.auth.models import User as AuthUser
    target = get_object_or_404(AuthUser, id=user_id)
    username = target.username
    # Log before delete (the acting admin survives; the target's own action rows
    # SET_NULL). Record on the admin's behalf so the audit row keeps a valid FK.
    _log_action(request, 'admin_delete_user', description=f"deleted user {username}")
    # Everything the user owns (devices, locations, …) cascades on delete.
    delete_user_and_media(target)
    return JsonResponse({'ok': True, 'deleted': username})


# ---------------------------------------------------------------------------
# Admin logging & monitoring
#
# Restored + extended from the pre-0036 admin logging. AccessLog is the
# high-volume per-request log (pruned by retention); ActionLog holds the
# low-volume kept-long-term events (logins/signups/errors/admin actions);
# DailyLogRollup preserves per-day aggregates forever so long-range graphs
# survive pruning. All endpoints are admin-only via _require_admin.
# ---------------------------------------------------------------------------

# How far back each dashboard window looks, and whether it buckets by hour or day.
_ADMIN_RANGES = {
    '24h': (timedelta(hours=24), 'hour'),
    '7d': (timedelta(days=7), 'hour'),
    '30d': (timedelta(days=30), 'day'),
    'all': (None, 'day'),
}


def _admin_daily_series(since_date):
    """Per-day {date, requests, unique_ips, unique_users, logins, signups, errors}
    from DailyLogRollup (historical, survives pruning) merged with a live
    aggregation of AccessLog/ActionLog for any recent days not yet rolled up
    (today + anything after the last rollup). since_date=None ⇒ whole history."""
    from django.db.models.functions import TruncDate
    from .models import AccessLog, ActionLog, DailyLogRollup

    # Admin traffic buckets stay on UTC days, explicitly, even though
    # UserTimezoneMiddleware has activated the viewing admin's own zone. The
    # DailyLogRollup rows this merges with are written per UTC day by
    # log_cleanup_tasks (a thread with no active zone), so bucketing the live
    # tail locally would put two different definitions of "a day" in one chart.
    # This is instance-wide operational data, not the admin's own travel.

    rollups = DailyLogRollup.objects.all()
    if since_date:
        rollups = rollups.filter(date__gte=since_date)
    by_date = {
        r.date: {
            'date': r.date.isoformat(),
            'requests': r.requests, 'unique_ips': r.unique_ips,
            'unique_users': r.unique_users, 'logins': r.logins,
            'signups': r.signups, 'errors': r.errors,
        }
        for r in rollups
    }

    # Live-aggregate the not-yet-rolled-up tail (dates strictly after the last
    # rollup, or everything if there are no rollups yet), so today shows current.
    last_rollup = DailyLogRollup.objects.order_by('-date').values_list('date', flat=True).first()
    acc = AccessLog.objects.all()
    act = ActionLog.objects.all()
    if last_rollup is not None:
        live_from = last_rollup + timedelta(days=1)
        naive = datetime.combine(live_from, dt_time.min)
        live_from_dt = timezone.make_aware(naive, dt_timezone.utc) if timezone.is_naive(naive) else naive
        acc = acc.filter(timestamp__gte=live_from_dt)
        act = act.filter(timestamp__gte=live_from_dt)
    elif since_date:
        naive = datetime.combine(since_date, dt_time.min)
        since_dt = timezone.make_aware(naive, dt_timezone.utc) if timezone.is_naive(naive) else naive
        acc = acc.filter(timestamp__gte=since_dt)
        act = act.filter(timestamp__gte=since_dt)

    req_by_day = dict(
        acc.annotate(d=TruncDate('timestamp', tzinfo=dt_timezone.utc)).values('d')
        .annotate(n=Count('id')).values_list('d', 'n')
    )
    ip_by_day = dict(
        acc.exclude(ip_address__isnull=True).annotate(d=TruncDate('timestamp', tzinfo=dt_timezone.utc))
        .values('d').annotate(n=Count('ip_address', distinct=True)).values_list('d', 'n')
    )
    usr_by_day = dict(
        acc.filter(user__isnull=False).annotate(d=TruncDate('timestamp', tzinfo=dt_timezone.utc))
        .values('d').annotate(n=Count('user', distinct=True)).values_list('d', 'n')
    )
    act_by_day = {}
    for row in (act.annotate(d=TruncDate('timestamp', tzinfo=dt_timezone.utc)).values('d', 'action')
                .annotate(n=Count('id'))):
        act_by_day.setdefault(row['d'], {}).update({row['action']: row['n']})

    live_dates = set(req_by_day) | set(act_by_day)
    for d in live_dates:
        if since_date and d < since_date:
            continue
        actions = act_by_day.get(d, {})
        by_date[d] = {
            'date': d.isoformat(),
            'requests': req_by_day.get(d, 0),
            'unique_ips': ip_by_day.get(d, 0),
            'unique_users': usr_by_day.get(d, 0),
            'logins': actions.get('login', 0),
            'signups': actions.get('signup', 0),
            'errors': actions.get('error', 0),
        }

    return [by_date[d] for d in sorted(by_date)]


_ADMIN_MAX_IPS = 500
_ADMIN_OVERVIEW_TTL = 60


@login_required
def admin_overview_api(request):
    """Monitoring dashboard: stat tiles, a request-volume time series, status /
    top-path / top-IP / top-country breakdowns, and recent events."""
    err = _require_admin(request)
    if err:
        return err

    from django.db.models.functions import TruncHour
    from .models import AccessLog, ActionLog

    rng = request.GET.get('range', '24h')
    if rng not in _ADMIN_RANGES:
        rng = '24h'

    # Cached for a minute. With ?range=all there is no timestamp filter, so the
    # five COUNT/DISTINCT passes, the Avg, the status GROUP BY and the top-path
    # GROUP BY (over an unindexed varchar(500)) each scan the whole AccessLog
    # table — on every dashboard refresh, uncached. A dashboard up to a minute
    # stale is indistinguishable from a live one; one costing seconds of DB CPU
    # per look is not.
    cache_key = f'admin_overview:{rng}'
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached, encoder=DjangoJSONEncoder)
    delta, gran = _ADMIN_RANGES[rng]
    now = timezone.now()
    since = (now - delta) if delta else None

    acc = AccessLog.objects.all()
    act = ActionLog.objects.all()
    if since:
        acc = acc.filter(timestamp__gte=since)
        act = act.filter(timestamp__gte=since)

    # Time series. Buckets are pinned to UTC for the same reason the daily
    # series is — see _admin_daily_series.
    if gran == 'hour':
        buckets = list(
            acc.annotate(t=TruncHour('timestamp', tzinfo=dt_timezone.utc)).values('t')
            .annotate(n=Count('id')).order_by('t').values_list('t', 'n')
        )
        act_buckets = {}
        for row in (act.annotate(t=TruncHour('timestamp', tzinfo=dt_timezone.utc)).values('t', 'action')
                    .annotate(n=Count('id'))):
            act_buckets.setdefault(row['t'], {})[row['action']] = row['n']
        series = [
            {
                't': t.isoformat(), 'requests': n,
                'logins': act_buckets.get(t, {}).get('login', 0),
                'signups': act_buckets.get(t, {}).get('signup', 0),
                'errors': act_buckets.get(t, {}).get('error', 0),
            }
            for t, n in buckets
        ]
    else:
        since_date = since.astimezone(dt_timezone.utc).date() if since else None
        series = [
            {
                't': d['date'], 'requests': d['requests'],
                'logins': d['logins'], 'signups': d['signups'], 'errors': d['errors'],
            }
            for d in _admin_daily_series(since_date)
        ]

    # Stat tiles. For hourly windows the raw rows are all present; for day
    # windows (30d/all) totals sum the series so pruned days still count.
    if gran == 'hour':
        total_requests = acc.count()
        unique_ips = acc.exclude(ip_address__isnull=True).values('ip_address').distinct().count()
        unique_users = acc.filter(user__isnull=False).values('user').distinct().count()
        logins = act.filter(action='login').count()
        signups = act.filter(action='signup').count()
        errors = act.filter(action='error').count()
    else:
        total_requests = sum(s['requests'] for s in series)
        logins = sum(s['logins'] for s in series)
        signups = sum(s['signups'] for s in series)
        errors = sum(s['errors'] for s in series)
        # Unique counts don't sum across days; report the best-effort distinct
        # over whatever raw AccessLog rows remain in the window.
        unique_ips = acc.exclude(ip_address__isnull=True).values('ip_address').distinct().count()
        unique_users = acc.filter(user__isnull=False).values('user').distinct().count()

    avg_val = acc.filter(response_ms__isnull=False).aggregate(a=Avg('response_ms'))['a']
    avg_ms = round(avg_val) if avg_val is not None else None

    status_breakdown = dict(
        acc.exclude(status_code__isnull=True).values('status_code')
        .annotate(n=Count('id')).values_list('status_code', 'n')
    )
    top_paths = list(
        acc.values('path').annotate(n=Count('id')).order_by('-n')[:15].values_list('path', 'n')
    )
    top_ips = list(
        acc.exclude(ip_address__isnull=True).values('ip_address')
        .annotate(n=Count('id')).order_by('-n')[:10].values_list('ip_address', 'n')
    )
    # Capped. This is a GROUP BY over every distinct IP in the range with no
    # LIMIT, materialised into a Python list and then resolved one at a time by
    # geoip_utils — on a public instance that is an unbounded list. The country
    # chart is a proportion, and the tail past a few hundred IPs cannot move it.
    ip_counts = list(
        acc.exclude(ip_address__isnull=True).values('ip_address')
        .annotate(n=Count('id')).order_by('-n')[:_ADMIN_MAX_IPS]
        .values_list('ip_address', 'n')
    )
    country_breakdown, unknown_country_count = geoip_utils.country_counts(ip_counts)
    recent_actions = list(
        act.select_related('user').order_by('-timestamp')[:20].values(
            'timestamp', 'action', 'description', 'ip_address', 'user__username'
        )
    )

    payload = {
        'range': rng,
        'granularity': gran,
        'total_requests': total_requests,
        'unique_ips': unique_ips,
        'unique_users': unique_users,
        'logins': logins,
        'signups': signups,
        'errors': errors,
        'avg_response_ms': avg_ms,
        'series': series,
        'status_breakdown': {str(k): v for k, v in status_breakdown.items()},
        'top_paths': [{'path': p, 'count': n} for p, n in top_paths],
        'top_ips': [{'ip': ip, 'count': n} for ip, n in top_ips],
        'top_countries': country_breakdown[:15],
        'unknown_country_count': unknown_country_count,
        'recent_actions': [
            {
                'timestamp': a['timestamp'].isoformat(),
                'action': a['action'],
                'description': a['description'],
                'ip': a['ip_address'],
                'username': a['user__username'],
            }
            for a in recent_actions
        ],
    }
    cache.set(cache_key, payload, _ADMIN_OVERVIEW_TTL)
    return JsonResponse(payload, encoder=DjangoJSONEncoder)


@login_required
def admin_access_logs_api(request):
    """Paginated access-log browse with optional ip/path/user/hours filters."""
    err = _require_admin(request)
    if err:
        return err
    from .models import AccessLog

    page = _int_param(request.GET.get('page'), 1, 1, 10 ** 6)
    per_page = _int_param(request.GET.get('per_page'), 50, 1, 200)
    ip_filter = request.GET.get('ip', '').strip()
    path_filter = request.GET.get('path', '').strip()
    user_filter = request.GET.get('user', '').strip()
    hours = request.GET.get('hours', '')

    qs = AccessLog.objects.select_related('user').order_by('-timestamp')
    if ip_filter:
        qs = qs.filter(ip_address__icontains=ip_filter)
    if path_filter:
        qs = qs.filter(path__icontains=path_filter)
    if user_filter:
        qs = qs.filter(user__username__icontains=user_filter)
    if hours:
        try:
            qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=_hours_param(hours)))
        except (ValueError, TypeError):
            pass

    total = qs.count()
    offset = (page - 1) * per_page
    rows = list(qs[offset:offset + per_page].values(
        'id', 'ip_address', 'user__username', 'path', 'method',
        'status_code', 'response_ms', 'timestamp', 'user_agent',
    ))
    return JsonResponse({
        'total': total, 'page': page, 'per_page': per_page,
        'rows': [
            {
                'id': r['id'], 'ip': r['ip_address'], 'user': r['user__username'],
                'path': r['path'], 'method': r['method'], 'status': r['status_code'],
                'ms': r['response_ms'], 'timestamp': r['timestamp'].isoformat(),
                'ua': r['user_agent'],
            }
            for r in rows
        ],
    }, encoder=DjangoJSONEncoder)


@login_required
def admin_action_logs_api(request):
    """Paginated event-log browse (logins/signups/errors/admin actions)."""
    err = _require_admin(request)
    if err:
        return err
    from .models import ActionLog

    page = _int_param(request.GET.get('page'), 1, 1, 10 ** 6)
    per_page = _int_param(request.GET.get('per_page'), 50, 1, 200)
    action_filter = request.GET.get('action', '').strip()
    hours = request.GET.get('hours', '')

    qs = ActionLog.objects.select_related('user').order_by('-timestamp')
    if action_filter == 'auth':
        qs = qs.filter(action__in=['login', 'logout', 'signup', 'login_fail'])
    elif action_filter == 'admin':
        qs = qs.filter(action__in=['admin_toggle', 'admin_edit_user', 'admin_delete_user', 'custom_js_save'])
    elif action_filter:
        qs = qs.filter(action=action_filter)
    if hours:
        try:
            qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=_hours_param(hours)))
        except (ValueError, TypeError):
            pass

    total = qs.count()
    offset = (page - 1) * per_page
    rows = list(qs[offset:offset + per_page].values(
        'id', 'user__username', 'action', 'description', 'ip_address', 'timestamp'
    ))
    return JsonResponse({
        'total': total, 'page': page, 'per_page': per_page,
        'rows': [
            {
                'id': r['id'], 'user': r['user__username'], 'action': r['action'],
                'description': r['description'], 'ip': r['ip_address'],
                'timestamp': r['timestamp'].isoformat(),
            }
            for r in rows
        ],
    }, encoder=DjangoJSONEncoder)


@login_required
def admin_log_config_api(request):
    """GET/POST the log retention settings on SiteConfig (admins only)."""
    err = _require_admin(request)
    if err:
        return err
    config = SiteConfig.load()
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, AttributeError, ValueError):
            data = request.POST
        if not hasattr(data, 'get'):
            return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
        # 0 keeps logs forever; past a century is a typo, and "abc" or 1e12
        # was a 500 (int() or the column refusing it), not a message.
        try:
            for key in ('access_log_retention_days', 'event_log_retention_days'):
                if key in data:
                    days = json_body.finite_float(data.get(key), key, 0, 36500)
                    setattr(config, key, int(days or 0))
        except json_body.BadBody as e:
            return e.response()
        config.save(update_fields=['access_log_retention_days', 'event_log_retention_days', 'updated_at'])
    return JsonResponse({
        'access_log_retention_days': config.access_log_retention_days,
        'event_log_retention_days': config.event_log_retention_days,
    })


# ---------------------------------------------------------------------------
# In-app mobile updates
#
# The Android app is sideloaded (no Play Store). CI publishes a signed APK as a
# GitHub Release asset (Roamly<version>.apk) on every `mobile-v*` tag. These two
# endpoints let the app check for and download a newer build while only ever
# talking to its own configured server — the server proxies GitHub.
# ---------------------------------------------------------------------------

_MOBILE_RELEASE_CACHE_KEY = 'mobile_latest_release'
_MOBILE_RELEASE_TTL = 900  # 15m — GitHub unauth API is 60 req/hr/IP; well under.
# Minimum spacing between forced (?refresh=1) GitHub fetches, so the public
# bypass can't be used to burn through GitHub's rate limit.
_MOBILE_RELEASE_REFRESH_COOLDOWN_KEY = 'mobile_latest_release_refresh_lock'
_MOBILE_RELEASE_REFRESH_COOLDOWN = 120  # 2m


def _mobile_version_key(version):
    """Sort key for ``1.55.0`` / ``1.55.0-rc2``: a test build sorts before its
    final release. None for anything else."""
    m = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-rc(\d+))?', version)
    if m is None:
        return None
    major, minor, patch, rc = m.groups()
    return (int(major), int(minor), int(patch), rc is None, int(rc or 0))


def _parse_mobile_release(data):
    """Our metadata for one GitHub release, or None if it has no version or APK."""
    tag = data.get('tag_name') or ''
    version_name = tag[len('mobile-v'):] if tag.startswith('mobile-v') else tag.lstrip('v')
    apk = None
    for asset in data.get('assets') or []:
        name = asset.get('name') or ''
        if name.lower().endswith('.apk'):
            apk = asset
            break
    if not version_name or apk is None:
        return None
    return {
        'version_name': version_name,
        'tag': tag,
        'asset_name': apk.get('name'),
        'asset_url': apk.get('browser_download_url'),
        'size': apk.get('size') or 0,
        # GitHub's own "sha256:<hex>" of the asset, when it provides one.
        'digest': apk.get('digest') or '',
        'release_notes': data.get('body') or '',
    }


def _newest_mobile_release(releases):
    """The highest-versioned published `mobile-v*` release in GitHub's list, test
    builds (`-rcN`) included. By version, not by date: a fix for an older line
    published later must not hide a newer build."""
    best = None
    for data in releases:
        if data.get('draft') or not (data.get('tag_name') or '').startswith('mobile-v'):
            continue
        parsed = _parse_mobile_release(data)
        key = _mobile_version_key(parsed['version_name']) if parsed else None
        if key is not None and (best is None or key > best[0]):
            best = (key, parsed)
    return best[1] if best else None


def _fetch_latest_mobile_release(force=False, test=False):
    """Return parsed metadata for the latest `mobile-v*` release, or None.

    ``test=True`` also considers test builds (GitHub prereleases, `-rcN` tags),
    which ``releases/latest`` leaves out; it is cached separately, so asking for
    one can never put a test build in front of anyone who did not.

    Cached for ``_MOBILE_RELEASE_TTL`` so we never hit GitHub per-request. A
    newly published release is otherwise invisible until the entry expires, so
    ``force=True`` (from ``?refresh=1``) bypasses the read cache and re-fetches
    from GitHub — rate-limited by a short cooldown so it can't be abused.
    Shape: {version_name, tag, asset_name, asset_url, size, release_notes}.
    """
    cache_key = _MOBILE_RELEASE_CACHE_KEY + ('_test' if test else '')
    cooldown_key = _MOBILE_RELEASE_REFRESH_COOLDOWN_KEY + ('_test' if test else '')
    # Honour a forced refresh only when the cooldown has elapsed; otherwise fall
    # back to the cached value so bursts of ?refresh=1 don't hammer GitHub.
    if force and cache.add(cooldown_key, 1, _MOBILE_RELEASE_REFRESH_COOLDOWN):
        force = True
    else:
        force = False

    if not force:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached or None  # cache empty-dict sentinel means "no release"

    repo = getattr(settings, 'MOBILE_UPDATE_REPO', 'waxn/roamly')
    url = f'https://api.github.com/repos/{repo}/releases' + ('?per_page=50' if test else '/latest')
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Roamly-update-check',
        'Accept': 'application/vnd.github+json',
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except Exception:
        logger.exception('Failed to fetch latest mobile release from GitHub')
        # Cache the miss briefly so a GitHub outage doesn't hammer us.
        cache.set(cache_key, {}, 300)
        return None

    parsed = _newest_mobile_release(data) if test else _parse_mobile_release(data)
    if parsed is None:
        cache.set(cache_key, {}, 300)
        return None
    cache.set(cache_key, parsed, _MOBILE_RELEASE_TTL)
    return parsed


def _wants_test_build(request):
    return request.GET.get('test') in ('1', 'true', 'yes')


def mobile_version_check(request):
    """Public: latest available Android version + download URL (proxies GitHub).

    ``?refresh=1`` forces a fresh GitHub fetch (bypassing the read cache) so a
    just-published release shows up immediately instead of after the TTL.
    ``?test=1`` includes test builds (the app's opt-in "Get test builds").
    """
    if _rate_limited(request, 'mobile_version', 60, 300):
        return JsonResponse({'error': 'Too many requests.'}, status=429)
    # ?refresh=1 skips the read cache, so it is a public lever on GitHub's
    # 60-per-hour unauthenticated quota. Throttle it harder than the cached path.
    force = request.GET.get('refresh') in ('1', 'true', 'yes')
    if force and _rate_limited(request, 'mobile_version_refresh', 5, 3600):
        force = False
    test = _wants_test_build(request)
    release = _fetch_latest_mobile_release(force=force, test=test)
    if release is None:
        return JsonResponse({'error': 'No release information available'}, status=503)
    return JsonResponse({
        'version_name': release['version_name'],
        'download_url': '/api/mobile/apk/' + ('?test=1' if test else ''),
        'release_notes': release['release_notes'],
        'size': release['size'],
    })


_APK_MAX_BYTES = 300 * 1024 * 1024


def mobile_download_apk(request):
    """Stream the latest signed APK, cached to disk to avoid re-hitting GitHub.

    ``?test=1`` serves the newest build including test builds."""
    if _rate_limited(request, 'mobile_apk', 10, 3600):
        return HttpResponse('Too many requests', status=429)
    release = _fetch_latest_mobile_release(test=_wants_test_build(request))
    if release is None or not release.get('asset_url'):
        return HttpResponse('APK not available', status=503)

    # The asset URL comes from the GitHub API for settings.MOBILE_UPDATE_REPO,
    # which a fork — or a compromised release — controls. urlopen honours any
    # scheme urllib knows, file:// included, so pin it to GitHub's own hosts.
    asset_url = release['asset_url']
    if not asset_url.startswith(('https://github.com/',
                                 'https://api.github.com/',
                                 'https://objects.githubusercontent.com/',
                                 'https://release-assets.githubusercontent.com/')):
        logger.warning('Refusing APK asset from unexpected host: %s', asset_url)
        return HttpResponse('APK not available', status=503)

    apk_dir = os.path.join(settings.MEDIA_ROOT, 'apk')
    os.makedirs(apk_dir, exist_ok=True)
    # Name the file ourselves rather than sanitising theirs. os.path.basename
    # blocks traversal but not the EXTENSION, and this lands under MEDIA_ROOT —
    # so a release asset called "x.html" was written somewhere the media route
    # would serve as HTML on our own origin.
    version = re.sub(r'[^A-Za-z0-9._-]', '', str(release.get('version_name') or 'latest'))[:40]
    safe_name = f'roamly-{version or "latest"}.apk'
    apk_path = os.path.join(apk_dir, safe_name)

    if not os.path.exists(apk_path):
        # First request for this version — pull it from GitHub to disk once.
        # A private temp file per request (two first requests used to share one
        # .part and interleave), renamed into place only once its size (and
        # GitHub's digest, when given) match the release, so a cut-off download
        # is never cached and served as the APK.
        fd, tmp_path = tempfile.mkstemp(dir=apk_dir, prefix='.dl-', suffix='.part')
        try:
            req = urllib.request.Request(asset_url, headers={'User-Agent': 'Roamly-update-check'})
            written = 0
            sha = hashlib.sha256()
            with os.fdopen(fd, 'wb') as out, urllib.request.urlopen(req, timeout=120) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    # An APK is tens of megabytes; anything past this is not one,
                    # and the endpoint is public, so the disk is not ours to fill.
                    if written > _APK_MAX_BYTES:
                        raise ValueError('APK asset exceeds the size limit')
                    sha.update(chunk)
                    out.write(chunk)
            want_size = release.get('size') or 0
            if not written or (want_size and written != want_size):
                raise ValueError(f'APK download is {written} bytes, the release says {want_size}')
            digest = str(release.get('digest') or '')
            if digest.startswith('sha256:') and digest[7:].lower() != sha.hexdigest():
                raise ValueError('APK download does not match the release digest')
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, apk_path)
        except Exception:
            logger.exception('Failed to fetch APK asset from GitHub')
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return HttpResponse('Failed to fetch APK', status=502)

    response = FileResponse(
        open(apk_path, 'rb'),
        content_type='application/vnd.android.package-archive',
        as_attachment=True,
        filename=safe_name,
    )
    return response


# ---------------------------------------------------------------------------
# Roads: snap-to-road rendering + tracking-gap filling
#
# Snapping is display-only — nothing here ever writes to Location. The map
# editor writes InferredLocation rows, which no aggregate in the app reads, so
# stats, visits, distance and backups are unaffected by design.
# ---------------------------------------------------------------------------

_SNAP_MAX_IDS = 5000


@login_required
def profile_roads_config_api(request):
    """GET/POST the user's road provider and snapping toggle.

    Mirrors profile_ai_config_api. `resolved` tells the UI which provider the
    "auto" setting actually lands on, so the card can say what will happen
    rather than leaving the user to guess.
    """
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method != 'POST':
        return JsonResponse({
            'road_provider': profile.road_provider,
            'resolved': profile.road_provider_resolved,
            'osrm_url': profile.osrm_url,
            'snap_to_roads': profile.snap_to_roads,
            'fill_missed_fixes': profile.fill_missed_fixes,
            'has_postgis': HAS_POSTGIS,
            'has_local_roads': RoadSegment.objects.exists() if HAS_POSTGIS else False,
            # Surfaced in the card: if snapping or the editor's road routing
            # look inert, an empty or thin road table is the usual reason.
            'total_ways': RoadSegment.objects.count() if HAS_POSTGIS else 0,
            'has_mapbox_token': bool(profile.mapbox_token),
        })

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    provider = (data.get('road_provider') or '').strip()
    if provider not in ('', 'local', 'mapbox', 'osrm'):
        return JsonResponse({'error': 'Unknown road provider.'}, status=400)
    profile.road_provider = provider
    _osrm = (data.get('osrm_url') or '').strip().rstrip('/')[:300]
    if _osrm:
        try:
            validate_outbound_url(_osrm, label='OSRM URL')
        except OutboundURLError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    profile.osrm_url = _osrm
    profile.snap_to_roads = bool(data.get('snap_to_roads'))
    fields = ['road_provider', 'osrm_url', 'snap_to_roads']
    if 'fill_missed_fixes' in data:
        fill = bool(data.get('fill_missed_fixes'))
        if fill and not profile.fill_missed_fixes:
            # Rescan from FIRST_SCAN_DAYS back, so turning it on fills recent drives.
            profile.gapfill_scan_last_id = None
            fields.append('gapfill_scan_last_id')
        if fill != profile.fill_missed_fixes:
            profile.fill_missed_fixes = fill
            fields.append('fill_missed_fixes')
            _bust_user_cache(request.user.id)    # filled points join or leave every map

    profile.save(update_fields=fields)
    return JsonResponse({
        'ok': True,
        'resolved': profile.road_provider_resolved,
        'snap_to_roads': profile.snap_to_roads,
        'fill_missed_fixes': profile.fill_missed_fixes,
    })


@login_required
@require_http_methods(["POST"])
def roads_snap_api(request):
    """Snap a batch of the user's own points to the road network, for display.

    The client sends **only point ids**; the coordinates are read back from the
    database here. That is deliberate: it enforces ownership, stops a caller
    seeding the snap cache with coordinates it made up, and guarantees the
    timestamp ordering the local smoother depends on for continuity.
    """
    from . import roads as roads_mod

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.snap_to_roads:
        return JsonResponse({'snapped': {}, 'provider': ''})

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    raw_ids = data.get('ids') or []
    if not isinstance(raw_ids, list):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    ids = []
    for v in raw_ids[:_SNAP_MAX_IDS]:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            continue
    if not ids:
        return JsonResponse({'snapped': {}, 'provider': profile.road_provider_resolved})

    # speed/transport_mode/timestamp drive the movement gate (roads.snappable):
    # only road journeys get snapped, so walking a garden or a footpath keeps its
    # recorded positions. All three are columns of the same row already being
    # fetched by primary key, so they cost nothing extra.
    pts = [
        {'id': r['id'], 'lat': r['latitude'], 'lng': r['longitude'],
         'accuracy': r['accuracy'], 'speed': r['speed'],
         'transport_mode': r['transport_mode'], 'timestamp': r['timestamp']}
        for r in (Location.objects
                  .filter(id__in=ids, device__user=request.user)
                  .order_by('timestamp', 'id')
                  .values('id', 'latitude', 'longitude', 'accuracy',
                          'speed', 'transport_mode', 'timestamp'))
    ]
    if not pts:
        return JsonResponse({'snapped': {}, 'provider': profile.road_provider_resolved})

    try:
        snapped = roads_mod.snap_points(profile, pts)
    except roads_mod.RoadProviderError as exc:
        return JsonResponse({'error': str(exc), 'snapped': {}}, status=200)

    return JsonResponse({
        'provider': profile.road_provider_resolved,
        'snapped': {str(k): [v[0], v[1]] for k, v in snapped.items()},
    })


# ── Road data download — admin-only, instance-wide (see Admin panel -> Downloads) ──
# RoadSegment has no user FK; the job now covers every user's combined travel area.

@login_required
@require_http_methods(["POST"])
def road_download_api(request):
    """Start downloading OSM road geometry for the whole instance's travel area."""
    err = _require_admin(request)
    if err:
        return err
    from .road_download_tasks import start_road_download
    job = start_road_download()
    return JsonResponse({'status': job.status, 'total': job.total})


@login_required
def road_download_status_api(request):
    """Check road-download progress."""
    err = _require_admin(request)
    if err:
        return err
    from .road_download_tasks import get_road_download_status
    return JsonResponse(get_road_download_status())


@login_required
@require_http_methods(["POST"])
def road_download_stop_api(request):
    """Stop a running road download."""
    err = _require_admin(request)
    if err:
        return err
    from .road_download_tasks import stop_road_download
    return JsonResponse({'stopped': stop_road_download()})


# ── Editor-generated points ─────────────────────────────────────────────────

def _inferred_filter(request, qs):
    """Apply the map's device + date filters to an InferredLocation queryset.

    Same parameter names and precedence as `locations_api` / `distance_api` so
    the editor layer follows the map toolbar without a second convention.
    """
    device_id = request.GET.get('device_id') or ''
    if device_id:
        qs = qs.filter(device__device_id=device_id)

    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    start_date, end_date = _checked_range(start_date, end_date)
    if start_date and end_date:
        try:
            # Whole days, as locations_api reads them: a bare end date is
            # midnight, which would leave the range's last day out.
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            qs = qs.filter(timestamp__gte=start, timestamp__lte=end)
        except (ValueError, TypeError):
            pass
    elif not request.GET.get('all'):
        hours = _hours_param(request.GET.get('hours', 24))
        qs = qs.filter(timestamp__gte=timezone.now() - timedelta(hours=hours))
    return qs


_INFERRED_MAX_POINTS = 20000


@login_required
def inferred_locations_api(request):
    """Editor-generated points, grouped into one polyline per batch.

    Grouped rather than returned flat so the client can draw a dashed line per
    edit without re-segmenting; a batch is a single user action, which is
    exactly the run of points that belongs on one line.
    """
    qs = _inferred_filter(
        request,
        InferredLocation.objects.filter(device__user=request.user, batch__undone=False)
    )
    if request.GET.get('filled') == '1' or not UserProfile.objects.filter(
            user=request.user, fill_missed_fixes=True).exists():
        # The map already draws the gap filler's points in the track itself, and
        # with "Fill in missed GPS points" off they are not drawn anywhere.
        qs = qs.exclude(batch__kind='auto')

    # Optional viewport bbox — same parameter names the map already sends.
    try:
        min_lng = float(request.GET['min_lng'])
        min_lat = float(request.GET['min_lat'])
        max_lng = float(request.GET['max_lng'])
        max_lat = float(request.GET['max_lat'])
        qs = qs.filter(longitude__gte=min_lng, longitude__lte=max_lng,
                       latitude__gte=min_lat, latitude__lte=max_lat)
    except (KeyError, TypeError, ValueError):
        pass

    rows = list(qs.order_by('batch_id', 'timestamp')
                .values_list('batch_id', 'id', 'longitude', 'latitude', 'timestamp')
                [:_INFERRED_MAX_POINTS])

    by_batch = {}
    for batch_id, pid, lng, lat, ts in rows:
        by_batch.setdefault(batch_id, []).append(
            {'id': pid, 'lng': _jf(lng), 'lat': _jf(lat), 'timestamp': ts.isoformat()})

    # device_id so the map can colour these with the same per-device palette it
    # uses for recorded points — they are meant to read as part of the track.
    meta = {b['id']: b for b in EditBatch.objects.filter(id__in=by_batch.keys())
            .values('id', 'kind', 'device__device_id')}

    # One gap-filler batch covers every gap in up to an hour's sweep, so its
    # points are split back into one run per gap: drawn as one line, the dashes
    # would jump from each gap to the next. Each run keeps the batch id, which
    # is what undo works on.
    from .gapfill_tasks import GAP_MAX_S
    out = []
    for batch_id, pts in by_batch.items():
        m = meta.get(batch_id) or {}
        runs = [pts]
        if m.get('kind') == 'auto':
            runs = [[pts[0]]]
            for prev, p in zip(pts, pts[1:]):
                if (datetime.fromisoformat(p['timestamp'])
                        - datetime.fromisoformat(prev['timestamp'])).total_seconds() > GAP_MAX_S:
                    runs.append([])
                runs[-1].append(p)
        for run in runs:
            out.append({
                'id': batch_id,
                'kind': m.get('kind', ''),
                'device_id': m.get('device__device_id', ''),
                'points': run,
                'coords': [[p['lng'], p['lat']] for p in run],
            })
    return JsonResponse({'batches': out, 'enabled': True})










@login_required
@require_http_methods(["POST"])
def road_data_delete_api(request):
    """Delete all downloaded road geometry.

    RoadSegment is instance-wide reference data (like POI and Boundary — no user
    FK), so this clears it for everyone on the instance; the Admin panel copy
    says so. Safe to do: it is re-downloadable cache-like data, and nothing else
    references it. Any running download is stopped first so it can't keep
    inserting rows behind the delete.
    """
    err = _require_admin(request)
    if err:
        return err
    from .road_download_tasks import stop_road_download

    stop_road_download()
    deleted = RoadSegment.objects.count()
    # A plain DELETE on a table this size is slow and bloats WAL; TRUNCATE is
    # near-instant and reclaims the space immediately. Nothing references
    # RoadSegment by FK, so there is nothing to cascade.
    if deleted:
        from django.db import connection
        if connection.vendor == 'postgresql':
            with connection.cursor() as cur:
                cur.execute(f'TRUNCATE TABLE {RoadSegment._meta.db_table}')
        else:
            RoadSegment.objects.all().delete()

    # Coverage tracking must reset with the data it describes — see the same
    # comment in poi_delete_api.
    DownloadedRegion.objects.filter(kind='road').delete()
    # The local provider advertises itself on an EXISTS check that is cached.
    cache.delete(ROADS_AVAILABLE_CACHE_KEY)
    from .models import bump_road_data_gen
    bump_road_data_gen()
    return JsonResponse({'status': 'ok', 'deleted': deleted})


# ── Subway data + gap filling ───────────────────────────────────────────────
#
# Subways have no GPS, so a ride leaves a hole in the track. RailSegment/
# RailStation hold subway geometry downloaded from OSM (rail_download_tasks);
# rails.py routes over it (transfer-aware); subway_gap_tasks detects the gaps.
# A confirmed fill lays *real* Location rows along the tunnel so the ride's
# distance counts, recorded as an EditBatch (kind='subway') for undo.

@login_required
@require_http_methods(["POST"])
def subway_download_api(request):
    """Start downloading OSM subway geometry for the whole instance's travel area."""
    err = _require_admin(request)
    if err:
        return err
    from .rail_download_tasks import start_subway_download
    job = start_subway_download()
    return JsonResponse({'status': job.status, 'total': job.total})


@login_required
def subway_download_status_api(request):
    """Check subway-download progress."""
    err = _require_admin(request)
    if err:
        return err
    from .rail_download_tasks import get_subway_download_status
    return JsonResponse(get_subway_download_status())


@login_required
@require_http_methods(["POST"])
def subway_download_stop_api(request):
    """Stop a running subway download."""
    err = _require_admin(request)
    if err:
        return err
    from .rail_download_tasks import stop_subway_download
    return JsonResponse({'stopped': stop_subway_download()})


@login_required
@require_http_methods(["POST"])
def subway_data_delete_api(request):
    """Delete all downloaded subway geometry (instance-wide, like road data)."""
    err = _require_admin(request)
    if err:
        return err
    from .rail_download_tasks import stop_subway_download

    stop_subway_download()
    ways = RailSegment.objects.count()
    stations = RailStation.objects.count()
    if ways or stations:
        from django.db import connection
        if connection.vendor == 'postgresql':
            with connection.cursor() as cur:
                cur.execute(f'TRUNCATE TABLE {RailSegment._meta.db_table}')
                cur.execute(f'TRUNCATE TABLE {RailStation._meta.db_table}')
        else:
            RailSegment.objects.all().delete()
            RailStation.objects.all().delete()
    # Coverage tracking must reset with the data it describes — see the same
    # comment in poi_delete_api.
    DownloadedRegion.objects.filter(kind='subway').delete()
    cache.delete(SUBWAY_AVAILABLE_CACHE_KEY)
    return JsonResponse({'status': 'ok', 'deleted': ways, 'stations': stations})


@login_required
@require_http_methods(["POST"])
def water_download_api(request):
    """Start downloading OSM water (coastlines, lakes, ferries) for boat detection."""
    err = _require_admin(request)
    if err:
        return err
    from .water_download_tasks import start_water_download
    job = start_water_download()
    return JsonResponse({'status': job.status, 'total': job.total})


@login_required
def water_download_status_api(request):
    """Check water-download progress."""
    err = _require_admin(request)
    if err:
        return err
    from .water_download_tasks import get_water_download_status
    return JsonResponse(get_water_download_status())


@login_required
@require_http_methods(["POST"])
def water_download_stop_api(request):
    """Stop a running water download."""
    err = _require_admin(request)
    if err:
        return err
    from .water_download_tasks import stop_water_download
    return JsonResponse({'stopped': stop_water_download()})


@login_required
@require_http_methods(["POST"])
def water_data_delete_api(request):
    """Delete all downloaded water (instance-wide, like road data)."""
    err = _require_admin(request)
    if err:
        return err
    from .models import WaterFeature
    from .water import WATER_AVAILABLE_CACHE_KEY
    from .water_download_tasks import stop_water_download

    stop_water_download()
    features = WaterFeature.objects.count()
    if features:
        from django.db import connection
        if connection.vendor == 'postgresql':
            with connection.cursor() as cur:
                cur.execute(f'TRUNCATE TABLE {WaterFeature._meta.db_table}')
        else:
            WaterFeature.objects.all().delete()
    # Coverage must reset with the data it describes, or every cell stays
    # "already downloaded" against an empty table.
    DownloadedRegion.objects.filter(kind='water').delete()
    cache.delete(WATER_AVAILABLE_CACHE_KEY)
    return JsonResponse({'status': 'ok', 'deleted': features})


def _subway_gaps_cached(user):
    """Detected gaps for `user`, from the 30-min cache or recomputed.

    Also the source of truth a fill commits against: the cached gap carries the
    candidate route coords, so a fill picks one by index and the client can never
    inject geometry that was not offered — the same guard the editor route uses.
    """
    from . import subway_gap_tasks
    key = subway_gap_tasks.cache_key(user.id)
    gaps = cache.get(key)
    if gaps is None:
        gaps = subway_gap_tasks.detect_gaps(user)
        cache.set(key, gaps, subway_gap_tasks.CACHE_TTL)
    return gaps


@login_required
def subway_gaps_api(request):
    """Detected subway gaps with their candidate routes (for the Diagnostics tab).

    `?refresh=1` recomputes from scratch (a full history scan) and re-caches —
    what the tab's Refresh button uses after a download, since the cache would
    otherwise mask newly-downloaded track for up to 30 minutes.
    """
    from .models import _subway_data_available
    from . import subway_gap_tasks
    if not _subway_data_available():
        return JsonResponse({'available': False, 'gaps': []})
    if request.GET.get('refresh'):
        gaps = subway_gap_tasks.detect_gaps(request.user)
        cache.set(subway_gap_tasks.cache_key(request.user.id), gaps, subway_gap_tasks.CACHE_TTL)
        return JsonResponse({'available': True, 'gaps': gaps})
    return JsonResponse({'available': True, 'gaps': _subway_gaps_cached(request.user)})


@login_required
@require_http_methods(["POST"])
def subway_gap_fill_api(request):
    """Fill a detected subway gap with real points along the chosen route."""
    from . import editor_tasks, subway_gap_tasks

    try:
        data = _json_object(request.body or '{}')
        start_id = int(data['start_id'])
        end_id = int(data['end_id'])
    except (json.JSONDecodeError, ValueError, TypeError, KeyError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    try:
        idx = int(data.get('route', 0))
    except (TypeError, ValueError):
        idx = 0

    rows, err = _route_anchor_rows(request, [start_id, end_id])
    if err:
        return JsonResponse({'error': err}, status=400)

    gap = next((g for g in _subway_gaps_cached(request.user)
                if g['start_id'] == start_id and g['end_id'] == end_id), None)
    if not gap:
        return JsonResponse({'error': 'That subway gap is no longer available. '
                                      'Refresh the list and try again.'}, status=400)
    if not (0 <= idx < len(gap['routes'])):
        return JsonResponse({'error': 'Unknown route.'}, status=400)

    coords = gap['routes'][idx]['coords']
    t0, t1 = rows[0]['timestamp'], rows[1]['timestamp']
    # Even spacing by time — the surface anchors are at walking speed, so a speed
    # ramp between them (points_along's default) would model the wrong thing.
    pts, route_len = editor_tasks.points_along(coords, t0, t1)
    if not pts:
        return JsonResponse({'error': 'That gap is too short to place any points in.'}, status=400)

    device = Device.objects.get(id=rows[0]['device_id'])
    ride_date = (timezone.localtime(t0) if timezone.is_aware(t0) else t0).date().isoformat()
    batch = editor_tasks.create_batch(
        request.user, device, 'subway', pts, target='location',
        note=f'{route_len / 1000:.1f} km · {ride_date}')
    cache.delete(subway_gap_tasks.cache_key(request.user.id))
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'batch_id': batch.id,
                         'points': batch.point_count, 'route_m': _jf(route_len)})


@login_required
@require_http_methods(["POST"])
def subway_gap_dismiss_api(request):
    """Reject a detected gap so it stops resurfacing (keyed on its anchor coords)."""
    from . import subway_gap_tasks

    try:
        data = _json_object(request.body or '{}')
        start_id = int(data['start_id'])
        end_id = int(data['end_id'])
    except (json.JSONDecodeError, ValueError, TypeError, KeyError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    rows = {r['id']: r for r in Location.objects.filter(
        id__in=[start_id, end_id], device__user=request.user)
        .values('id', 'latitude', 'longitude')}
    s, e = rows.get(start_id), rows.get(end_id)
    if not s or not e:
        return JsonResponse({'error': 'Points not found.'}, status=400)

    DismissedSubwayGap.objects.create(
        user=request.user,
        start_latitude=s['latitude'], start_longitude=s['longitude'],
        end_latitude=e['latitude'], end_longitude=e['longitude'])
    cache.delete(subway_gap_tasks.cache_key(request.user.id))
    return JsonResponse({'dismissed': True})


@login_required
def subway_fills_api(request):
    """History of approved subway fills, so they can be reviewed and removed."""
    fills = (EditBatch.objects.filter(user=request.user, kind='subway', undone=False)
             .select_related('device').order_by('-created_at')[:200])
    return JsonResponse({'fills': [{
        'id': b.id,
        'note': b.note,
        'points': b.point_count,
        'device': b.device.name or b.device.device_id,
        'created_at': b.created_at.isoformat(),
    } for b in fills]})


@login_required
@require_http_methods(["POST"])
def subway_fill_delete_api(request, batch_id):
    """Delete an approved fill — its real points go to the trash, undoable."""
    from . import editor_tasks, subway_gap_tasks

    batch = EditBatch.objects.filter(
        id=batch_id, user=request.user, kind='subway', undone=False).first()
    if not batch:
        return JsonResponse({'error': 'That fill is no longer available.'}, status=400)

    removed = editor_tasks.undo_batch(request.user, batch)
    cache.delete(subway_gap_tasks.cache_key(request.user.id))
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'removed': removed})


# ---------------------------------------------------------------------------
# Map editor (/editor/)
#
# Replaces automatic gap filling. Every action is deliberate and synchronous —
# there is no background job, because the whole problem with the old feature was
# a job deciding on its own what to change. Output defaults to InferredLocation
# (invisible to every aggregate); "count as real data" writes real Location rows.
# Deleted real points are snapshotted to TrashedLocation first.
# ---------------------------------------------------------------------------

_EDITOR_MAX_IDS = 5000


@login_required
def editor_view(request):
    """The map editor page. Mirrors map_view's context plus standalone chrome."""
    devices = Device.objects.filter(user=request.user)
    return render(request, 'tracker/editor.html', {
        'devices': devices,
        'has_postgis': HAS_POSTGIS,
        'basemaps': _user_basemaps(request),
        # Edge-to-edge viewport: strips the nav and footer, the same lever the
        # public adventure page already uses.
        'standalone': True,
    })


# What the place search offers. Towns, states and countries come from the labels
# on the user's own points; a Boundary is everything that has no label of its
# own (a county), plus town limits, which find what is really inside a town
# whatever its points happen to be labelled.
_EDITOR_PLACES_TTL = 600
_EDITOR_BOUNDARY_KINDS = {'county': 'county', 'adm1': 'region', 'adm2': 'region', 'adm3': 'region',
                          'place': 'town limits', 'cousub': 'town limits'}
_EDITOR_MAX_DAY_RANGES = 300


def _editor_label_rows(user):
    """(city, state, country, points) for every label in the user's history.

    Plain key rather than cache_gen, which every push bumps: this is a
    whole-history GROUP BY behind a search box.
    """
    key = f'editplaces:{user.id}'
    rows = cache.get(key)
    if rows is None:
        # order_by() clears Meta.ordering, which would shatter the GROUP BY.
        rows = list(Location.objects.filter(device__user=user).exclude(city='').order_by()
                    .values_list('city', 'state', 'country').annotate(n=Count('id')))
        cache.set(key, rows, _EDITOR_PLACES_TTL)
    return rows


def _place_rank(q, name, points):
    """Sort key: prefix matches first, then the most visited."""
    return (0 if name.lower().startswith(q) else 1, -points)


@login_required
def editor_places_api(request):
    """Search the places the map editor can filter to."""
    q = (request.GET.get('q') or '').strip().lower()[:100]
    towns, states, countries = [], Counter(), Counter()
    for city, state, country, n in _editor_label_rows(request.user):
        towns.append((city, state, country, n))
        if state:
            states[(state, country)] += n
        if country:
            countries[country] += n

    def hit(name):
        return q in name.lower()

    results = []
    for city, state, country, n in sorted((t for t in towns if hit(t[0])),
                                          key=lambda t: _place_rank(q, t[0], t[3]))[:8]:
        place = {k: v for k, v in (('city', city), ('state', state), ('country', country)) if v}
        results.append({'kind': 'town', 'label': ', '.join(x for x in (city, state or country) if x),
                        'filter': place, 'points': n})
    for (state, country), n in sorted(((k, v) for k, v in states.items() if hit(k[0])),
                                      key=lambda kv: _place_rank(q, kv[0][0], kv[1]))[:4]:
        place = {k: v for k, v in (('state', state), ('country', country)) if v}
        results.append({'kind': 'state', 'label': state, 'filter': place, 'points': n})
    for country, n in sorted(((k, v) for k, v in countries.items() if hit(k)),
                             key=lambda kv: _place_rank(q, kv[0], kv[1]))[:3]:
        results.append({'kind': 'country', 'label': country, 'filter': {'country': country}, 'points': n})

    if HAS_POSTGIS and len(q) >= 2:
        rows = (Boundary.objects.filter(name__icontains=q, kind__in=_EDITOR_BOUNDARY_KINDS)
                .order_by().values('id', 'name', 'state', 'kind')[:40])
        order = list(_EDITOR_BOUNDARY_KINDS)
        for b in sorted(rows, key=lambda b: (order.index(b['kind']), not b['name'].lower().startswith(q)))[:8]:
            label = ', '.join(x for x in (b['name'], b['state']) if x)
            results.append({'kind': _EDITOR_BOUNDARY_KINDS[b['kind']], 'label': label,
                            'filter': {'boundary': str(b['id'])}, 'points': None})
    return JsonResponse({'results': results})


@login_required
def editor_place_days_api(request):
    """The dates the user was in a place, merged into runs of consecutive days.

    Local days (TruncDate reads the active zone, the same one the date pickers
    are in). Merged because a home town would otherwise be a thousand rows.
    """
    place = _place_filter(request.GET)
    if not place:
        return JsonResponse({'error': 'No place given.'}, status=400)
    qs = Location.objects.filter(device__user=request.user)
    device_id = request.GET.get('device_id')
    if device_id:
        qs = qs.filter(device__device_id=device_id)
    days = list(_filter_by_place(qs, place).order_by().annotate(day=TruncDate('timestamp'))
                .values_list('day').annotate(n=Count('id')).order_by('day'))

    ranges = []
    for day, n in days:
        if ranges and day == ranges[-1]['end'] + timedelta(days=1):
            ranges[-1]['end'] = day
            ranges[-1]['days'] += 1
            ranges[-1]['points'] += n
        else:
            ranges.append({'start': day, 'end': day, 'days': 1, 'points': n})
    ranges.reverse()
    return JsonResponse({
        'first': days[0][0] if days else None,
        'last': days[-1][0] if days else None,
        'days': len(days),
        'points': sum(n for _, n in days),
        'more': max(0, len(ranges) - _EDITOR_MAX_DAY_RANGES),
        'ranges': ranges[:_EDITOR_MAX_DAY_RANGES],
    })


def _editor_ids(data, key='ids'):
    out = []
    for v in (data.get(key) or [])[:_EDITOR_MAX_IDS]:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def _editor_device(user, device_id=None):
    """The device an action applies to. Falls back to the user's only device."""
    qs = Device.objects.filter(user=user)
    if device_id:
        return qs.filter(device_id=device_id).first()
    return qs.first()


def _parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (ValueError, TypeError, AttributeError):
        return None
    if not 1900 <= dt.year <= 9998:
        return None   # moving year 1 or 9999 to UTC on save overflowed into a 500
    # UTC: editor timestamps are instants read back off stored points, not a
    # date the user picked in a filter.
    return timezone.make_aware(dt, dt_timezone.utc) if timezone.is_naive(dt) else dt


@login_required
@require_http_methods(["POST"])
def editor_delete_api(request):
    """Move selected points to the trash (real) or delete them (generated)."""
    from . import editor_tasks
    from .models import EditBatch

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    real_ids = _editor_ids(data, 'ids')
    inferred_ids = _editor_ids(data, 'inferred_ids')
    trashed = removed = 0
    batch = None

    if real_ids:
        qs = Location.objects.filter(id__in=real_ids, device__user=request.user)
        device = qs.values_list('device', flat=True).first()
        if device:
            batch = EditBatch.objects.create(
                user=request.user, device_id=device, kind='delete', target='location',
                note=_plural(len(real_ids), 'point'))
            trashed = editor_tasks.trash_locations(request.user, qs, batch=batch)
            batch.point_count = trashed
            batch.save(update_fields=['point_count'])

    if inferred_ids:
        removed, _ = InferredLocation.objects.filter(
            id__in=inferred_ids, device__user=request.user).delete()

    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'trashed': trashed, 'removed': removed,
                         'batch_id': batch.id if batch else None})


# The editor routes from a much wider anchor tolerance than the old automatic
# filler did. That gate exists to stop a background job inventing a leg from a
# point nowhere near a road; here a person has picked both ends deliberately, so
# the sensible behaviour is to project onto the nearest road and say how far it
# moved. Without this, connecting only worked for points that happened to be
# close enough to a road to be snappable in the first place.
_EDITOR_ANCHOR_M = 500.0
_EDITOR_ROUTE_TTL = 900


def _route_anchor_rows(request, ids):
    """The two real points to connect, oldest first, or (None, error)."""
    rows = list(Location.objects.filter(id__in=ids, device__user=request.user)
                .order_by('timestamp')
                .values('id', 'latitude', 'longitude', 'timestamp', 'speed',
                        'device_id', 'transport_mode'))
    if len(rows) != 2:
        return None, 'Select exactly two recorded points to connect.'
    if rows[0]['device_id'] != rows[1]['device_id']:
        return None, 'Both points must be on the same device.'
    if rows[0]['timestamp'] == rows[1]['timestamp']:
        return None, 'Those two points share a timestamp, so there is no gap to fill.'
    return rows, None


# Recorded fixes between the two ends become waypoints only if they are
# plausibly where the car was — the same bar distance accounting uses.
_EDITOR_WAYPOINT_MAX_ACC_M = 100.0
_EDITOR_ROUTE_ROW_FIELDS = ('id', 'latitude', 'longitude', 'timestamp', 'speed',
                            'device_id', 'transport_mode')


def _route_through_rows(request, ids):
    """Endpoints plus every usable recorded fix between them, oldest first.

    The ends are the earliest and latest of the selected points, so selecting a
    whole stretch works as well as selecting just its two ends. Returns
    ``(rows, error)``.
    """
    ends = list(Location.objects.filter(id__in=ids, device__user=request.user)
                .order_by('timestamp').values(*_EDITOR_ROUTE_ROW_FIELDS))
    if len(ends) < 2:
        return None, 'Select a start and an end point to connect.'
    if len({r['device_id'] for r in ends}) != 1:
        return None, 'All selected points must be on the same device.'
    first, last = ends[0], ends[-1]
    if first['timestamp'] == last['timestamp']:
        return None, 'Those points share a timestamp, so there is no gap to fill.'
    between = list(
        Location.objects.filter(device_id=first['device_id'],
                                timestamp__gt=first['timestamp'],
                                timestamp__lt=last['timestamp'])
        .exclude(flag='suspect')
        .filter(Q(accuracy__isnull=True) | Q(accuracy__lte=_EDITOR_WAYPOINT_MAX_ACC_M))
        .order_by('timestamp', 'id').values(*_EDITOR_ROUTE_ROW_FIELDS))
    return [first] + between + [last], None


def _flatten_legs(legs):
    coords = []
    for leg in legs:
        c = leg['coords']
        coords.extend(c if not coords else c[1:] if coords[-1] == c[0] else c)
    return coords


@login_required
@require_http_methods(["POST"])
def editor_route_api(request):
    """Offer road routes between a start and an end point.

    Recorded fixes between the two ends are routed *through*: each leg runs
    from one real fix to the next and is timed by those two fixes, so a drive
    that only logged a point now and then is filled in around what it did
    record. With nothing in between there is more than one plausible way round
    and up to three alternatives are offered; with waypoints the fixes pin the
    route down, so there is one.

    A preview, not a commit: the candidates are held in the cache and committed
    by index, so the client never sends geometry back and cannot inject a path
    that was never offered.
    """
    from . import editor_tasks, roads as roads_mod

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    rows, err = _route_through_rows(request, _editor_ids(data))
    if err:
        return JsonResponse({'error': err}, status=400)
    lo, hi = editor_tasks.LEG_MIN_S_BOUNDS
    try:
        min_gap_s = int(data.get('min_gap_s', editor_tasks.LEG_MIN_S))
    except (TypeError, ValueError):
        min_gap_s = editor_tasks.LEG_MIN_S
    min_gap_s = max(lo, min(hi, min_gap_s))

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.road_provider_resolved:
        return JsonResponse({'error': 'No road data provider is configured. '
                                      'Download road data or set a provider in Settings.'}, status=400)

    first, last = rows[0], rows[-1]
    a = (first['longitude'], first['latitude'])
    b = (last['longitude'], last['latitude'])
    mode = first['transport_mode'] or last['transport_mode'] or ''
    straight = roads_mod._haversine_m(a[0], a[1], b[0], b[1])
    skipped, warnings, held = [], [], []

    try:
        if len(rows) == 2:
            cands = roads_mod.route_alternatives(profile, a, b, mode, k=3,
                                                 max_anchor_m=_EDITOR_ANCHOR_M)
            plans = [[{'a': 0, 'b': 1, 'coords': c['coords'], 'fill': True}] for c in cands]
        else:
            legs, skipped, warnings, held = editor_tasks.plan_through(
                profile, rows, mode, max_anchor_m=_EDITOR_ANCHOR_M,
                min_gap_s=min_gap_s)
            plans = [legs]
    except roads_mod.RoadProviderError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    if not plans:
        return JsonResponse({'error': 'No road route found between those two points. '
                                      'The area may not have road data downloaded yet — '
                                      'try Download Roads in Settings.'}, status=400)

    token = secrets.token_hex(8)
    out = []
    for idx, legs in enumerate(plans):
        pts, length = editor_tasks.points_through(rows, legs)
        warn = '; '.join(warnings)
        if not warn and straight > 0 and len(rows) == 2 and \
                length > max(1500.0, straight * editor_tasks.DETOUR_WARN_FACTOR):
            warn = 'much longer than the direct line — it may be routing around missing road data'
        out.append({
            'index': idx,
            'coords': _flatten_legs(legs),
            'length_m': _jf(length),
            'points': len(pts),
            'warning': warn,
        })

    cache.set(f'editroute:{request.user.id}:{token}',
              {'ids': [r['id'] for r in rows], 'plans': plans},
              _EDITOR_ROUTE_TTL)
    return JsonResponse({'status': 'ok', 'token': token, 'straight_m': _jf(straight),
                         'waypoints': len(rows) - 2 - len(set(skipped) | set(held)),
                         'between': len(rows) - 2, 'min_gap_s': min_gap_s,
                         'held': len(held),
                         'gaps': sum(1 for legs in plans[:1] for l in legs if l['fill']),
                         'skipped': len(skipped), 'routes': out})


@login_required
@require_http_methods(["POST"])
def editor_route_commit_api(request):
    """Lay points along the route the user picked."""
    from . import editor_tasks

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    held = cache.get(f"editroute:{request.user.id}:{data.get('token') or ''}")
    if not held or 'plans' not in held:
        return JsonResponse({'error': 'That route preview has expired. '
                                      'Select the points again.'}, status=400)
    try:
        idx = int(data.get('index', 0))
    except (TypeError, ValueError):
        idx = 0
    if not (0 <= idx < len(held['plans'])):
        return JsonResponse({'error': 'Unknown route.'}, status=400)

    # Re-read every fix the plan was built on: ownership is re-checked, and if
    # any of them was deleted or moved since the preview, the plan is stale.
    by_id = {r['id']: r for r in Location.objects.filter(
        id__in=held['ids'], device__user=request.user).values(*_EDITOR_ROUTE_ROW_FIELDS)}
    if len(by_id) != len(held['ids']):
        return JsonResponse({'error': 'Some of those points changed since the preview. '
                                      'Select the points again.'}, status=400)
    rows = [by_id[i] for i in held['ids']]

    legs = held['plans'][idx]
    pts, route_len = editor_tasks.points_through(rows, legs)
    if not pts:
        return JsonResponse({'error': 'That gap is too short to place any points in.'}, status=400)

    device = Device.objects.get(id=rows[0]['device_id'])
    via = f" via {_plural(len(rows) - 2, 'recorded point')}" if len(rows) > 2 else ''
    batch = editor_tasks.create_batch(
        request.user, device, 'route', pts, target='inferred',
        note=f'{route_len / 1000:.1f}km along roads{via}')
    cache.delete(f"editroute:{request.user.id}:{data.get('token')}")
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'batch_id': batch.id,
                         'points': batch.point_count, 'route_m': _jf(route_len),
                         'waypoints': len(rows) - 2})


@login_required
@require_http_methods(["POST"])
def editor_add_api(request):
    """Place points by hand: one at a chosen time, or a run from an anchor.

    A run takes its timestamps from the anchor plus a fixed interval, which is
    the natural way to lay a short stretch back in over a hole.
    """
    from . import editor_tasks

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    target = 'location' if data.get('as_real') else 'inferred'
    coords = data.get('coords') or []
    if not coords:
        return JsonResponse({'error': 'No positions given.'}, status=400)

    anchor_id = data.get('anchor_id')
    if anchor_id:
        anchor = Location.objects.filter(
            id=anchor_id, device__user=request.user
        ).values('timestamp', 'device_id').first()
        if not anchor:
            return JsonResponse({'error': 'Anchor point not found.'}, status=404)
        try:
            interval = max(1, min(3600, int(data.get('interval_s', 60))))
        except (TypeError, ValueError):
            interval = 60
        device = Device.objects.get(id=anchor['device_id'])
        base = anchor['timestamp']
        pts = [(float(c[0]), float(c[1]), base + timedelta(seconds=interval * (i + 1)))
               for i, c in enumerate(coords)]
        kind = 'run'
    else:
        when = _parse_dt(data.get('timestamp'))
        if not when:
            return JsonResponse({'error': 'A valid timestamp is required.'}, status=400)
        device = _editor_device(request.user, data.get('device_id'))
        if not device:
            return JsonResponse({'error': 'No device to attach the point to.'}, status=400)
        pts = [(float(coords[0][0]), float(coords[0][1]), when)]
        kind = 'manual'

    batch = editor_tasks.create_batch(request.user, device, kind, pts, target=target)
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'batch_id': batch.id, 'points': batch.point_count})


@login_required
@require_http_methods(["POST"])
def editor_move_api(request, location_id):
    """Reposition or retime a single real point."""
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    loc = Location.objects.filter(id=location_id, device__user=request.user).first()
    if not loc:
        return JsonResponse({'error': 'Not found'}, status=404)

    if data.get('lat') is not None and data.get('lng') is not None:
        try:
            loc.latitude, loc.longitude = _lat_lng(data['lat'], data['lng'])
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid coordinates.'}, status=400)
    when = _parse_dt(data.get('timestamp'))
    if when:
        loc.timestamp = when

    # .save() (not .update()) so the PostGIS column is re-derived from lat/lon.
    from django.db import IntegrityError
    try:
        loc.save()
    except IntegrityError:
        return JsonResponse({'error': 'Another point on this device already has '
                                      'that exact position and time.'}, status=409)
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'id': loc.id,
                         'lat': _jf(loc.latitude), 'lng': _jf(loc.longitude),
                         'timestamp': loc.timestamp.isoformat()})


def _copy_window(data):
    src_start = _parse_dt(data.get('src_start'))
    src_end = _parse_dt(data.get('src_end'))
    dest_start = _parse_dt(data.get('dest_start'))
    return src_start, src_end, dest_start


@login_required
@require_http_methods(["POST"])
def editor_copy_preview_api(request):
    """Report what a paste would land on, before anything is written.

    Location's uniqueness rule is (device, lat, lng, timestamp), so pasting onto
    a different date collides with nothing and inserts cleanly — which is exactly
    the hazard: you would silently get two interleaved tracks that every
    aggregate double-counts. Hence an explicit conflict check.
    """
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    src_start, src_end, dest_start = _copy_window(data)
    if not (src_start and src_end and dest_start) or src_end <= src_start:
        return JsonResponse({'error': 'Pick a source range and a destination time.'}, status=400)

    device = _editor_device(request.user, data.get('device_id'))
    if not device:
        return JsonResponse({'error': 'No device selected.'}, status=400)

    span = src_end - src_start
    src_count = Location.objects.filter(
        device=device, timestamp__gte=src_start, timestamp__lte=src_end).count()
    dest_count = Location.objects.filter(
        device=device, timestamp__gte=dest_start, timestamp__lte=dest_start + span).count()
    return JsonResponse({
        'status': 'ok', 'source_points': src_count, 'conflicts': dest_count,
        'span_seconds': span.total_seconds(),
        'dest_end': (dest_start + span).isoformat(),
    })


@login_required
@require_http_methods(["POST"])
def editor_copy_api(request):
    """Paste a copied stretch at another time."""
    from . import editor_tasks

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    src_start, src_end, dest_start = _copy_window(data)
    if not (src_start and src_end and dest_start) or src_end <= src_start:
        return JsonResponse({'error': 'Pick a source range and a destination time.'}, status=400)

    device = _editor_device(request.user, data.get('device_id'))
    if not device:
        return JsonResponse({'error': 'No device selected.'}, status=400)

    span = src_end - src_start
    offset = dest_start - src_start
    dest_qs = Location.objects.filter(
        device=device, timestamp__gte=dest_start, timestamp__lte=dest_start + span)
    conflicts = dest_qs.count()
    if conflicts and not data.get('replace'):
        return JsonResponse({'error': f"{_plural(conflicts, 'point')} already {'exists' if conflicts == 1 else 'exist'} in that window. "
                                      f'Choose replace, or pick an empty destination.',
                             'conflicts': conflicts}, status=409)

    rows = list(Location.objects.filter(
        device=device, timestamp__gte=src_start, timestamp__lte=src_end)
        .order_by('timestamp').values('latitude', 'longitude', 'timestamp'))
    if not rows:
        return JsonResponse({'error': 'No points in the source range.'}, status=400)

    replaced = 0
    if conflicts:
        replaced = editor_tasks.trash_locations(request.user, dest_qs)

    target = 'location' if data.get('as_real') else 'inferred'
    pts = [(r['longitude'], r['latitude'], r['timestamp'] + offset) for r in rows]
    batch = editor_tasks.create_batch(
        request.user, device, 'copy', pts, target=target,
        note=f"{_plural(len(pts), 'point')} from {src_start.date()}")
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'batch_id': batch.id,
                         'points': batch.point_count, 'replaced': replaced,
                         'as_real': target == 'location'})


@login_required
def editor_batches_api(request):
    """Recent editor actions, newest first, for the undo list."""
    from .models import EditBatch

    rows = (EditBatch.objects.filter(user=request.user).defer('label_undo')
            .select_related('device').order_by('-created_at')[:50])
    return JsonResponse({'batches': [{
        'id': b.id,
        'kind': b.kind,
        'kind_label': b.get_kind_display(),
        'target': b.target,
        'note': b.note,
        'point_count': b.point_count,
        'undone': b.undone,
        'device': b.device.name or b.device.device_id,
        'created_at': b.created_at.isoformat(),
    } for b in rows]})


_RELABEL_OPTIONS = 300
_RELABEL_MAX_LEN = {'city': 200, 'state': 200, 'country': 100}


def _relabel_window(qs, get):
    """The time window the map is showing, read the way track_api reads it.
    Returns None if the dates don't parse: a bulk edit must not quietly widen."""
    start_date, end_date = get.get('start_date'), get.get('end_date')
    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
        except (ValueError, TypeError):
            return None
        if timezone.is_naive(start):
            start = aware_local(start)
        if timezone.is_naive(end):
            end = aware_local(end, end_of_day=True)
        return qs.filter(timestamp__gte=start, timestamp__lte=end)
    if get.get('all'):
        return qs
    return qs.filter(timestamp__gte=timezone.now() - timedelta(hours=_hours_param(get.get('hours', '24'))))


def _relabel_scope(request, data):
    """The points a relabel applies to, as ``(queryset, error)``.

    Either the selection, or everything under the editor's filter, which
    reaches the points the map thinned away. The filter must name a place, so a
    relabel can never run over a whole history by accident.
    """
    base = Location.objects.filter(device__user=request.user)
    if data.get('scope') == 'selection':
        if len(data.get('ids') or []) > _EDITOR_MAX_IDS:
            return None, f'Select at most {_EDITOR_MAX_IDS} points, or filter to a place instead.'
        ids = _editor_ids(data)
        if not ids:
            return None, 'Select some recorded points first.'
        return base.filter(id__in=ids), None

    get = QueryDict(str(data.get('filters') or ''))
    place = _place_filter(get)
    if not place:
        return None, 'Filter to a place first.'
    qs = _filter_by_place(base, place)
    if get.get('device_id'):
        qs = qs.filter(device__device_id=get['device_id'])
    qs = _relabel_window(qs, get)
    if qs is None:
        return None, 'Those dates could not be read.'
    return qs, None


@login_required
@require_http_methods(["POST"])
def editor_relabel_preview_api(request):
    """How many points a relabel would touch and what they are labelled now,
    plus the names already in the history to suggest."""
    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    qs, err = _relabel_scope(request, data)
    if err:
        return JsonResponse({'error': err}, status=400)

    labels = list(qs.order_by().values('city', 'state', 'country')
                  .annotate(points=Count('id')).order_by('-points'))
    names = {'city': Counter(), 'state': Counter(), 'country': Counter()}
    for city, state, country, n in _editor_label_rows(request.user):
        names['city'][city] += n
        names['state'][state] += n
        names['country'][country] += n
    return JsonResponse({
        'points': sum(r['points'] for r in labels),
        'labels': labels[:6],
        'more_labels': max(0, len(labels) - 6),
        'options': {f: [name for name, _ in c.most_common(_RELABEL_OPTIONS) if name]
                    for f, c in names.items()},
    })


def _after_relabel(user_id):
    """Everything that summarised the old names."""
    from .stats_tasks import start_stats_compute

    _bust_user_cache(user_id)
    cache.delete(f'editplaces:{user_id}')
    try:
        start_stats_compute(user_id)
    except Exception:
        logger.exception("Stats recompute after relabel failed for %s", user_id)


@login_required
@require_http_methods(["POST"])
def editor_relabel_api(request):
    """Change the town, state and/or country of many points at once.

    A blank field keeps each point's own value. Undoable as one edit.
    """
    from . import editor_tasks
    from .offline_geocode import country_by_name

    try:
        data = _json_object(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    fields = {}
    for f, limit in _RELABEL_MAX_LEN.items():
        value = str(data.get(f) or '').strip()[:limit]
        if value:
            fields[f] = value
    if not fields:
        return JsonResponse({'error': 'Enter a town, state or country.'}, status=400)
    # A typed country has to be a real one: the map's Scratch layer and the
    # Achievements maps join on its code, so a typo would be a country of its own.
    if 'country' in fields:
        match = country_by_name(fields['country'])
        if not match:
            return JsonResponse({'error': f"Unknown country: {fields['country']}."}, status=400)
        fields['country'], fields['country_code'] = match

    qs, err = _relabel_scope(request, data)
    if err:
        return JsonResponse({'error': err}, status=400)
    batch = editor_tasks.relabel_points(request.user, qs, fields)
    if batch:
        _after_relabel(request.user.id)
    return JsonResponse({'status': 'ok', 'points': batch.point_count if batch else 0,
                         'batch_id': batch.id if batch else None, 'set': fields})


@login_required
@require_http_methods(["POST"])
def editor_batch_undo_api(request, batch_id):
    """Reverse one editor action."""
    from . import editor_tasks
    from .models import EditBatch

    batch = EditBatch.objects.filter(id=batch_id, user=request.user, undone=False).first()
    if not batch:
        return JsonResponse({'error': 'Not found'}, status=404)
    affected = editor_tasks.undo_batch(request.user, batch)
    if batch.kind == 'relabel':
        _after_relabel(request.user.id)
    else:
        _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'affected': affected})


# ── Trash ───────────────────────────────────────────────────────────────────

def _trash_visible_q():
    """What the Trash tab manages: real deletions, plus overlap-hidden points
    whose overlap no longer exists (its kept device was deleted, cascading the
    record away) — otherwise those would be unreachable from anywhere."""
    return Q(reason='deleted') | Q(overlap__isnull=True)


@login_required
def trash_api(request):
    """Deleted real points, newest first."""
    from .log_cleanup_tasks import trash_retention_days
    from .models import TrashedLocation

    try:
        limit = min(500, max(1, int(request.GET.get('limit', 200))))
    except (TypeError, ValueError):
        limit = 200
    # Overlap-hidden points live in the same table but aren't trash: they are
    # managed (and unhidden) per overlap from the notification bell, so the
    # Trash tab neither lists, restores nor empties them.
    qs = (TrashedLocation.objects.filter(_trash_visible_q(), user=request.user)
          .select_related('device').order_by('-deleted_at'))
    total = qs.count()
    return JsonResponse({
        'total': total,
        'hidden_overlap': TrashedLocation.objects.filter(
            user=request.user, reason='overlap', overlap__isnull=False).count(),
        'retention_days': trash_retention_days(),
        'points': [{
            'id': t.id,
            'lat': _jf(t.latitude), 'lng': _jf(t.longitude),
            'timestamp': t.timestamp.isoformat(),
            'deleted_at': t.deleted_at.isoformat(),
            'device': t.device.name or t.device.device_id,
            'city': t.city, 'state': t.state, 'country': t.country,
        } for t in qs[:limit]],
    })


@login_required
@require_http_methods(["POST"])
def trash_restore_api(request):
    """Put deleted points back. Ids omitted means restore everything."""
    from . import editor_tasks
    from .models import TrashedLocation

    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        data = {}
    ids = _editor_ids(data)
    deleted = TrashedLocation.objects.filter(_trash_visible_q(), user=request.user)
    if ids:
        ids = list(deleted.filter(id__in=ids).values_list('id', flat=True))
    else:
        ids = list(deleted.values_list('id', flat=True)[:_EDITOR_MAX_IDS])
    restored = editor_tasks.restore_trashed(request.user, ids)
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'restored': restored})


@login_required
@require_http_methods(["POST"])
def trash_empty_api(request):
    """Permanently discard the trash."""
    from .models import TrashedLocation
    deleted, _ = TrashedLocation.objects.filter(_trash_visible_q(), user=request.user).delete()
    return JsonResponse({'status': 'ok', 'deleted': deleted})


# ── Notifications ───────────────────────────────────────────────────────────
# The navbar bell. Nothing is stored as a "notification": each item is derived
# from the state that needs a decision, so it disappears by itself once that
# state is resolved. The only source today is DeviceOverlap (overlap_tasks).

_NOTIF_RECENT_HIDDEN = 20


def _overlap_item(o, names):
    """One DeviceOverlap as a notification item, with per-device point counts."""
    from .models import TrashedLocation
    devices = []
    for dev_id in (o.device_a_id, o.device_b_id):
        if o.status == 'hidden' and dev_id == o.hidden_device_id:
            n = TrashedLocation.objects.filter(overlap=o, device_id=dev_id).count()
        else:
            n = Location.objects.filter(device_id=dev_id, timestamp__gte=o.start_time,
                                        timestamp__lte=o.end_time).count()
        devices.append({'id': dev_id, 'name': names.get(dev_id, str(dev_id)), 'points': n})
    return {
        'kind': 'device_overlap', 'overlap': o.kind, 'id': o.id, 'status': o.status,
        'start': o.start_time.isoformat(), 'end': o.end_time.isoformat(),
        'hidden_device': o.hidden_device_id,
        'devices': devices,
    }


@login_required
def notifications_api(request):
    """``?summary=1`` → just the pending count (every page load); otherwise the
    full panel: pending items plus recently hidden overlaps, which can be undone."""
    from .models import DeviceOverlap
    from . import flight_detect
    pending_qs = DeviceOverlap.objects.filter(user=request.user, status='pending')
    # Detected flights ride in their own keys, not in `items`/`unread`: the
    # app's Tracker tab reads those and expects every entry to be an overlap.
    # Reading them is a cache hit plus two small queries; the history scan
    # behind them runs in the background (flight_detect.candidates).
    flights_pending = flight_detect.pending(request.user)
    if request.GET.get('summary'):
        return JsonResponse({'unread': pending_qs.count(), 'flight_unread': len(flights_pending)})
    names = {d.id: (d.name or d.device_id)
             for d in Device.objects.filter(user=request.user)}
    pending = list(pending_qs.order_by('-start_time')[:50])
    hidden = list(DeviceOverlap.objects.filter(user=request.user, status='hidden')
                  .order_by('-resolved_at')[:_NOTIF_RECENT_HIDDEN])
    return JsonResponse({
        'unread': pending_qs.count(),
        'items': [_overlap_item(o, names) for o in pending],
        # Lets the app show only what concerns the tracker.
        'tracker_devices': list(HardwareTracker.objects.filter(user=request.user)
                                .values_list('device_id', flat=True)),
        'hidden': [_overlap_item(o, names) for o in hidden],
        'flight_suggestions': flights_pending[:20],
        'flight_unread': len(flights_pending),
    })


@login_required
@require_POST
def flight_suggestion_dismiss_api(request):
    """"Not a flight": stop suggesting this one. Web-only, so CSRF-checked."""
    from .models import DismissedFlightSuggestion
    data = _flight_json(request) or {}
    key = (data.get('key') or '').strip()
    if not re.match(r'^\d{4}-\d{2}-\d{2}:[A-Z0-9]{3}:[A-Z0-9]{3}$', key):
        return JsonResponse({'error': 'Bad suggestion key.'}, status=400)
    DismissedFlightSuggestion.objects.get_or_create(user=request.user, key=key)
    return JsonResponse({'status': 'ok'})


@login_required
@require_http_methods(["POST"])
def notifications_clear_api(request):
    """"Clear all": keep both tracks for every pending overlap. The
    non-destructive answer, so clearing never hides a point; the hidden list
    is undo history, not a notification, and is left alone."""
    from .models import DeviceOverlap
    n = DeviceOverlap.objects.filter(user=request.user, status='pending').update(
        status='dismissed', resolved_at=timezone.now())
    return JsonResponse({'status': 'ok', 'cleared': n})


def _own_overlap(request, overlap_id):
    from .models import DeviceOverlap
    return get_object_or_404(DeviceOverlap, id=overlap_id, user=request.user)


@csrf_exempt
@login_required
@require_http_methods(["POST"])
def overlap_hide_api(request, overlap_id):
    # Also called by the app's Tracker tab (session or Bearer, no CSRF token).
    err = _require_api_intent(request)
    if err:
        return err
    """Hide one device's points for the overlap window."""
    from . import overlap_tasks
    o = _own_overlap(request, overlap_id)
    try:
        data = _json_object(request.body or '{}')
        device_id = int(data.get('device_id'))
    except (TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({'error': 'device_id required'}, status=400)
    if o.status == 'hidden':
        return JsonResponse({'error': 'Already hidden — unhide it first.'}, status=409)
    if device_id not in (o.device_a_id, o.device_b_id):
        return JsonResponse({'error': 'That device is not part of this overlap.'}, status=400)
    hidden = overlap_tasks.hide_overlap(request.user, o, device_id)
    return JsonResponse({'status': 'ok', 'hidden': hidden})


@csrf_exempt
@login_required
@require_http_methods(["POST"])
def overlap_dismiss_api(request, overlap_id):
    # Also called by the app's Tracker tab (session or Bearer, no CSRF token).
    err = _require_api_intent(request)
    if err:
        return err
    """Keep both tracks; the window is never offered again."""
    o = _own_overlap(request, overlap_id)
    if o.status == 'pending':
        o.status = 'dismissed'
        o.resolved_at = timezone.now()
        o.save(update_fields=['status', 'resolved_at'])
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@login_required
@require_http_methods(["POST"])
def overlap_unhide_api(request, overlap_id):
    # Also called by the app's Tracker tab (session or Bearer, no CSRF token).
    err = _require_api_intent(request)
    if err:
        return err
    """Put a hidden overlap's points back (the overlap becomes dismissed)."""
    from . import overlap_tasks
    o = _own_overlap(request, overlap_id)
    if o.status != 'hidden':
        return JsonResponse({'error': 'Nothing hidden for this overlap.'}, status=409)
    restored = overlap_tasks.unhide_overlap(request.user, o)
    return JsonResponse({'status': 'ok', 'restored': restored})


# ── Health Connect ───────────────────────────────────────────────────────────
# Steps / distance / calories read from Android Health Connect, plus manually
# imported exercise sessions. Entirely self-contained: no endpoint here reads or
# writes Location, Visit, StatsSnapshot or any distance figure, and nothing in
# those pipelines reads HealthSample. Health works on an account that never
# enabled GPS tracking.
#
# Auth: @login_required alone is correct for both callers. ApiKeyAuthMiddleware
# already resolves request.user from an `Authorization: Bearer <key>` header
# when no session is present, so the Android app authenticates either way.
# push_location's manual get_api_key_user() dance exists only because
# GPSLogger/OwnTracks put the key in a query param or JSON body, which the
# middleware does not handle — the Roamly app always sends Bearer.

_HEALTH_KIND_SET = {k for k, _ in HEALTH_KINDS}
_HEALTH_MAX_SAMPLES = 1000      # per push; rows are small, backfill volume is high
_HEALTH_MAX_WORKOUTS = 50       # per import; this is a manual, deliberate action
_HEALTH_DELETE_CHUNK = 500
_HEALTH_CACHE_TTL = 600
_HEALTH_DAY_RAW_CAP = 600       # raw points returned by the day view, strided


def _health_gen(user_id):
    return cache.get(f"health_gen:{user_id}", 0)


def _require_api_intent(request):
    """Stand in for the CSRF token on endpoints that must stay @csrf_exempt.

    The mobile app authenticates with a session cookie plus a Bearer key and has
    no CSRF token, so those endpoints cannot use the token — but leaving them
    with no check at all meant a plain auto-submitting form on any page the user
    visited could fire them. Several read no body whatsoever
    (health_delete_api wipes every health record), which is precisely the shape
    a cross-origin form can send.

    Accept only requests that could not have been forged that way. Each clause
    is something a *simple* cross-origin request cannot produce, so any of them
    forces a preflight the app never answers:

      * Content-Type: application/json — Retrofit sets this for any @Body call.
      * Authorization: Bearer — the app always sends its API key; a form cannot
        set this header. This is what covers the app's bodiless POSTs.
      * X-Roamly-Client — sent by app builds after v1.21.0.
      * X-CSRFToken — the browser path, for anything the web UI also calls.

    Returns an error response, or None to proceed.
    """
    ctype = (request.META.get('CONTENT_TYPE') or '').split(';')[0].strip().lower()
    if ctype == 'application/json':
        return None
    if (request.META.get('HTTP_AUTHORIZATION') or '').lower().startswith('bearer '):
        return None
    if request.META.get('HTTP_X_ROAMLY_CLIENT'):
        return None
    if request.META.get('HTTP_X_CSRFTOKEN'):
        return None
    return JsonResponse(
        {'error': 'This endpoint requires an API client (missing Authorization, '
                  'X-CSRFToken or application/json body).'},
        status=403,
    )


def _require_json(request):
    """415 unless the body is declared as JSON.

    These endpoints must be @csrf_exempt (the app authenticates by session
    cookie or Bearer key and has no CSRF token), so this stands in for the
    missing token: an application/json POST is not a CORS "simple request", so a
    cross-origin forgery attempt triggers a preflight the app never answers.
    """
    ctype = (request.META.get('CONTENT_TYPE') or '').split(';')[0].strip().lower()
    if ctype != 'application/json':
        return JsonResponse({'error': 'Content-Type must be application/json'}, status=415)
    return None


def _health_tz_offset(request):
    """Browser Date.getTimezoneOffset() in minutes (UTC − local), same as journals/ask."""
    try:
        return int(request.GET.get('tz_offset') or 0)
    except (TypeError, ValueError):
        return 0


def _health_range(request):
    """Resolve (start, end) for a health read, mirroring distance_api's params.

    Returns (start, end) as aware datetimes, either bound possibly None.
    """
    all_time = request.GET.get('all')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    start_date, end_date = _checked_range(start_date, end_date)

    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end):
                end = aware_local(end, end_of_day=True)
            return start, end
        except (ValueError, TypeError):
            pass
    if all_time:
        return None, None
    hours = _hours_param(request.GET.get('hours', 24 * 30), default=24 * 30)
    return timezone.now() - timedelta(hours=hours), None


def _health_daily_totals(user, start, end, tz_offset=0, preferred_source=''):
    """Per-local-day totals for every metric, de-duplicated across source apps.

    This is the one genuinely subtle piece of the feature. Several apps (the
    phone's own step counter, Fitbit, Samsung Health, Strava) all write records
    for the *same* walk. Health Connect's own aggregate() API resolves that
    against a user-configured priority list; raw records carry no such dedupe, so
    a naive SUM over every row reports two or three times the real step count for
    anyone running more than one fitness app — which is most people who would
    want this feature.

    Within a single writing package records *are* non-overlapping (Health Connect
    truncates an app's own overlapping writes), so per-source sums are safe and
    cross-source sums are not. We therefore total to (day, kind, source) first
    and then pick exactly one source per (day, kind): the user's preferred source
    when it recorded anything that day, otherwise the source with the largest
    total, which is the most complete record of the day.

    Done in Python rather than as a GROUP BY because TruncDate is exactly where
    PostgreSQL and SQLite diverge on timezone handling, the per-source resolution
    is awkward to express in SQL, and the result is cached anyway.
    """
    qs = HealthSample.objects.filter(user=user)
    if start:
        qs = qs.filter(start_time__gte=start)
    if end:
        qs = qs.filter(start_time__lte=end)

    tz_delta = timedelta(minutes=tz_offset or 0)
    # .order_by() clears any inherited ordering before the streaming scan.
    rows = qs.order_by().values_list('start_time', 'kind', 'value', 'source')

    per_source = defaultdict(float)      # (day, kind, source) -> total
    for st, kind, value, source in rows.iterator(chunk_size=10000):
        if value is None:
            continue
        day = (st - tz_delta).strftime('%Y-%m-%d')
        per_source[(day, kind, source or '')] += float(value)

    # Resolve one source per (day, kind).
    candidates = defaultdict(dict)       # (day, kind) -> {source: total}
    for (day, kind, source), total in per_source.items():
        candidates[(day, kind)][source] = total

    totals = {}                          # (day, kind) -> total
    chosen = {}                          # day -> {kind: source}
    for (day, kind), by_source in candidates.items():
        if preferred_source and preferred_source in by_source:
            source = preferred_source
        else:
            source = max(by_source, key=lambda s: by_source[s])
        totals[(day, kind)] = by_source[source]
        chosen.setdefault(day, {})[kind] = source

    return totals, chosen


# ── Chart bucketing ─────────────────────────────────────────────────────────
#
# The per-day arrays below are the raw record and stay per-day — the heatmap
# reads them straight. The *charts* need an axis that scales with the range
# asked for, which a per-day series cannot give on its own: a year is 365
# unlabellable points, and a 30-day range with five recorded days draws those
# five evenly spaced as though they were consecutive, which is a plainly wrong
# picture of the month. So the chart series is bucketed to day / week / month
# and the axis is filled continuously — empty buckets included — rather than
# being whatever days happened to carry a record.

_HEALTH_MAX_BUCKETS = 400          # past this a finer bucket is unreadable anyway
_HEALTH_GRANULARITIES = ('day', 'week', 'month')
_HEALTH_BUCKET_KINDS = ('steps', 'distance', 'calories_active', 'calories_total')


def _health_bucket_start(d, granularity):
    """First day of d's bucket. Weeks are Monday-first, as everywhere else here."""
    if granularity == 'month':
        return d.replace(day=1)
    if granularity == 'week':
        return d - timedelta(days=d.weekday())
    return d


def _health_bucket_next(d, granularity):
    if granularity == 'month':
        return (d.replace(day=28) + timedelta(days=7)).replace(day=1)
    if granularity == 'week':
        return d + timedelta(days=7)
    return d + timedelta(days=1)


def _health_auto_granularity(span_days):
    if span_days <= 70:
        return 'day'
    if span_days <= 400:
        return 'week'
    return 'month'


def _health_axis_days(days, start, end, tz_offset):
    """(first, last) dates for the chart axis.

    The requested window wins wherever it is bounded, so a "last 30 days" chart
    covers thirty days even when only five of them recorded anything; an
    unbounded side falls back to the extent of the data. Recorded days are never
    clipped off their own chart, whatever the window says.
    """
    tz_delta = timedelta(minutes=tz_offset or 0)
    data_first = date.fromisoformat(days[0]) if days else None
    data_last = date.fromisoformat(days[-1]) if days else None
    today = (timezone.now() - tz_delta).date()

    first = (start - tz_delta).date() if start else data_first
    last = (end - tz_delta).date() if end else (max(data_last, today) if data_last else today)
    if first is None or last is None:
        return None, None
    if data_first and data_first < first:
        first = data_first
    if data_last and data_last > last:
        last = data_last
    if last < first:
        first, last = last, first
    return first, last


def _health_bucketed(days, series, start, end, tz_offset, granularity='auto'):
    """Bucket the per-day series onto a continuous day/week/month axis."""
    first, last = _health_axis_days(days, start, end, tz_offset)
    if first is None:
        return {'granularity': 'day', 'buckets': []}

    span = (last - first).days + 1
    gran = (granularity if granularity in _HEALTH_GRANULARITIES
            else _health_auto_granularity(span))

    # Coarsen until the axis is actually plottable: an explicit ?granularity=day
    # over ten years of history would otherwise ask for thousands of points.
    est = {'day': span, 'week': span / 7.0, 'month': span / 30.4}
    while gran != 'month' and est[gran] > _HEALTH_MAX_BUCKETS:
        gran = _HEALTH_GRANULARITIES[_HEALTH_GRANULARITIES.index(gran) + 1]

    index = {day: i for i, day in enumerate(days)}
    buckets = []
    cursor = _health_bucket_start(first, gran)
    while cursor <= last:
        nxt = _health_bucket_next(cursor, gran)
        sums = dict.fromkeys(_HEALTH_BUCKET_KINDS, 0.0)
        recorded = 0
        d = cursor
        while d < nxt:
            i = index.get(d.isoformat())
            if i is not None:
                had = False
                for kind in _HEALTH_BUCKET_KINDS:
                    value = series.get(kind, [])[i] if i < len(series.get(kind, [])) else 0.0
                    sums[kind] += value
                    had = had or value > 0
                if had:
                    recorded += 1
            d += timedelta(days=1)
        end_day = min(nxt - timedelta(days=1), last)
        bucket = {
            'key': cursor.isoformat(),
            'start': cursor.isoformat(),
            'end': end_day.isoformat(),
            'days': (end_day - cursor).days + 1,
            'recorded_days': recorded,
        }
        bucket.update({kind: round(sums[kind], 2) for kind in _HEALTH_BUCKET_KINDS})
        buckets.append(bucket)
        cursor = nxt

    return {'granularity': gran, 'buckets': buckets}


def _health_daily_payload(user, start, end, tz_offset=0, preferred_source='',
                          granularity='auto'):
    """Array-parallel daily series, shaped like distance_api's {days, distances}."""
    totals, chosen = _health_daily_totals(user, start, end, tz_offset, preferred_source)
    days = sorted({day for day, _ in totals})

    series = {kind: [round(totals.get((day, kind), 0.0), 2) for day in days]
              for kind in _HEALTH_KIND_SET}

    grand = {kind: round(sum(series[kind]), 2) for kind in _HEALTH_KIND_SET}
    steps = series.get('steps', [])
    active_days = sum(1 for v in steps if v > 0)
    best_idx = max(range(len(steps)), key=lambda i: steps[i]) if steps else None

    payload = {
        'days': days,
        'steps': series.get('steps', []),
        'distance': series.get('distance', []),
        'calories_active': series.get('calories_active', []),
        'calories_total': series.get('calories_total', []),
        'sources': chosen,
        'totals': {
            'steps': grand.get('steps', 0),
            'distance_m': grand.get('distance', 0),
            'calories_active': grand.get('calories_active', 0),
            'calories_total': grand.get('calories_total', 0),
            'active_days': active_days,
            'avg_steps': round(grand.get('steps', 0) / active_days, 1) if active_days else 0,
        },
        'best_day': ({'date': days[best_idx], 'steps': steps[best_idx]}
                     if best_idx is not None and steps and steps[best_idx] > 0 else None),
        'tz_offset': tz_offset,
    }
    payload.update(_health_bucketed(days, series, start, end, tz_offset, granularity))
    return payload


_HEALTH_DAY_MAX_CITIES = 8


def _health_day_cities(user, start, end):
    """Towns the user was in during a day window, with time spent in each.

    Attribution reuses the Visits page's own rule (`_visits_dwell_gap`, which
    credits an interval to the place the earlier fix was in and caps it when the
    label changes), so an hour reported here agrees with what /visits/ says
    rather than being a second, differently-counted estimate of the same day.

    Health has no Device FK by design — it must work on an account that never
    enabled GPS tracking — so this is a plain best-effort join by time window,
    and an account with no location history simply gets an empty list.
    """
    points = (Location.objects
              .filter(device__user=user, timestamp__gte=start, timestamp__lte=end)
              .exclude(city='')
              .order_by('timestamp')
              .values_list('timestamp', 'city', 'state', 'country', 'country_code',
                           'latitude', 'longitude'))

    seconds = defaultdict(float)
    counts = defaultdict(int)
    first_seen = {}
    prev = None
    for row in points.iterator(chunk_size=5000):
        cur = tuple(row)
        key = (cur[1], cur[2], cur[3], cur[4])
        counts[key] += 1
        first_seen.setdefault(key, cur[0])
        if prev is not None:
            gap = _visits_dwell_gap(prev, cur, 'city')
            if gap > 0:
                seconds[(prev[1], prev[2], prev[3], prev[4])] += gap
        prev = cur

    rows = []
    for key, n in counts.items():
        city, state_val, country_val, _cc = key
        rows.append({
            'city': city,
            'state': state_val,
            'country': country_val,
            'label': f"{city}, {state_val}" if state_val else city,
            'seconds': round(seconds.get(key, 0.0)),
            'points': n,
            'first_seen': first_seen[key].isoformat(),
        })

    # Longest stay first; a town with no credited time (a single fix as the day
    # ended) still belongs on the list, ordered by when it was reached.
    rows.sort(key=lambda r: (-r['seconds'], r['first_seen']))
    return rows[:_HEALTH_DAY_MAX_CITIES]


def _health_workout_payload(w):
    return {
        'id': w.id,
        'external_id': w.external_id,
        'recorded': False,
        'start': w.start_time.isoformat(),
        'end': w.end_time.isoformat(),
        'exercise_type': w.exercise_type,
        'exercise_slug': w.exercise_slug,
        'title': w.title,
        'notes': w.notes,
        'duration_s': w.duration_s,
        'steps': w.steps,
        'distance_m': w.distance_m,
        'calories_kcal': w.calories_kcal,
        'avg_heart_rate': w.avg_heart_rate,
        'source': w.source,
        'imported_at': w.imported_at.isoformat() if w.imported_at else None,
    }


# Roamly's own recorded activities, shown beside imported Health Connect
# sessions. The slug is what the web page's icon lookup and the app both key on.
_ACTIVITY_WORKOUT_SLUG = {
    'ride': 'biking', 'run': 'running', 'walk': 'walking', 'hike': 'hiking',
    'row': 'rowing', 'other': 'workout',
}


def _health_window_totals(user, start, end, preferred=''):
    """Steps / calories / distance the phone recorded between two instants.

    "Calories for the times the workout was happening and steps from that
    time": a recorded activity has no Health Connect totals of its own, so they
    are read back out of HealthSample. Records that straddle a window edge are
    pro-rated by overlap (a Zepp remainder row spans the whole day, a step
    record can start before Start was tapped), and one source is chosen per kind
    exactly as the daily view does, so a walk is not counted by two apps at once.
    """
    qs = (HealthSample.objects
          .filter(user=user, start_time__lt=end, end_time__gt=start)
          .order_by().values_list('start_time', 'end_time', 'kind', 'value', 'source'))
    per = defaultdict(float)           # (kind, source) -> value inside the window
    for st, en, kind, value, source in qs.iterator(chunk_size=2000):
        if value is None:
            continue
        span = (en - st).total_seconds()
        if span <= 0:
            frac = 1.0
        else:
            overlap = (min(en, end) - max(st, start)).total_seconds()
            frac = max(0.0, min(1.0, overlap / span))
        per[(kind, source or '')] += float(value) * frac
    by_kind = defaultdict(dict)
    for (kind, source), total in per.items():
        by_kind[kind][source] = total
    out = {}
    for kind, by_source in by_kind.items():
        source = preferred if preferred in by_source else max(by_source, key=lambda x: by_source[x])
        out[kind] = by_source[source]
    return out


def _health_activity_payload(act, preferred='', weight_kg=None):
    """An Activity shaped like _health_workout_payload, flagged ``recorded``."""
    totals = _health_window_totals(act.user, act.start_time, act.end_time, preferred)
    kcal = totals.get('calories_active') or totals.get('calories_total')
    steps = totals.get('steps')
    dist_m = act.distance_km * 1000 if act.distance_km else (totals.get('distance') or None)
    # No recorded calories for the window: an estimate from the kind, the time
    # and the average speed (health_calc), flagged so the page can say "est.".
    est_kcal = None
    if not kcal:
        est_kcal = health_calc.estimate_activity_kcal(
            act.kind, act.moving_seconds or act.elapsed_seconds
            or (act.end_time - act.start_time).total_seconds(),
            weight_kg, act.avg_speed_kmh)
    return {
        'id': act.id,
        'external_id': f'activity:{act.id}',
        'recorded': True,
        'kind': act.kind,
        'start': act.start_time.isoformat(),
        'end': act.end_time.isoformat(),
        'exercise_type': 0,
        'exercise_slug': _ACTIVITY_WORKOUT_SLUG.get(act.kind, 'workout'),
        'title': act.title,
        'notes': act.notes,
        'duration_s': act.elapsed_seconds or int((act.end_time - act.start_time).total_seconds()),
        'steps': int(round(steps)) if steps else None,
        'distance_m': dist_m,
        'calories_kcal': round(kcal, 1) if kcal else None,
        'calories_estimated_kcal': est_kcal,
        'avg_heart_rate': None,
        'source': 'Roamly',
        'imported_at': None,
        'url': f'/activities/{act.id}/',
    }


def _health_preferred(user):
    profile = getattr(user, 'profile', None)
    return getattr(profile, 'health_preferred_source', '') or ''


def _health_body_profile(user):
    """Weight / height / age / sex for the calorie estimates, or ``{}`` entries None.

    There is no body-measurement field on ``UserProfile`` today, so this returns
    nothing and ``health_calc`` falls back to its defaults (and says so). It reads
    each by name (``weight_kg``, ``height_cm``, ``birth_year``, ``sex``) so adding
    those fields later needs no change here.
    """
    profile = getattr(user, 'profile', None)
    weight = getattr(profile, 'weight_kg', None)
    height = getattr(profile, 'height_cm', None)
    birth_year = getattr(profile, 'birth_year', None)
    age = None
    try:
        if birth_year:
            age = timezone.now().year - int(birth_year)
    except (TypeError, ValueError):
        age = None
    return {'weight_kg': weight, 'height_cm': height, 'age_years': age,
            'sex': getattr(profile, 'sex', None)}


def _health_bmr(user):
    """The user's resting-burn estimate (``health_calc.estimate_bmr``'s dict)."""
    b = _health_body_profile(user)
    return health_calc.estimate_bmr(b['weight_kg'], b['height_cm'], b['age_years'], b['sex'])


def _health_burn_payload(user, totals, workouts_kcal, day_fraction=1.0):
    """The estimated total burn for one day, as the Health page and the AI show it.

    ``totals`` is the day's per-kind totals (``steps``, ``calories_active``, ...).
    """
    bmr = _health_bmr(user)
    burn = health_calc.estimate_daily_burn(
        bmr['kcal'],
        active_recorded_kcal=(totals or {}).get('calories_active'),
        total_recorded_kcal=(totals or {}).get('calories_total'),
        workouts_kcal=workouts_kcal,
        steps=(totals or {}).get('steps'),
        weight_kg=bmr['weight_kg'],
        day_fraction=day_fraction)
    burn['bmr_basis'] = bmr['basis']
    burn['day_fraction'] = round(day_fraction, 3)
    return burn


def _health_day_fraction(d, tz_offset):
    """How much of local day ``d`` has elapsed: 1 for a past day, 0 for a future one."""
    local_now = timezone.now().replace(tzinfo=None) - timedelta(minutes=tz_offset or 0)
    today = local_now.date()
    if d < today:
        return 1.0
    if d > today:
        return 0.0
    return (local_now.hour * 3600 + local_now.minute * 60 + local_now.second) / 86400.0


def _health_workouts_kcal(workouts):
    """Sum of a day's workout calories, using the estimate where none was recorded."""
    total = 0.0
    for w in workouts:
        total += float(w.get('calories_kcal') or w.get('calories_estimated_kcal') or 0)
    return total


_HEALTH_SUMMARY_MAX_DAYS = 62
_HEALTH_SUMMARY_MAX_WORKOUTS = 60


def _server_tz_offset():
    """Browser-style offset (minutes, UTC minus local) of the zone active now."""
    off = timezone.localtime().utcoffset()
    return int(-off.total_seconds() // 60) if off is not None else 0


def _health_summary_window(user, win_start, win_end, include_days=True):
    """``_health_summary`` for an aware [win_start, win_end) window in the active zone.

    Returns None when the window is longer than the summary's cap (a year's
    recap would otherwise silently describe only its last two months), or empty.
    """
    d0 = timezone.localtime(win_start).date()
    d1 = timezone.localtime(win_end - timedelta(seconds=1)).date()
    if (d1 - d0).days + 1 > _HEALTH_SUMMARY_MAX_DAYS:
        return None
    try:
        return _health_summary(user, d0, d1, _server_tz_offset(), include_days)
    except Exception:
        logger.exception("health summary failed for user %s", getattr(user, 'id', None))
        return None


def _health_summary(user, d0, d1, tz_offset=0, include_days=True):
    """Steps, calories and the estimated total burn for local days ``d0``..``d1``.

    One compact structure for everything that reads health on the user's behalf
    (the Ask ``get_health`` tool, the journal recap, the summary and year-ago
    emails). Returns ``None`` when nothing was recorded in the span, so a caller
    can leave the key out instead of telling a model about an empty record.

    Per day: steps, distance, recorded active / total calories, the estimated
    total burn (``health_calc.estimate_daily_burn``) and the day's workouts and
    recorded activities with their steps and calories. ``include_days=False``
    keeps only the totals. Capped at ``_HEALTH_SUMMARY_MAX_DAYS`` days.
    """
    if d1 < d0:
        d0, d1 = d1, d0
    if (d1 - d0).days + 1 > _HEALTH_SUMMARY_MAX_DAYS:
        d0 = d1 - timedelta(days=_HEALTH_SUMMARY_MAX_DAYS - 1)
    start = _journal_day_bounds(d0, tz_offset)[0]
    end = _journal_day_bounds(d1, tz_offset)[1]
    tz_delta = timedelta(minutes=tz_offset or 0)
    preferred = _health_preferred(user)
    totals, _chosen = _health_daily_totals(user, start, end, tz_offset, preferred)

    weight = _health_body_profile(user).get('weight_kg')
    by_day = defaultdict(list)
    for w in HealthWorkout.objects.filter(user=user, start_time__gte=start, start_time__lte=end):
        by_day[(w.start_time - tz_delta).strftime('%Y-%m-%d')].append(_health_workout_payload(w))
    acts = (Activity.objects.filter(user=user, start_time__gte=start, start_time__lte=end)
            .order_by('start_time')[:_HEALTH_SUMMARY_MAX_WORKOUTS])
    for a in acts:
        by_day[(a.start_time - tz_delta).strftime('%Y-%m-%d')].append(
            _health_activity_payload(a, preferred, weight))

    days = []
    grand = defaultdict(float)
    workouts_listed = 0
    d = d0
    while d <= d1:
        key = d.isoformat()
        day_totals = {k: totals.get((key, k)) for k in _HEALTH_KIND_SET}
        day_workouts = sorted(by_day.get(key, []), key=lambda w: w['start'])
        if not any(day_totals.values()) and not day_workouts:
            d += timedelta(days=1)
            continue
        burn = _health_burn_payload(user, day_totals, _health_workouts_kcal(day_workouts),
                                    _health_day_fraction(d, tz_offset))
        row = {
            'date': key,
            'steps': int(round(day_totals['steps'])) if day_totals.get('steps') else None,
            'distance_km': round(day_totals['distance'] / 1000, 2) if day_totals.get('distance') else None,
            'active_calories_kcal': round(day_totals['calories_active']) if day_totals.get('calories_active') else None,
            'total_calories_recorded_kcal': round(day_totals['calories_total']) if day_totals.get('calories_total') else None,
            'estimated_total_burn_kcal': burn['total_kcal'],
            'estimated_rest_kcal': burn['bmr_kcal'],
            'estimated_active_kcal': burn['active_kcal'],
            'active_kcal_basis': burn['active_source'],
        }
        if day_workouts:
            row['workouts'] = []
            for w in day_workouts:
                if workouts_listed >= _HEALTH_SUMMARY_MAX_WORKOUTS:
                    break
                workouts_listed += 1
                row['workouts'].append({
                    'title': w.get('title') or w.get('exercise_slug'),
                    'type': w.get('exercise_slug'),
                    'recorded_in_roamly': bool(w.get('recorded')),
                    'minutes': round((w.get('duration_s') or 0) / 60),
                    'steps': w.get('steps'),
                    'distance_km': round(w['distance_m'] / 1000, 2) if w.get('distance_m') else None,
                    'calories_kcal': round(w['calories_kcal']) if w.get('calories_kcal') else None,
                    'calories_estimated_kcal': (round(w['calories_estimated_kcal'])
                                                if w.get('calories_estimated_kcal') else None),
                })
        days.append(row)
        for k in ('steps', 'active_calories_kcal', 'estimated_total_burn_kcal'):
            grand[k] += row[k] or 0
        grand['workouts'] += len(day_workouts)
        d += timedelta(days=1)

    if not days:
        return None
    n = len(days)
    out = {
        'from': d0.isoformat(), 'to': d1.isoformat(), 'days_with_data': n,
        'total_steps': int(grand['steps']),
        'average_steps_per_day': int(round(grand['steps'] / n)),
        'total_active_calories_kcal': int(grand['active_calories_kcal']) or None,
        'average_estimated_total_burn_kcal': int(round(grand['estimated_total_burn_kcal'] / n)),
        'workouts': int(grand['workouts']),
        'note': ('estimated_total_burn_kcal = an estimated resting burn (from a default body profile, '
                 'not measured) + active calories (recorded where the phone/watch gave them, else '
                 'estimated from workouts or steps). Treat it as an estimate, say so, and never quote '
                 'it as exact.'),
    }
    if include_days:
        out['days'] = days
    return out


# ── Health page ──────────────────────────────────────────────────────────────

@login_required
def health_view(request):
    return render(request, layout_templates(request, 'health'))


# ── Health ingest (called by the Android app) ────────────────────────────────

@login_required
@csrf_exempt
@require_http_methods(["POST"])
def health_samples_push(request):
    """Ingest a batch of raw Health Connect records, plus any deletions.

    Body: {"samples": [...], "deleted": ["<external_id>", ...]}

    Note there is no geometry column on HealthSample, so the manual
    Point(lng, lat, srid=4326) assignment that push_location_batch needs before
    its bulk_create does NOT apply here — do not add it by pattern-matching.
    """
    err = _require_api_intent(request)
    if err:
        return err
    err = _require_json(request)
    if err:
        return err
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected an object'}, status=400)

    samples = data.get('samples') or []
    deleted = data.get('deleted') or []
    if not isinstance(samples, list) or not isinstance(deleted, list):
        return JsonResponse({'error': 'samples and deleted must be lists'}, status=400)
    if len(samples) > _HEALTH_MAX_SAMPLES:
        return JsonResponse(
            {'error': f'Batch too large (max {_HEALTH_MAX_SAMPLES})'}, status=400)

    user = request.user
    submitted = len(samples)
    to_create = []
    incoming_modified = {}

    for row in samples:
        if not isinstance(row, dict):
            continue
        # 'hc_id' is the original wire name; mobile v1.21.0 shipped before the
        # rename to external_id and is already installed, so both are accepted.
        ext_id = str(row.get('external_id') or row.get('hc_id') or '').strip()[:120]
        kind = str(row.get('kind') or '').strip()
        if not ext_id or kind not in _HEALTH_KIND_SET:
            continue
        try:
            value = float(row.get('value'))
        except (TypeError, ValueError):
            continue
        start = _parse_timestamp(row.get('start'))
        end = _parse_timestamp(row.get('end')) or start
        if not start:
            continue
        zone = row.get('zone_offset_seconds')
        try:
            zone = int(zone) if zone is not None else None
        except (TypeError, ValueError):
            zone = None
        last_modified = _parse_timestamp(row.get('last_modified'))
        if last_modified:
            incoming_modified[ext_id] = (last_modified, value)
        to_create.append(HealthSample(
            user=user, kind=kind, value=value,
            start_time=start, end_time=end,
            zone_offset_seconds=zone,
            source=str(row.get('source') or '')[:128],
            device_id=str(row.get('device_id') or '')[:100],
            external_id=ext_id, last_modified=last_modified,
        ))

    before = HealthSample.objects.filter(user=user).count() if to_create else 0
    if to_create:
        try:
            HealthSample.objects.bulk_create(to_create, ignore_conflicts=True)
        except Exception:
            for obj in to_create:
                try:
                    obj.save()
                except Exception:
                    pass
    after = HealthSample.objects.filter(user=user).count() if to_create else 0
    # Counted by difference rather than len(bulk_create(...)): on PostgreSQL the
    # returned list includes rows that were skipped by ignore_conflicts, so
    # len() overcounts (a pre-existing bug in push_location_batch).
    accepted = max(0, after - before)

    # Health Connect can revise a record in place — same hc_id, newer
    # lastModifiedTime. ignore_conflicts would silently keep the stale value, so
    # refresh the rows whose incoming copy is newer than what we hold.
    updated = 0
    if incoming_modified:
        existing = (HealthSample.objects
                    .filter(user=user, external_id__in=list(incoming_modified))
                    .only('id', 'external_id', 'value', 'last_modified'))
        stale = []
        for obj in existing:
            new_modified, new_value = incoming_modified.get(obj.external_id, (None, None))
            if new_modified and (obj.last_modified is None or new_modified > obj.last_modified):
                obj.value = new_value
                obj.last_modified = new_modified
                stale.append(obj)
        if stale:
            HealthSample.objects.bulk_update(stale, ['value', 'last_modified'])
            updated = len(stale)

    removed = 0
    if deleted:
        ids = [str(x)[:120] for x in deleted[:_HEALTH_MAX_SAMPLES] if x]
        for i in range(0, len(ids), _HEALTH_DELETE_CHUNK):
            chunk = ids[i:i + _HEALTH_DELETE_CHUNK]
            n, _ = HealthSample.objects.filter(user=user, external_id__in=chunk).delete()
            removed += n

    if accepted or updated or removed:
        _bust_health_cache(user.id)

    return JsonResponse({'status': 'ok', 'submitted': submitted, 'accepted': accepted,
                         'updated': updated, 'deleted': removed})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def health_workouts_import(request):
    """Import exercise sessions the user picked in the app.

    Totals ride in from the phone (computed there via Health Connect's
    aggregate() over the session window) rather than being recomputed from
    HealthSample: steps aren't recorded for a bike ride, the user may not have
    granted every metric permission, and a session can predate the sample sync
    window — so recomputing here would quietly report zeros.
    """
    err = _require_api_intent(request)
    if err:
        return err
    err = _require_json(request)
    if err:
        return err
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    rows = data.get('workouts') if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return JsonResponse({'error': 'Expected a list of workouts'}, status=400)
    if len(rows) > _HEALTH_MAX_WORKOUTS:
        return JsonResponse(
            {'error': f'Too many workouts (max {_HEALTH_MAX_WORKOUTS})'}, status=400)

    user = request.user
    to_create = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ext_id = str(row.get('external_id') or row.get('hc_id') or '').strip()[:120]
        start = _parse_timestamp(row.get('start'))
        end = _parse_timestamp(row.get('end')) or start
        if not ext_id or not start:
            continue

        def _num(key, cast=float):
            try:
                v = row.get(key)
                return cast(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        zone = _num('zone_offset_seconds', int)
        to_create.append(HealthWorkout(
            user=user, external_id=ext_id, start_time=start, end_time=end,
            zone_offset_seconds=zone,
            source=str(row.get('source') or '')[:128],
            device_id=str(row.get('device_id') or '')[:100],
            exercise_type=_num('exercise_type', int) or 0,
            exercise_slug=str(row.get('exercise_slug') or '')[:40],
            title=str(row.get('title') or '')[:200],
            notes=str(row.get('notes') or ''),
            duration_s=_num('duration_s', int) or int((end - start).total_seconds()),
            steps=_num('steps', int),
            distance_m=_num('distance_m'),
            calories_kcal=_num('calories_kcal'),
            avg_heart_rate=_num('avg_heart_rate'),
        ))

    before = HealthWorkout.objects.filter(user=user).count()
    if to_create:
        HealthWorkout.objects.bulk_create(to_create, ignore_conflicts=True)
    accepted = max(0, HealthWorkout.objects.filter(user=user).count() - before)
    if accepted:
        _bust_health_cache(user.id)
    return JsonResponse({'status': 'ok', 'submitted': len(rows), 'accepted': accepted})


@login_required
@require_http_methods(["GET"])
def health_imported_workouts_api(request):
    """The hc_ids already imported in a window.

    The mobile browse list uses this to mark rows as imported, so the server
    stays the single source of truth — importing on one phone and browsing on
    another agree, and a server-side delete shows up immediately. Cheaper than a
    local Room table, and it can't drift.
    """
    qs = HealthWorkout.objects.filter(user=request.user)
    start, end = _health_range(request)
    if start:
        qs = qs.filter(start_time__gte=start)
    if end:
        qs = qs.filter(start_time__lte=end)
    # Response key stays 'hc_ids' — mobile v1.21.0 reads that name.
    return JsonResponse({'hc_ids': list(qs.order_by().values_list('external_id', flat=True))})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def health_workout_delete(request, workout_id):
    err = _require_api_intent(request)
    if err:
        return err
    deleted, _ = HealthWorkout.objects.filter(user=request.user, id=workout_id).delete()
    if deleted:
        _bust_health_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'deleted': deleted})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def health_delete_api(request):
    """Wipe every health row for the user — the escape hatch for a bad sync.

    The phone must clear its stored changes token afterwards, or the next
    incremental sync will report only what changed since the deletion and the
    history will not come back.
    """
    err = _require_api_intent(request)
    if err:
        return err
    samples, _ = HealthSample.objects.filter(user=request.user).delete()
    workouts, _ = HealthWorkout.objects.filter(user=request.user).delete()
    _bust_health_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'samples': samples, 'workouts': workouts})


# ── Health reads (the web page) ──────────────────────────────────────────────

@login_required
def health_daily_api(request):
    try:
        return _health_daily_api_inner(request)
    except (Http404, PermissionDenied):
        raise   # a 404/403, not a server error
    except Exception as exc:
        import traceback
        logger.error("health_daily_api error: %s\n%s", exc, traceback.format_exc())
        return JsonResponse({'error': str(exc), 'type': type(exc).__name__}, status=500)


def _health_daily_api_inner(request):
    gen = _health_gen(request.user.id)
    cache_key = f"health:daily:{request.user.id}:{gen}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    tz_offset = _health_tz_offset(request)
    start, end = _health_range(request)
    profile = getattr(request.user, 'profile', None)
    preferred = getattr(profile, 'health_preferred_source', '') or ''

    granularity = (request.GET.get('granularity') or 'auto').strip().lower()

    payload = _health_daily_payload(request.user, start, end, tz_offset, preferred,
                                    granularity)
    cache.set(cache_key, payload, timeout=_HEALTH_CACHE_TTL)
    return JsonResponse(payload)


@login_required
def health_day_api(request, date_str):
    try:
        return _health_day_api_inner(request, date_str)
    except (Http404, PermissionDenied):
        raise   # a 404/403, not a server error
    except Exception as exc:
        import traceback
        logger.error("health_day_api error: %s\n%s", exc, traceback.format_exc())
        return JsonResponse({'error': str(exc), 'type': type(exc).__name__}, status=500)


def _health_day_api_inner(request, date_str):
    """One local day: hourly buckets, that day's workouts, and the raw records.

    This is the payoff for storing raw Health Connect records instead of daily
    totals — it can show *when* the user was moving, which a daily aggregate
    could never reconstruct.
    """
    d = _parse_date_only(date_str)
    if not d:
        return JsonResponse({'error': 'Invalid date'}, status=400)

    # Cached like the daily series, and for a stronger reason since this scans
    # health samples *and* location rows: opening several days in a row is the
    # normal way to use the panel. Keyed on health_gen only, so a city label
    # filled in by the geocoder after the fact lags by up to the TTL — the same
    # trade the fog and place-suggestion caches already make for a whole-history
    # scan that no single push can meaningfully invalidate.
    gen = _health_gen(request.user.id)
    cache_key = f"health:day:{request.user.id}:{gen}:{date_str}:{request.GET.urlencode()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    tz_offset = _health_tz_offset(request)
    # Reuse the canonical browser-offset → UTC-window converter rather than
    # writing a second one.
    start, end = _journal_day_bounds(d, tz_offset)

    qs = (HealthSample.objects
          .filter(user=request.user, start_time__gte=start, start_time__lte=end)
          .order_by('start_time'))

    tz_delta = timedelta(minutes=tz_offset or 0)
    hourly = {kind: [0.0] * 24 for kind in _HEALTH_KIND_SET}
    # Per-source, then resolved — same cross-source dedupe as the daily view.
    per_source = defaultdict(float)      # (hour, kind, source) -> total
    raw = []
    for st, en, kind, value, source in qs.values_list(
            'start_time', 'end_time', 'kind', 'value', 'source').iterator(chunk_size=5000):
        if value is None:
            continue
        hour = (st - tz_delta).hour
        per_source[(hour, kind, source or '')] += float(value)
        if kind == 'steps':
            raw.append({'start': st.isoformat(), 'end': en.isoformat() if en else None,
                        'value': float(value), 'source': source or ''})

    candidates = defaultdict(dict)
    for (hour, kind, source), total in per_source.items():
        candidates[(hour, kind)][source] = total
    profile = getattr(request.user, 'profile', None)
    preferred = getattr(profile, 'health_preferred_source', '') or ''
    for (hour, kind), by_source in candidates.items():
        source = preferred if preferred in by_source else max(by_source, key=lambda s: by_source[s])
        if kind in hourly:
            hourly[kind][hour] = round(by_source[source], 2)

    if len(raw) > _HEALTH_DAY_RAW_CAP:
        stride = max(1, len(raw) // _HEALTH_DAY_RAW_CAP)
        raw = raw[::stride]

    workouts = (HealthWorkout.objects
                .filter(user=request.user, start_time__gte=start, start_time__lte=end)
                .order_by('start_time'))
    # Activities recorded in Roamly sit in the same list, with their calories
    # and steps read back out of the samples for their own time window.
    activities = (Activity.objects
                  .filter(user=request.user, start_time__gte=start, start_time__lte=end)
                  .select_related('user').order_by('start_time'))
    day_workouts = [_health_workout_payload(w) for w in workouts]
    weight = _health_body_profile(request.user).get('weight_kg')
    day_workouts += [_health_activity_payload(a, preferred, weight) for a in activities]
    day_workouts.sort(key=lambda w: w['start'])

    day_totals = {kind: round(sum(hourly[kind]), 2) for kind in hourly}
    payload = {
        'date': date_str,
        'hourly': hourly,
        'totals': day_totals,
        'burn': _health_burn_payload(
            request.user, day_totals, _health_workouts_kcal(day_workouts),
            _health_day_fraction(d, tz_offset)),
        'raw': raw,
        'workouts': day_workouts,
        'cities': _health_day_cities(request.user, start, end),
        'tz_offset': tz_offset,
    }
    cache.set(cache_key, payload, timeout=_HEALTH_CACHE_TTL)
    return JsonResponse(payload)


@login_required
def health_workouts_api(request):
    """Imported Health Connect sessions *and* activities recorded in Roamly.

    The two are merged newest-first. Paging merges after fetching ``offset +
    limit`` from each side, which is exact for a merge of two sorted lists and
    cheap at the sizes involved (a person's workouts, not their location points).
    """
    start, end = _health_range(request)
    wqs = HealthWorkout.objects.filter(user=request.user)
    aqs = Activity.objects.filter(user=request.user).select_related('user')
    if start:
        wqs = wqs.filter(start_time__gte=start)
        aqs = aqs.filter(start_time__gte=start)
    if end:
        wqs = wqs.filter(start_time__lte=end)
        aqs = aqs.filter(start_time__lte=end)
    # A negative limit reached the queryset slice below (Django refuses those): a 500.
    limit = _int_param(request.GET.get('limit'), 200, 1, 1000)
    offset = _int_param(request.GET.get('offset'), 0, 0, 10 ** 9)
    w_total, a_total = wqs.count(), aqs.count()
    total = w_total + a_total
    preferred = _health_preferred(request.user)
    merged = [_health_workout_payload(w) for w in wqs.order_by('-start_time')[:offset + limit]]
    weight = _health_body_profile(request.user).get('weight_kg')
    merged += [_health_activity_payload(a, preferred, weight)
               for a in aqs.order_by('-start_time')[:offset + limit]]
    merged.sort(key=lambda w: w['start'], reverse=True)
    return JsonResponse({
        'workouts': merged[offset:offset + limit],
        'count': total,
        'imported_count': w_total,
        'recorded_count': a_total,
        'has_more': offset + limit < total,
    })


@login_required
def health_status_api(request):
    """Whether health is connected, and which apps have been writing.

    `sources` is what makes the cross-source double-counting problem visible to
    the user and lets them pin a preferred app, rather than leaving them to
    wonder why their step count looks doubled.
    """
    user = request.user
    samples = HealthSample.objects.filter(user=user)
    sample_count = samples.count()
    newest = samples.order_by('-start_time').values_list('start_time', flat=True).first()
    oldest = samples.order_by('start_time').values_list('start_time', flat=True).first()

    sources = []
    if sample_count:
        agg = (samples.order_by()
               .values('source', 'kind')
               .annotate(n=Count('id'), first=Min('start_time'), last=Max('start_time')))
        for row in agg:
            sources.append({
                'source': row['source'] or '',
                'kind': row['kind'],
                'count': row['n'],
                'first': row['first'].isoformat() if row['first'] else None,
                'last': row['last'].isoformat() if row['last'] else None,
            })
        sources.sort(key=lambda r: -r['count'])

    profile = getattr(user, 'profile', None)
    last_workout = (HealthWorkout.objects.filter(user=user)
                    .order_by('-start_time').values_list('start_time', flat=True).first())

    return JsonResponse({
        'connected': sample_count > 0,
        'sample_count': sample_count,
        'workout_count': HealthWorkout.objects.filter(user=user).count(),
        'earliest': oldest.isoformat() if oldest else None,
        'latest': newest.isoformat() if newest else None,
        'last_workout_at': last_workout.isoformat() if last_workout else None,
        'sources': sources,
        'preferred_source': getattr(profile, 'health_preferred_source', '') or '',
    })


@login_required
@require_http_methods(["GET", "POST"])
def health_source_api(request):
    """Get/set the preferred writing app, mirroring profile_mapbox_token_api's split."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method == 'GET':
        return JsonResponse({'preferred_source': profile.health_preferred_source})
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    profile.health_preferred_source = str(data.get('preferred_source') or '').strip()[:128]
    profile.save(update_fields=['health_preferred_source'])
    _bust_health_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'preferred_source': profile.health_preferred_source})


# ── Zepp (Amazfit) ───────────────────────────────────────────────────────────
# Zepp's official REST API is corporate-only ("data cooperation currently only
# supports corporate users, not individual users"), and Zepp's Health Connect
# integration is too patchy to rely on — so the only route to a user's own Zepp
# data is the endpoint the Zepp app itself uses, with an apptoken lifted from
# the app. Unofficial by necessity, so every failure is recorded and shown
# rather than left to look like an empty account. See tracker/zepp_tasks.py.

@login_required
@require_http_methods(["GET", "POST"])
def health_zepp_config_api(request):
    """Get/set Zepp sync config. Token masked on read, like the AI API key."""
    from . import zepp_tasks

    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        return JsonResponse({
            'enabled': profile.zepp_enabled,
            'token': _AI_KEY_MASK if profile.zepp_token else '',
            'user_id': profile.zepp_user_id,
            'host': profile.zepp_host or zepp_tasks.DEFAULT_HOST,
            'known_hosts': zepp_tasks.KNOWN_HOSTS,
            'configured': profile.zepp_configured,
            'last_sync': profile.zepp_last_sync.isoformat() if profile.zepp_last_sync else None,
            'last_error': profile.zepp_last_error,
            'running': zepp_tasks.is_running(request.user.id),
        })

    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)

    profile.zepp_enabled = bool(data.get('enabled'))
    profile.zepp_user_id = str(data.get('user_id') or '').strip()[:64]
    host = str(data.get('host') or '').strip()[:128]
    if host:
        try:
            validate_outbound_host(host, label='Zepp host')
        except OutboundURLError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    profile.zepp_host = host or zepp_tasks.DEFAULT_HOST

    # Only overwrite the stored token when the submitted value isn't the mask —
    # same convention as ai_api_key and the Turnstile secret.
    token = str(data.get('token') or '').strip()
    if token and token != _AI_KEY_MASK:
        profile.zepp_token = token[:255]
    elif not token:
        profile.zepp_token = ''

    # Settings that just changed are worth re-evaluating from scratch, so a
    # stale error doesn't linger next to a fixed config.
    profile.zepp_last_error = ''
    profile.save(update_fields=['zepp_enabled', 'zepp_user_id', 'zepp_host',
                                'zepp_token', 'zepp_last_error'])
    return JsonResponse({'status': 'ok', 'configured': profile.zepp_configured})


@login_required
@require_http_methods(["POST"])
def health_zepp_sync_api(request):
    """Kick a Zepp sync now. Returns immediately; poll the config endpoint."""
    from . import zepp_tasks

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.zepp_configured:
        return JsonResponse(
            {'error': 'Zepp is not configured — add a token and user id first.'}, status=400)

    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    days = data.get('days')

    started = zepp_tasks.start_sync(request.user, days=days)
    return JsonResponse({'status': 'ok', 'started': started,
                         'running': zepp_tasks.is_running(request.user.id)})


# ── Health file import ───────────────────────────────────────────────────────

_HEALTH_IMPORT_MAX_ROWS = 200000


@login_required
@require_http_methods(["POST"])
def health_import_api(request):
    """Import health data from an uploaded CSV.

    The robust counterpart to the Zepp cloud sync: it can't break when Zepp
    changes their API, and it needs no credentials. Column matching is
    deliberately tolerant — reusing _get_csv_field, the same broad-alias helper
    the location CSV import uses — because the exact headers differ between
    Zepp's GDPR export, the community export scripts, and whatever a user
    assembles by hand.

    Rows are keyed 'import:<kind>:<date>', so re-importing an overlapping export
    updates those days rather than duplicating them.
    """
    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file uploaded'}, status=400)
    err = _reject_oversize_upload(upload)
    if err:
        return err

    try:
        raw = upload.read()
        if raw[:2] == b'\x1f\x8b':
            raw = _gunzip_capped(raw, _HEALTH_IMPORT_INFLATE_MAX)
        text = raw.decode('utf-8-sig', errors='replace')
    except _InflatedTooLarge:
        return _too_large_once_inflated()
    except Exception as exc:
        return JsonResponse({'error': f'Could not read the file: {exc}'}, status=400)

    reader = csv.DictReader(io.StringIO(text))
    source = (request.POST.get('source') or 'import').strip()[:128] or 'import'

    rows = []
    skipped = 0
    for i, row in enumerate(reader):
        if i >= _HEALTH_IMPORT_MAX_ROWS:
            break
        if not isinstance(row, dict):
            continue
        date_raw = _get_csv_field(row, 'date', 'Date', 'date_time', 'day', 'time', 'timestamp')
        d = _parse_date_only(date_raw)
        if not d:
            skipped += 1
            continue

        start = datetime.combine(d, dt_time.min)
        end = datetime.combine(d, dt_time.max)
        if timezone.is_naive(start):
            start = aware_local(start)
        if timezone.is_naive(end):
            end = aware_local(end, end_of_day=True)

        day = d.strftime('%Y-%m-%d')
        found = False
        for kind, names in (
            ('steps', ('steps', 'step', 'total_steps', 'steps_count', 'stepCount')),
            ('distance', ('distance', 'distance_m', 'distance_meters', 'dis', 'meters')),
            ('calories_active', ('calories', 'calorie', 'cal', 'active_calories',
                                 'calories_burned', 'kcal')),
        ):
            value = _safe_float(_get_csv_field(row, *names))
            if value is None or value <= 0:
                continue
            rows.append(HealthSample(
                user=request.user, kind=kind, value=value,
                start_time=start, end_time=end,
                source=source, external_id=f'{source}:{kind}:{day}',
            ))
            found = True
        if not found:
            skipped += 1

    if not rows:
        return JsonResponse(
            {'error': 'No usable rows found. The file needs a date column plus at '
                      'least one of steps, distance or calories.',
             'skipped': skipped}, status=400)

    before = HealthSample.objects.filter(user=request.user).count()
    HealthSample.objects.bulk_create(rows, ignore_conflicts=True)
    created = max(0, HealthSample.objects.filter(user=request.user).count() - before)

    # An overlapping re-import should correct a day, not be silently dropped by
    # ignore_conflicts — same reasoning as the Zepp sync's update pass.
    existing = {s.external_id: s for s in HealthSample.objects.filter(
        user=request.user, external_id__in=[r.external_id for r in rows])}
    stale = []
    for r in rows:
        obj = existing.get(r.external_id)
        if obj is not None and obj.value != r.value:
            obj.value = r.value
            stale.append(obj)
    if stale:
        HealthSample.objects.bulk_update(stale, ['value'])

    _bust_health_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'created': created, 'updated': len(stale),
                         'rows': len(rows), 'skipped': skipped})


# ── Activity recording ───────────────────────────────────────────────────────
# Two sources feed one pipeline (tracker/activity_track.py):
#   * an ActivityTrack — the raw 1 Hz track the phone recorded privately and
#     uploaded in chunks at Stop. Authoritative once ``complete``.
#   * the history window — Location rows by (device, start_time, end_time), for
#     activities recorded before dedicated tracks existed, or whose track never
#     arrived. See the model docstring.
# Either way the points are cleaned, Kalman/RTS-smoothed, scored and simplified
# by the same code, so an old ride and a new one can't disagree about what
# "distance" means.

# After this long, stop re-checking whether late history points have landed
# (history fallback only — a dedicated track knows when it is complete). The
# phone uploads offline-first so points routinely arrive after the save, but
# not a day later.
_ACTIVITY_SETTLE_S = 24 * 3600
# History fixes are noisier than a recording (all-day tracking accepts up to
# 100 m), so the fallback cuts there.
_ACT_HISTORY_MAX_ACC_M = 50.0
# Upload limits for one chunk / one whole track. 12h at 1 Hz is 43,200 fixes.
_ACT_TRACK_CHUNK_MAX = 5000
_ACT_TRACK_MAX_POINTS = 60000
# One point per this many seconds is mirrored into Location history.
_ACT_MIRROR_EVERY_S = 5.0
_ACT_LIST_PAGE = 50
_ACT_CACHE_TTL = 300
# The list's map tiles: at most this many vertices per activity, and at most
# this much wall time per list request spent building ones not cached yet.
_ACT_THUMB_POINTS = 96
_ACT_THUMB_BUDGET_S = 2.5
# Edits: an activity's window may be at most this long (expanding pulls in
# ordinary history), with at most this many cuts or pauses.
_ACT_EDIT_MAX_S = 48 * 3600
_ACT_MAX_RANGES = 100


def _activity_thumbs(user_id, rows):
    """``({activity_id: [encoded polyline, ...] | None}, complete)`` for a list page.

    Content-addressed like the track response (stats stamp + point count), so
    a thumb is built once per version of the ride and never invalidated by
    hand. Building one means reading the smoothed track — cheap from an
    ActivityTrack's cache, a full pipeline run for the history fallback — so a
    cold page stops after _ACT_THUMB_BUDGET_S and reports ``complete=False``;
    the caller then skips caching the list so the next request carries on.
    Activities still waiting for their points get ``None`` (nothing to draw).
    """
    keys = {}
    for a in rows:
        if a.stats_computed_at is not None:
            stamp = int(a.stats_computed_at.timestamp() * 1000)
            keys[a.id] = f"act:thumb:v1:{user_id}:{a.id}:{stamp}:{a.stats_point_count}:{a.revision}"
    got = cache.get_many(list(keys.values())) if keys else {}
    out, fresh, complete = {}, {}, True
    t0 = time.monotonic()
    for a in rows:
        k = keys.get(a.id)
        if k is None:
            out[a.id] = None
        elif k in got:
            out[a.id] = got[k]
        elif time.monotonic() - t0 < _ACT_THUMB_BUDGET_S:
            try:
                out[a.id] = fresh[k] = activity_track.thumb_polylines(_activity_smoothed(a), _ACT_THUMB_POINTS)
            except Exception:
                # Not cached: a transient failure shouldn't blank the tile for a month.
                logger.exception('activity thumb failed for %s', a.id)
                out[a.id] = []
        else:
            out[a.id] = None
            complete = False
    if fresh:
        cache.set_many(fresh, 86400 * 30)
    return out, complete


def _activity_payload(act):
    """Serialize an Activity. Stats may be None — that means "not computed yet"."""
    track = getattr(act, '_track_cache', None)
    return {
        'id': act.id,
        'client_id': act.client_id,
        'kind': act.kind,
        'title': act.title,
        'notes': act.notes,
        'device_id': act.device.device_id if act.device_id else '',
        'start': act.start_time.isoformat(),
        'end': act.end_time.isoformat(),
        'elapsed_seconds': act.elapsed_seconds,
        'moving_seconds': act.moving_seconds,
        'distance_km': _jf(act.distance_km),
        'avg_speed_kmh': _jf(act.avg_speed_kmh),
        'max_speed_kmh': _jf(act.max_speed_kmh),
        'elevation_gain_m': _jf(act.elevation_gain_m),
        'elevation_loss_m': _jf(act.elevation_loss_m),
        'point_count': act.point_count,
        'source': 'track' if track is not None and track.complete else 'history',
        'computed_at': act.stats_computed_at.isoformat() if act.stats_computed_at else None,
        'created_at': act.created_at.isoformat(),
        # Edits: what was recorded, what was cut, where it was paused.
        'recorded_start': act.recorded_start.isoformat() if act.recorded_start else None,
        'recorded_end': act.recorded_end.isoformat() if act.recorded_end else None,
        'cuts': [{'start': _epoch_iso(a), 'end': _epoch_iso(b)} for a, b in _act_pairs(act.cuts)],
        'pauses': [{'start': _epoch_iso(a), 'end': _epoch_iso(b), 'keep': k}
                   for a, b, k in _act_pairs(act.pauses, keep=True)],
        'revision': act.revision,
    }


def _epoch_iso(t):
    return datetime.fromtimestamp(t, tz=dt_timezone.utc).isoformat()


def _activity_complete_track(act):
    """The activity's complete ActivityTrack, or None. Memoised on the instance."""
    if not hasattr(act, '_track_cache'):
        act._track_cache = ActivityTrack.objects.filter(activity=act).first()
    t = act._track_cache
    return t if t is not None and t.complete and t.raw_count else None


def _activity_point_count(act):
    """How many fixes are in the activity's history window right now.

    Must use filters byte-identical to Activity.locations, or comparing it
    against stats_point_count is meaningless and every read recomputes.
    """
    return Location.objects.filter(
        device=act.device,
        timestamp__gte=act.start_time,
        timestamp__lte=act.end_time,
    ).count()


def _act_epoch(dt):
    return dt.timestamp() if dt is not None else None


def _act_pairs(raw, keep=False):
    """Parse a stored ``cuts`` / ``pauses`` JSON list defensively."""
    out = []
    for item in raw or []:
        try:
            a, b = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if b > a:
            out.append((a, b, bool(item[2]) if len(item) > 2 else False) if keep else (a, b))
    return out


def _activity_plan(act):
    """activity_track.edit_plan for ``act``: where each stretch's points come from."""
    track = _activity_complete_track(act)
    recorded = None
    if track is not None:
        rs = _act_epoch(act.recorded_start) or _act_epoch(act.start_time)
        re_ = _act_epoch(act.recorded_end) or _act_epoch(act.end_time)
        recorded = (rs, re_)
    return activity_track.edit_plan(
        (_act_epoch(act.start_time), _act_epoch(act.end_time)),
        cuts=_act_pairs(act.cuts), recorded=recorded,
        pauses=_act_pairs(act.pauses, keep=True))


def _activity_history_qs(act, a, b):
    return Location.objects.filter(
        device=act.device,
        timestamp__gte=datetime.fromtimestamp(a, tz=dt_timezone.utc),
        timestamp__lte=datetime.fromtimestamp(b, tz=dt_timezone.utc),
    )


def _activity_history_points(act, intervals):
    """History fixes inside ``intervals`` (merged pairs), in pipeline input shape."""
    if not intervals:
        return []
    rows = _activity_history_qs(act, intervals[0][0], intervals[-1][1]).exclude(
        flag='suspect').order_by('timestamp', 'id').values_list(
        'timestamp', 'latitude', 'longitude', 'altitude', 'accuracy', 'speed')
    out = []
    for ts, lat, lon, alt, acc, sp in rows.iterator(chunk_size=5000):
        t = ts.timestamp()
        if activity_track.in_any(t, intervals):
            out.append((t, lat, lon, alt, acc, sp))
    return out


def _activity_source_count(act, plan):
    """The staleness key: how many source fixes the activity's stats were built on.

    A dedicated track's raw count never changes once complete; history that
    fills an expanded window or a kept pause can still be arriving (the phone
    uploads offline-first), so its COUNT is added. Without a track this is the
    original whole-window count, so unedited activities keep their old key.
    """
    track = _activity_complete_track(act)
    if track is None:
        return _activity_point_count(act)
    n = track.raw_count
    for a, b in plan['history']:
        n += _activity_history_qs(act, a, b).count()
    return n


def _activity_raw_points(act, recorded_only=False):
    """``(points, max_accuracy, breaks)`` in activity_track's input shape.

    An edited activity is assembled from data that is never rewritten: the
    recorded track inside the kept window, plus ordinary history wherever the
    window reaches past the recording or a pause was kept. ``recorded_only``
    leaves history out (the history mirror must never copy history back into
    history).
    """
    plan = _activity_plan(act)
    track = _activity_complete_track(act)
    if track is not None:
        rec = plan['recorded']
        pts = [(r[0] / 1000.0, r[1], r[2], r[3], r[4], r[5])
               for r in activity_track.unpack(track.raw)]
        pts = [p for p in pts if activity_track.in_any(p[0], rec)]
        if not recorded_only and plan['history']:
            pts.extend(_activity_history_points(act, plan['history']))
            pts.sort(key=lambda p: p[0])
        return pts, activity_track.MAX_ACCURACY_M, plan['breaks']
    return (_activity_history_points(act, plan['history']), _ACT_HISTORY_MAX_ACC_M,
            plan['breaks'])


def _activity_smoothed(act, refresh=False):
    """The smoothed track, from the ActivityTrack cache when it is current.

    ``refresh`` rebuilds it even so — after an edit, or when history filling
    part of the window has changed.
    """
    track = _activity_complete_track(act)
    if (not refresh and track is not None and track.smoothed
            and track.algo_version == activity_track.ALGO_VERSION):
        return activity_track.unpack(track.smoothed)
    pts, max_acc, breaks = _activity_raw_points(act)
    act._used_points = len(pts)
    sm = activity_track.round_smoothed(
        activity_track.process(pts, act.kind, max_acc, breaks=breaks))
    if track is not None:
        track.smoothed = activity_track.pack(sm)
        track.algo_version = activity_track.ALGO_VERSION
        track.save(update_fields=['smoothed', 'algo_version', 'updated_at'])
    return sm


def _compute_activity_stats(act, refresh=False):
    """Recompute an activity's cached stats through activity_track, and save them."""
    track = _activity_complete_track(act)
    plan = _activity_plan(act)
    sm = _activity_smoothed(act, refresh=refresh)
    st = activity_track.stats(sm, act.kind)

    act.distance_km = st['distance_m'] / 1000.0
    act.moving_seconds = int(st['moving_s'])
    # The window, less what was cut out and any pause whose path was dropped.
    act.elapsed_seconds = max(0, int(plan['active_s']))
    act.avg_speed_kmh = st['avg_speed_mps'] * 3.6 if st['avg_speed_mps'] is not None else None
    act.max_speed_kmh = st['max_speed_mps'] * 3.6 if st['max_speed_mps'] is not None else None
    act.elevation_gain_m = st['elevation_gain_m']
    act.elevation_loss_m = st['elevation_loss_m']
    used = getattr(act, '_used_points', None)
    if track is not None:
        act.point_count = used if used is not None else (act.point_count or track.raw_count)
    else:
        act.point_count = used if used is not None else _activity_point_count(act)
    # Staleness key (see _activity_source_count).
    act.stats_point_count = _activity_source_count(act, plan)
    act.stats_algo_version = activity_track.ALGO_VERSION
    act.stats_computed_at = timezone.now()
    act.save(update_fields=[
        'distance_km', 'moving_seconds', 'elapsed_seconds', 'avg_speed_kmh',
        'max_speed_kmh', 'elevation_gain_m', 'elevation_loss_m', 'point_count',
        'stats_point_count', 'stats_algo_version', 'stats_computed_at',
    ])
    return act


def _activity_stats(act, force=False):
    """Ensure ``act``'s cached stats are current, recomputing only when they aren't.

    Lazy rather than computed-on-save. A dedicated track is scored when its
    final chunk lands and only again if the algorithm changes, it is edited, or
    history filling part of its window (an expansion, a kept pause) changes
    within the settle window. The history fallback keeps the original staleness
    rule — the phone uploads offline-first, so a window can still be filling
    when it is first read, and stats_point_count against a live COUNT is what
    notices.
    """
    _activity_complete_track(act)  # memoises the track row, complete or not
    pending = act._track_cache is not None and not act._track_cache.complete
    if pending and not force:
        # The phone said a track follows and it hasn't finished arriving. Scoring
        # the history window now would publish a confident 0.00 km (all-day
        # tracking was paused during the ride); "not computed yet" is the truth.
        return act
    if (force or act.stats_computed_at is None
            or act.stats_algo_version != activity_track.ALGO_VERSION):
        return _compute_activity_stats(act, refresh=force)
    settled = act.stats_computed_at >= act.end_time + timedelta(seconds=_ACTIVITY_SETTLE_S)
    track = _activity_complete_track(act)
    if track is not None:
        plan = _activity_plan(act)
        if not plan['history']:
            if track.raw_count != act.stats_point_count:
                return _compute_activity_stats(act, refresh=True)
            return act
        if settled:
            return act
        if _activity_source_count(act, plan) != act.stats_point_count:
            return _compute_activity_stats(act, refresh=True)
        return act
    if settled:
        return act
    if _activity_point_count(act) != act.stats_point_count:
        return _compute_activity_stats(act)
    return act


def _mirror_activity_to_history(act, sm):
    """Write a thinned copy of the cleaned track into Location history.

    The phone suspends all-day tracking while it records, so without this the
    ride would be a hole on the normal map and in every history stat. Thinned
    to one point per _ACT_MIRROR_EVERY_S — dense enough to draw the ride
    faithfully, not so dense that one afternoon outweighs a month of ordinary
    tracking. Goes through editor_tasks._make_location so the PostGIS column is
    set (bulk_create bypasses Location.save()), and ignore_conflicts makes a
    re-run harmless.

    ``sm`` must be the *recording only* (_activity_recorded_smoothed): a kept
    pause is already history, and copying it back would duplicate it.
    """
    from .editor_tasks import _make_location
    rows = activity_track.history_rows(sm, _ACT_MIRROR_EVERY_S)
    objs = []
    for t, lat, lon, alt, spd, acc, _seg in rows:
        when = datetime.fromtimestamp(t, tz=dt_timezone.utc)
        objs.append(_make_location(
            act.device, lon, lat, when,
            altitude=alt, accuracy=acc, speed=round(spd, 2)))
    if objs:
        Location.objects.bulk_create(objs, ignore_conflicts=True, batch_size=1000)
        _bust_user_cache(act.user_id)
        ensure_auto_geocode(act.user_id)
    return len(objs)


def _activity_recorded_smoothed(act):
    """The recorded track alone, smoothed — what gets mirrored into history."""
    pts, max_acc, breaks = _activity_raw_points(act, recorded_only=True)
    return activity_track.process(pts, act.kind, max_acc, breaks=breaks)


@login_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
def activities_api(request):
    """GET: list the user's activities. POST: save one from the phone's envelope.

    @login_required is correct for the browser *and* the app:
    ApiKeyAuthMiddleware resolves request.user from an Authorization: Bearer
    header when no session is present, so save-on-stop survives session expiry.
    _require_json stands in for the missing CSRF token, exactly as the health
    ingest endpoints do.

    That stand-in guards the POST branch **only**. It is a CSRF substitute, and
    CSRF does not apply to a safe method — applying it to the GET as well 403'd
    the web list, since a plain browser fetch sends no Authorization, no
    Content-Type and (by roamlyFetch's own rule) no X-CSRFToken on a GET. The
    page then rendered `d.activities || []` and looked as though nothing the
    phone had recorded ever reached the server.
    """
    user = request.user

    if request.method == 'GET':
        key = f"act:list:{user.id}:{_activity_gen(user.id)}:{request.META.get('QUERY_STRING', '')}"
        cached = cache.get(key)
        if cached is not None:
            return JsonResponse(cached)

        try:
            limit = max(1, min(_ACT_LIST_PAGE, int(request.GET.get('limit', _ACT_LIST_PAGE))))
            offset = max(0, int(request.GET.get('offset', 0)))
        except (TypeError, ValueError):
            limit, offset = _ACT_LIST_PAGE, 0

        qs = Activity.objects.filter(user=user).select_related('device')
        kind = (request.GET.get('kind') or '').strip()
        if kind:
            qs = qs.filter(kind=kind)
        total = qs.count()
        rows = list(qs[offset:offset + limit])
        # Refresh only what is on this page, and only when actually stale — the
        # list is served from the cached columns, never from a per-row scan.
        for act in rows:
            _activity_stats(act)
        # Each row carries a tiny simplified polyline for its map tile, never
        # the full track.
        thumbs, thumbs_complete = _activity_thumbs(user.id, rows)
        acts = []
        for a in rows:
            d = _activity_payload(a)
            d['thumb'] = thumbs.get(a.id)
            acts.append(d)
        payload = {
            'activities': acts,
            'total': total,
            'offset': offset,
            'limit': limit,
            'has_more': offset + len(rows) < total,
        }
        if thumbs_complete:
            cache.set(key, payload, _ACT_CACHE_TTL)
        return JsonResponse(payload)

    err = _require_api_intent(request) or _require_json(request)
    if err:
        return err
    try:
        data = _json_object(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    client_id = str(data.get('client_id') or '').strip()[:64]
    device_id = str(data.get('device_id') or '').strip()[:100]
    start = _parse_timestamp(data.get('start'))
    end = _parse_timestamp(data.get('end'))
    if not client_id or not device_id or not start or not end:
        return JsonResponse(
            {'error': 'client_id, device_id, start and end are required'}, status=400)
    if end < start:
        return JsonResponse({'error': 'end precedes start'}, status=400)

    kind = str(data.get('kind') or 'other').strip().lower()
    if kind not in dict(ACTIVITY_KINDS):
        kind = 'other'

    # get_or_create the device the way push_location does: an activity can
    # legitimately be saved before its first point has landed.
    device, _ = Device.objects.get_or_create(user=user, device_id=device_id)

    has_track = bool(data.get('has_track'))
    act, created = Activity.objects.get_or_create(
        user=user, client_id=client_id,
        defaults={
            'device': device, 'kind': kind,
            'title': str(data.get('title') or '')[:200],
            'notes': str(data.get('notes') or ''),
            'start_time': start, 'end_time': end,
            # What the phone recorded; edits move start/end, never these.
            'recorded_start': start if has_track else None,
            'recorded_end': end if has_track else None,
            'pauses': _parse_activity_pauses(data.get('pauses'), start, end),
        },
    )
    # A phone that says a track follows: don't score the (empty) history window
    # now — the final chunk scores it. Older builds don't send the flag and get
    # the history fallback exactly as before.
    if has_track:
        ActivityTrack.objects.get_or_create(activity=act)
    else:
        _activity_stats(act, force=created)
    _bust_activity_cache(user.id)
    return JsonResponse({'status': 'ok', 'created': created,
                         'activity': _activity_payload(act)},
                        status=201 if created else 200)


def _parse_activity_pauses(raw, start, end):
    """The phone's ``pauses`` (``[{start, end, keep}]``, ISO times) as stored pairs.

    Clipped to the recording and merged; at most _ACT_MAX_RANGES of them. An
    unparseable entry is skipped rather than failing the save — the ride
    matters more than one pause.
    """
    lo, hi = start.timestamp(), end.timestamp()
    out = []
    for p in (raw if isinstance(raw, list) else [])[:_ACT_MAX_RANGES]:
        if not isinstance(p, dict):
            continue
        a, b = _parse_timestamp(p.get('start')), _parse_timestamp(p.get('end'))
        if not a or not b:
            continue
        a, b = max(lo, a.timestamp()), min(hi, b.timestamp())
        if b > a:
            out.append([round(a, 3), round(b, 3), bool(p.get('keep'))])
    out.sort()
    return out


def _clean_track_row(r):
    """One uploaded ``[t_ms, lat, lon, alt, acc, spd]`` row, or None if unusable."""
    if not isinstance(r, (list, tuple)) or len(r) < 3:
        return None
    try:
        t = int(r[0])
        lat = float(r[1])
        lon = float(r[2])
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or not math.isfinite(lat + lon):
        return None

    def opt(i):
        if len(r) <= i or r[i] is None:
            return None
        try:
            v = float(r[i])
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    return [t, round(lat, 7), round(lon, 7), opt(3), opt(4), opt(5)]


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def activity_track_upload_api(request):
    """Receive one chunk of a recorded track: ``{client_id, chunk, final, points}``.

    The phone posts the envelope first (with ``has_track``), then the raw track
    in order, in chunks of at most _ACT_TRACK_CHUNK_MAX rows. Chunks are
    idempotent by index — a retried chunk the server already holds is
    acknowledged without being stored twice, and a chunk from the future is
    refused with the index the server expects, so a lost request can never
    leave a silent hole in the middle of a ride. On the final chunk the track
    is scored and mirrored into history.

    The phone deletes its local copy only once a response says ``complete``.
    """
    err = _require_api_intent(request) or _require_json(request)
    if err:
        return err
    try:
        body = request.body
        if (request.META.get('HTTP_CONTENT_ENCODING') or '').lower() == 'gzip':
            body = _gunzip_capped(body, _ACT_TRACK_INFLATE_MAX)
        data = json.loads(body.decode('utf-8') or '{}')
    except _InflatedTooLarge:
        return _too_large_once_inflated()
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError, OSError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    client_id = str(data.get('client_id') or '').strip()[:64]
    try:
        chunk = int(data.get('chunk', 0))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'chunk must be an integer'}, status=400)
    points = data.get('points') or []
    if not client_id or not isinstance(points, list):
        return JsonResponse({'error': 'client_id and points are required'}, status=400)
    if len(points) > _ACT_TRACK_CHUNK_MAX:
        return JsonResponse({'error': f'at most {_ACT_TRACK_CHUNK_MAX} points per chunk'}, status=413)

    act = Activity.objects.filter(user=request.user, client_id=client_id).select_related('device').first()
    if act is None:
        # The envelope always goes first; a 404 tells the phone to re-send it.
        return JsonResponse({'error': 'Unknown activity'}, status=404)

    with transaction.atomic():
        track, _ = ActivityTrack.objects.select_for_update().get_or_create(activity=act)
        if track.complete or chunk < track.chunks_received:
            return JsonResponse({'status': 'ok', 'duplicate': True, 'total': track.raw_count,
                                 'next_chunk': track.chunks_received,
                                 'complete': track.complete})
        if chunk > track.chunks_received:
            return JsonResponse({'error': 'out of order', 'next_chunk': track.chunks_received},
                                status=409)
        rows = [r for r in (_clean_track_row(p) for p in points) if r is not None]
        skipped = len(points) - len(rows)
        if skipped:
            logger.warning('activity %s chunk %s: skipped %s unusable rows', act.id, chunk, skipped)
        existing = activity_track.unpack(track.raw)
        if len(existing) + len(rows) > _ACT_TRACK_MAX_POINTS:
            return JsonResponse({'error': 'track too long'}, status=413)
        existing.extend(rows)
        track.raw = activity_track.pack(existing)
        track.raw_count = len(existing)
        track.chunks_received = chunk + 1
        track.smoothed = None
        track.algo_version = 0
        final = bool(data.get('final'))
        if final:
            track.complete = True
        track.save()

    mirrored = 0
    if final:
        act._track_cache = track
        if track.raw_count:
            _activity_stats(act, force=True)
            if not track.mirrored:
                mirrored = _mirror_activity_to_history(act, _activity_recorded_smoothed(act))
                track.mirrored = True
                track.save(update_fields=['mirrored', 'updated_at'])
        else:
            # An empty recording: fall back to whatever history holds.
            _activity_stats(act, force=True)
        _bust_activity_cache(request.user.id)

    return JsonResponse({'status': 'ok', 'accepted': len(rows), 'skipped': skipped,
                         'total': track.raw_count, 'next_chunk': track.chunks_received,
                         'complete': track.complete, 'mirrored': mirrored})


def _get_activity(request, activity_id):
    """Fetch an owned activity, or None."""
    return Activity.objects.filter(
        pk=activity_id, user=request.user).select_related('device').first()


def _activity_health_payload(act, user):
    """Steps and calories for one activity, for the top of its page.

    Read back out of ``HealthSample`` for the activity's own window (one source
    per kind, edge records pro-rated: see ``_health_window_totals``). Calories are
    the phone's recorded active total (else its total) when there is one;
    otherwise ``calories_estimated_kcal`` is the MET estimate and the page labels
    it as an estimate. Either field is None when it does not apply.
    """
    totals = _health_window_totals(user, act.start_time, act.end_time,
                                   _health_preferred(user))
    recorded = totals.get('calories_active') or totals.get('calories_total')
    steps = totals.get('steps')
    duration_s = (act.moving_seconds or act.elapsed_seconds
                  or (act.end_time - act.start_time).total_seconds())
    bmr = _health_bmr(user)
    est = None
    if not recorded:
        est = health_calc.estimate_activity_kcal(
            act.kind, duration_s, bmr['weight_kg'], act.avg_speed_kmh)
    # What the body burned over the activity's own time: resting burn for that long
    # plus the active part, or the phone's recorded total when it has one (which
    # already includes resting burn and is never added to).
    burn = health_calc.estimate_daily_burn(
        bmr['kcal'], active_recorded_kcal=totals.get('calories_active'),
        total_recorded_kcal=totals.get('calories_total') if not totals.get('calories_active') else None,
        workouts_kcal=est, steps=steps, weight_kg=bmr['weight_kg'],
        day_fraction=min(float(duration_s or 0) / 86400.0, 1.0))
    return {
        'steps': int(round(steps)) if steps else None,
        'calories_kcal': round(recorded) if recorded else None,
        'calories_kind': ('active' if totals.get('calories_active') else 'total') if recorded else None,
        'calories_estimated_kcal': round(est) if est else None,
        'burn_kcal': burn['total_kcal'] or None,
        'burn_estimated': burn['estimated'],
    }


@login_required
@require_http_methods(["GET"])
def activity_detail_api(request, activity_id):
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    _activity_stats(act)
    # Content-addressed: the key changes exactly when the numbers behind it do,
    # so there is nothing to invalidate by hand.
    stamp = int(act.stats_computed_at.timestamp() * 1000) if act.stats_computed_at else 0
    # ``revision`` moves on every edit, including a rename, which the stats
    # stamp does not.
    key = f"act:detail:{request.user.id}:{act.id}:{stamp}:{act.kind}:{act.revision}"
    payload = cache.get(key)
    if payload is None:
        payload = {'activity': _activity_payload(act)}
        cache.set(key, payload, 86400)
    # Steps and calories are read fresh on every call, outside the cache above:
    # a phone can sync its health records long after the activity was saved.
    # Folded into ``activity`` (not a sibling key) so a page that already renders
    # ``d.activity`` gets steps and calories without a second request.
    # Photos too: adding one does not move the activity's revision.
    from .activity_photos import photos_payload
    return JsonResponse({'activity': {**payload['activity'],
                                      'health': _activity_health_payload(act, request.user),
                                      'photos': photos_payload(act)}})


def _activity_track_payload(act):
    """The drawn track of ``act``, cached. The public link (activity_share.py)
    reads it too, through its own list of fields."""
    _activity_stats(act)

    stamp = int(act.stats_computed_at.timestamp() * 1000) if act.stats_computed_at else 0
    # ``c2``: the payload gained ``chart``. ``c3``: segments are every smoothed
    # point, no longer Douglas-Peucker'd — older cached copies are thinned.
    key = f"act:track:c3:{act.user_id}:{act.id}:{stamp}:{act.stats_point_count}:{act.revision}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    sm = _activity_smoothed(act)
    payload = activity_track.display_payload(sm)
    payload['chart'] = activity_track.chart_series(sm, act.kind)
    payload['point_count'] = act.point_count
    payload['source'] = 'track' if _activity_complete_track(act) is not None else 'history'
    payload['start'] = [sm[0][2], sm[0][1]] if sm else None
    payload['end'] = [sm[-1][2], sm[-1][1]] if sm else None
    cache.set(key, payload, 86400)
    return payload


@login_required
@require_http_methods(["GET"])
def activity_track_api(request, activity_id):
    """The drawn track: cleaned and smoothed segments, every surviving point.

    Per-vertex speed (km/h), time (epoch s) and elevation ride alongside so the
    page can paint the speed gradient; ``chart`` is a separate even-in-time,
    bucketed series for the speed/elevation charts. No simplification: every
    fix that passed clean + the smoother's gate is drawn.
    """
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    return JsonResponse(_activity_track_payload(act))


@login_required
@require_http_methods(["GET"])
def activity_gpx_api(request, activity_id):
    """Download one activity as GPX 1.1 — smoothed by default, ``?raw=1`` for raw.

    Raw is the recorded fixes exactly as the phone kept them (a dedicated
    track), or the history window; smoothed is what the page draws, one
    ``<trkseg>`` per gap-split segment.
    """
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    raw = request.GET.get('raw') == '1'
    if raw:
        pts, _, breaks = _activity_raw_points(act)
        segs = [[(p[0], p[1], p[2], p[3]) for p in s]
                for s in activity_track.split_segments(sorted(pts, key=lambda p: p[0]),
                                                       breaks=breaks)]
    else:
        by_seg = {}
        for p in _activity_smoothed(act):
            by_seg.setdefault(p[6], []).append((p[0], p[1], p[2], p[3]))
        segs = list(by_seg.values())

    from xml.sax.saxutils import escape
    name = escape(act.title or f'{act.get_kind_display()} {act.start_time.date().isoformat()}')
    gpx_type = {'ride': 'cycling', 'run': 'running', 'walk': 'walking',
                'hike': 'hiking', 'row': 'rowing'}.get(act.kind, '')

    def gen():
        yield ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<gpx version="1.1" creator="Roamly" xmlns="http://www.topografix.com/GPX/1/1">\n'
               f'  <trk>\n    <name>{name}</name>\n')
        if gpx_type:
            yield f'    <type>{gpx_type}</type>\n'
        for seg in segs:
            buf = ['    <trkseg>\n']
            for t, lat, lon, alt in seg:
                buf.append(f'      <trkpt lat="{lat:.7f}" lon="{lon:.7f}">')
                if alt is not None:
                    buf.append(f'<ele>{alt:.1f}</ele>')
                when = datetime.fromtimestamp(t, tz=dt_timezone.utc)
                buf.append(f'<time>{when.strftime("%Y-%m-%dT%H:%M:%SZ")}</time></trkpt>\n')
                if len(buf) >= 4000:
                    yield ''.join(buf)
                    buf = []
            buf.append('    </trkseg>\n')
            yield ''.join(buf)
        yield '  </trk>\n</gpx>\n'

    fname = f'roamly_{act.kind}_{act.start_time.strftime("%Y%m%d_%H%M")}{"_raw" if raw else ""}.gpx'
    response = StreamingHttpResponse(gen(), content_type='application/gpx+xml')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    response['Cache-Control'] = 'no-store'
    return response


def _activity_snapshot(act):
    """The editable state of ``act`` plus the figures it produced, for a version."""
    return {
        'title': act.title,
        'notes': act.notes,
        'kind': act.kind,
        'start': act.start_time.isoformat(),
        'end': act.end_time.isoformat(),
        'cuts': [list(c) for c in _act_pairs(act.cuts)],
        'distance_km': _jf(act.distance_km),
        'moving_seconds': act.moving_seconds,
        'elapsed_seconds': act.elapsed_seconds,
    }


def _save_activity_version(act, reason, snapshot):
    """Keep ``snapshot`` (``act`` as it was before a change) as its next version."""
    last = act.versions.order_by('-number').values_list('number', flat=True).first() or 0
    return ActivityVersion.objects.create(
        activity=act, number=last + 1, reason=reason, snapshot=snapshot)


def _parse_activity_cuts(raw, start, end):
    """``[{start, end}]`` (ISO) -> merged ``[[a, b], ...]`` clipped to the window, or None if malformed."""
    if not isinstance(raw, list) or len(raw) > _ACT_MAX_RANGES:
        return None
    pairs = []
    for c in raw:
        if not isinstance(c, dict):
            return None
        a, b = _parse_timestamp(c.get('start')), _parse_timestamp(c.get('end'))
        if not a or not b:
            return None
        pairs.append((a.timestamp(), b.timestamp()))
    clipped = activity_track.intersect_intervals(pairs, [(start.timestamp(), end.timestamp())])
    return [[round(a, 3), round(b, 3)] for a, b in clipped]


def _apply_activity_edit(act, data):
    """Apply editable fields from ``data`` to ``act`` (unsaved).

    Returns ``(changed_fields, error)``. Start and end may move anywhere — inside
    the recording to crop it, past it to take in ordinary history — as long as
    the window stays positive and under _ACT_EDIT_MAX_S.
    """
    changed = []
    if 'title' in data:
        title = str(data.get('title') or '')[:200]
        if title != act.title:
            act.title = title
            changed.append('title')
    if 'notes' in data:
        notes = str(data.get('notes') or '')
        if notes != act.notes:
            act.notes = notes
            changed.append('notes')
    if 'kind' in data:
        kind = str(data.get('kind') or '').strip().lower()
        if kind not in dict(ACTIVITY_KINDS):
            return [], 'Unknown kind'
        if kind != act.kind:
            act.kind = kind
            changed.append('kind')
    start, end = act.start_time, act.end_time
    # A time within a second of the stored one is the same time: the web
    # editor shows whole seconds, so echoing the field back used to crop the
    # sub-second part off (and re-score) on every save.
    if 'start' in data:
        start = _parse_timestamp(data.get('start'))
        if not start:
            return [], 'Invalid start'
        if abs((start - act.start_time).total_seconds()) < 1:
            start = act.start_time
    if 'end' in data:
        end = _parse_timestamp(data.get('end'))
        if not end:
            return [], 'Invalid end'
        if abs((end - act.end_time).total_seconds()) < 1:
            end = act.end_time
    if (start, end) != (act.start_time, act.end_time):
        # Only a moved window is validated: a title edit must not fail on an
        # activity that was recorded longer than the edit limit.
        if end <= start:
            return [], 'The end must be after the start'
        limit = _ACT_EDIT_MAX_S
        if act.recorded_start and act.recorded_end:
            limit = max(limit, (act.recorded_end - act.recorded_start).total_seconds())
        if (end - start).total_seconds() > limit:
            return [], f'An activity can be at most {int(limit) // 3600} hours long'
    if start != act.start_time:
        act.start_time = start
        changed.append('start_time')
    if end != act.end_time:
        act.end_time = end
        changed.append('end_time')
    if 'cuts' in data:
        cuts = _parse_activity_cuts(data.get('cuts'), start, end)
        if cuts is None:
            return [], 'Invalid cuts'
    else:
        # A crop can leave old cuts hanging outside the window; trim them to it.
        cuts = [[round(a, 3), round(b, 3)] for a, b in activity_track.intersect_intervals(
            _act_pairs(act.cuts), [(start.timestamp(), end.timestamp())])]
    if cuts != [list(c) for c in _act_pairs(act.cuts)]:
        act.cuts = cuts
        changed.append('cuts')
    return changed, None


def _rescore_after_edit(act, fields):
    """Save an edited activity, re-smooth and re-score it if its track changed."""
    act.revision += 1
    act.save(update_fields=list(fields) + ['revision'])
    if set(fields) & {'kind', 'start_time', 'end_time', 'cuts'}:
        # The sport sets the speed ceiling, smoothing strength and pause
        # threshold; the window and cuts decide which points are in. Either
        # way the smoothed cache is wrong now.
        ActivityTrack.objects.filter(activity=act).update(algo_version=0)
        if hasattr(act, '_track_cache'):
            del act._track_cache
        _activity_complete_track(act)
        pending = act._track_cache is not None and not act._track_cache.complete
        if not pending:
            _activity_stats(act, force=True)
    # Busted again after the commit: a read between this bust and the commit
    # still sees the pre-edit rows and would cache them under the fresh
    # generation, where they stayed until the next edit.
    user_id = act.user_id
    _bust_activity_cache(user_id)
    transaction.on_commit(lambda: _bust_activity_cache(user_id))


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def activity_update_api(request, activity_id):
    """Edit an activity: title, notes, kind, start/end (crop or expand) and cuts.

    Every change keeps the previous state as an ActivityVersion first, and any
    change to which points are in re-smooths and re-scores it. The recording
    and history are never touched, so every version stays reproducible.
    """
    err = _require_api_intent(request) or _require_json(request)
    if err:
        return err
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    with transaction.atomic():
        act = Activity.objects.select_for_update().select_related('device').get(pk=act.pk)
        before = _activity_snapshot(act)
        changed, problem = _apply_activity_edit(act, data)
        if problem:
            return JsonResponse({'error': problem}, status=400)
        if changed:
            _save_activity_version(act, 'edit', before)
            _rescore_after_edit(act, changed)
    return JsonResponse({'status': 'ok', 'changed': bool(changed), 'activity': _activity_payload(act)})


@login_required
@require_http_methods(["GET"])
def activity_versions_api(request, activity_id):
    """Earlier versions of an edited activity, newest first."""
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    # The snapshot first: it can come from a restored backup, and must not
    # be able to replace the id the restore button posts back.
    return JsonResponse({'versions': [
        {**(v.snapshot if isinstance(v.snapshot, dict) else {}),
         'id': v.id, 'number': v.number, 'reason': v.reason,
         'created_at': v.created_at.isoformat()}
        for v in act.versions.all()[:200]
    ], 'revision': act.revision})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def activity_version_restore_api(request, activity_id, version_id):
    """Put an earlier version back. The current state is kept as a version first."""
    err = _require_api_intent(request)
    if err:
        return err
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    ver = ActivityVersion.objects.filter(pk=version_id, activity=act).first()
    if ver is None:
        return JsonResponse({'error': 'Not found'}, status=404)
    snap = ver.snapshot or {}
    data = {k: snap[k] for k in ('title', 'notes', 'kind', 'start', 'end') if k in snap}
    data['cuts'] = [{'start': _epoch_iso(a), 'end': _epoch_iso(b)} for a, b in _act_pairs(snap.get('cuts'))]
    with transaction.atomic():
        act = Activity.objects.select_for_update().select_related('device').get(pk=act.pk)
        before = _activity_snapshot(act)
        changed, problem = _apply_activity_edit(act, data)
        if problem:
            return JsonResponse({'error': problem}, status=400)
        if changed:
            _save_activity_version(act, 'restore', before)
            _rescore_after_edit(act, changed)
    return JsonResponse({'status': 'ok', 'activity': _activity_payload(act)})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def activity_delete_api(request, activity_id):
    """Delete the activity and its dedicated track — never history fixes.

    The thinned copy mirrored into Location stays, as do any history points in
    the window: discarding a ride you didn't mean to record should not punch a
    hole in your location history.
    """
    err = _require_api_intent(request)
    if err:
        return err
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    from .activity_photos import delete_photo_files
    photos = list(act.photos.all())
    act.delete()
    for p in photos:
        delete_photo_files(p)
    _bust_activity_cache(request.user.id)
    return JsonResponse({'status': 'ok'})


@login_required
@require_http_methods(["POST"])
def activity_recompute_api(request, activity_id):
    """Force a stats recompute, bypassing the settle window."""
    act = _get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    ActivityTrack.objects.filter(activity=act).update(algo_version=0)
    _activity_stats(act, force=True)
    _bust_activity_cache(request.user.id)
    return JsonResponse({'status': 'ok', 'activity': _activity_payload(act)})


@login_required
def activities_view(request):
    # The basemap list lets the tiles' mini-maps use the same background the
    # user picked on /map/ (roamly_map_tile_style).
    return render(request, layout_templates(request, 'activities'), {'basemaps': _user_basemaps(request)})


@login_required
def activity_detail_view(request, activity_id):
    act = _get_activity(request, activity_id)
    if not act:
        return redirect('tracker:activities')
    return render(request, layout_templates(request, 'activity_detail'), {'activity_id': act.id, 'basemaps': _user_basemaps(request)})


# ---------------------------------------------------------------------------
# Family Circle (mutual location sharing + place enter/exit alerts)
# ---------------------------------------------------------------------------
# See tracker/family_tasks.py for geofence detection and
# tracker/push_tasks.py for delivery. Invite-by-link only — deliberately no
# add-by-username endpoint, since that unilateral-add shape is exactly what
# produced AdventureMember's migration-0082 unbounded-disclosure bug, and
# this feature has no reason to reintroduce it.

def _ensure_family_invite_token(circle):
    if not circle.invite_token:
        import secrets as _secrets
        circle.invite_token = _secrets.token_urlsafe(18)[:32]
        circle.save(update_fields=['invite_token'])
    return circle.invite_token


def _get_family_membership(circle_id, user, require_accepted=True):
    """The caller's own membership row for a circle, or Http404."""
    from django.http import Http404
    from .models import FamilyMembership
    qs = FamilyMembership.objects.select_related('circle').filter(circle_id=circle_id, user=user)
    if require_accepted:
        qs = qs.filter(accepted_at__isnull=False)
    membership = qs.first()
    if not membership:
        raise Http404
    return membership


def _get_family_place_for_user(place_id, user):
    """A FamilyPlace, scoped to a circle the caller is an accepted member of."""
    from .models import FamilyPlace
    place = get_object_or_404(FamilyPlace, id=place_id)
    _get_family_membership(place.circle_id, user)  # raises Http404 if not a member
    return place


def _serialize_family_circle(circle, viewer):
    from .models import FamilyMembership
    members = [{
        'user_id': m.user_id,
        'username': m.user.username,
        'display_name': m.user.first_name or m.user.username,
        'role': m.role,
        'accepted': m.is_accepted,
        'share_location': m.share_location,
        'is_you': m.user_id == viewer.id,
    } for m in FamilyMembership.objects.filter(circle=circle).select_related('user')]
    return {
        'id': circle.id,
        'name': circle.name,
        'creator_id': circle.creator_id,
        'created_at': circle.created_at.isoformat(),
        'members': members,
    }


def _serialize_family_place(place):
    return {
        'id': place.id,
        'circle_id': place.circle_id,
        'name': place.name,
        'lat': place.latitude,
        'lng': place.longitude,
        'radius_m': place.radius_m,
        'color': place.color,
        'notes': place.notes,
        'creator_id': place.creator_id,
    }


@login_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
def family_circles_api(request):
    """List the caller's circles (accepted + pending) or create a new one."""
    from .models import FamilyCircle, FamilyMembership

    if request.method == "POST":
        err = _require_api_intent(request)
        if err:
            return err
        try:
            data = _json_object(request.body or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name required'}, status=400)
        circle = FamilyCircle.objects.create(name=name[:200], creator=request.user)
        FamilyMembership.objects.create(
            circle=circle, user=request.user, role='creator',
            accepted_at=timezone.now(), share_location=True,
        )
        return JsonResponse(_serialize_family_circle(circle, request.user))

    memberships = (FamilyMembership.objects.filter(user=request.user)
                   .select_related('circle').order_by('circle__name'))
    circles = []
    for m in memberships:
        item = _serialize_family_circle(m.circle, request.user)
        item['accepted'] = m.is_accepted
        circles.append(item)
    return JsonResponse({'circles': circles})


@login_required
def family_circle_detail_api(request, circle_id):
    from .models import FamilyPlace
    membership = _get_family_membership(circle_id, request.user, require_accepted=False)
    circle = membership.circle
    payload = _serialize_family_circle(circle, request.user)
    payload['places'] = [_serialize_family_place(p) for p in FamilyPlace.objects.filter(circle=circle)]
    return JsonResponse(payload)


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_circle_rename_api(request, circle_id):
    err = _require_api_intent(request)
    if err:
        return err
    membership = _get_family_membership(circle_id, request.user)
    if membership.role != 'creator':
        return JsonResponse({'error': 'Only the circle creator can rename it'}, status=403)
    try:
        data = _json_object(request.body or '{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    name = (data.get('name') or '').strip()
    if not name:
        return JsonResponse({'error': 'name required'}, status=400)
    membership.circle.name = name[:200]
    membership.circle.save(update_fields=['name'])
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_circle_delete_api(request, circle_id):
    err = _require_api_intent(request)
    if err:
        return err
    membership = _get_family_membership(circle_id, request.user)
    if membership.role != 'creator':
        return JsonResponse({'error': 'Only the circle creator can delete it'}, status=403)
    membership.circle.delete()
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_circle_invite_api(request, circle_id):
    """Create (or rotate) the invite link. Any accepted member may share it."""
    err = _require_api_intent(request)
    if err:
        return err
    membership = _get_family_membership(circle_id, request.user)
    circle = membership.circle
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    if data.get('rotate'):
        import secrets as _secrets
        circle.invite_token = _secrets.token_urlsafe(18)[:32]
        circle.save(update_fields=['invite_token'])
    else:
        _ensure_family_invite_token(circle)
    url = request.build_absolute_uri(f"/family/join/{circle.invite_token}/")
    return JsonResponse({'status': 'ok', 'invite_token': circle.invite_token, 'invite_url': url})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_circle_leave_api(request, circle_id):
    from .models import FamilyMemberPlaceState, FamilyPlace, FamilyPlaceAlert
    err = _require_api_intent(request)
    if err:
        return err
    membership = _get_family_membership(circle_id, request.user, require_accepted=False)
    # Not FK-cascadable from the membership row: alerts/state key off
    # place+user, not circle+user directly.
    place_ids = FamilyPlace.objects.filter(circle_id=circle_id).values_list('id', flat=True)
    FamilyPlaceAlert.objects.filter(place_id__in=place_ids, user=request.user).delete()
    FamilyMemberPlaceState.objects.filter(place_id__in=place_ids, user=request.user).delete()
    membership.delete()
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_circle_remove_member_api(request, circle_id, user_id):
    from .models import FamilyMembership, FamilyMemberPlaceState, FamilyPlace, FamilyPlaceAlert
    err = _require_api_intent(request)
    if err:
        return err
    membership = _get_family_membership(circle_id, request.user)
    if membership.role != 'creator':
        return JsonResponse({'error': 'Only the circle creator can remove a member'}, status=403)
    if int(user_id) == request.user.id:
        return JsonResponse({'error': 'Use leave instead'}, status=400)
    target = get_object_or_404(FamilyMembership, circle_id=circle_id, user_id=user_id)
    place_ids = FamilyPlace.objects.filter(circle_id=circle_id).values_list('id', flat=True)
    FamilyPlaceAlert.objects.filter(place_id__in=place_ids, user_id=user_id).delete()
    FamilyMemberPlaceState.objects.filter(place_id__in=place_ids, user_id=user_id).delete()
    target.delete()
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_share_api(request):
    """The caller's own share_location toggle for one circle. Autosave."""
    err = _require_api_intent(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
        circle_id = int(data['circle_id'])
    except (ValueError, TypeError, KeyError):
        return JsonResponse({'error': 'circle_id required'}, status=400)
    membership = _get_family_membership(circle_id, request.user)
    membership.share_location = bool(data.get('share_location'))
    membership.save(update_fields=['share_location'])
    return JsonResponse({'status': 'ok', 'share_location': membership.share_location})


def family_join_view(request, token):
    """Open-join landing for a Family Circle invite link."""
    from .models import FamilyCircle, FamilyMembership
    circle = FamilyCircle.objects.filter(invite_token=token).first()
    if not circle:
        return render(request, 'tracker/family_join.html', {'invalid': True}, status=404)
    if request.user.is_authenticated:
        member = FamilyMembership.objects.filter(circle=circle, user=request.user).first()
        if member and member.is_accepted:
            return redirect(reverse('tracker:settings'))
        # Joining decides whether this account's live location becomes
        # visible to every other circle member, so — same reasoning as
        # trip_join_view — it needs a POST from a page that says so, not a
        # bare link visit a prefetcher or a lured click could trigger.
        if request.method == 'POST':
            member, _ = FamilyMembership.objects.get_or_create(
                circle=circle, user=request.user, defaults={'role': 'member'},
            )
            member.accepted_at = timezone.now()
            member.share_location = str(request.POST.get('share_location', '')).lower() in ('1', 'true', 'on')
            member.save(update_fields=['accepted_at', 'share_location'])
            _log_action(request, 'family_join',
                        description=f"circle={circle.id} share_location={member.share_location}")
            return redirect(reverse('tracker:settings') + '?flash=joined')
        return render(request, 'tracker/family_join.html', {
            'circle': circle, 'confirm': True, 'next': f"/family/join/{token}/",
        })
    # Anonymous: show a small landing with login/signup carrying ?next back here.
    return render(request, 'tracker/family_join.html', {
        'circle': circle, 'next': f"/family/join/{token}/",
    })


@login_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
def family_places_api(request, circle_id):
    """List a circle's shared places, or create one. Self-serve — any
    accepted member may create, not just the circle's creator."""
    from .models import FamilyPlace
    membership = _get_family_membership(circle_id, request.user)
    if request.method == "POST":
        err = _require_api_intent(request)
        if err:
            return err
        try:
            data = _json_object(request.body or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name required'}, status=400)
        try:
            lat, lng = _lat_lng(data['lat'], data['lng'])
            radius_m = float(data.get('radius_m', 150))
        except (KeyError, ValueError, TypeError):
            return JsonResponse({'error': 'lat, lng required'}, status=400)
        radius_m = max(10.0, min(radius_m, 50000.0))
        count = FamilyPlace.objects.filter(circle=membership.circle).count()
        place = FamilyPlace.objects.create(
            circle=membership.circle, creator=request.user, name=name[:200],
            latitude=lat, longitude=lng, radius_m=radius_m,
            color=_PLACE_COLORS[count % len(_PLACE_COLORS)],
            notes=(data.get('notes') or '')[:2000],
        )
        return JsonResponse(_serialize_family_place(place))

    places = FamilyPlace.objects.filter(circle=membership.circle)
    return JsonResponse({'places': [_serialize_family_place(p) for p in places]})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_place_update_api(request, place_id):
    err = _require_api_intent(request)
    if err:
        return err
    place = _get_family_place_for_user(place_id, request.user)
    try:
        data = _json_object(request.body or '{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    fields = []
    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': 'name required'}, status=400)
        place.name = name[:200]
        fields.append('name')
    if 'lat' in data and 'lng' in data:
        try:
            place.latitude, place.longitude = _lat_lng(data['lat'], data['lng'])
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid lat/lng'}, status=400)
        fields += ['latitude', 'longitude']
    if 'radius_m' in data:
        try:
            place.radius_m = max(10.0, min(float(data['radius_m']), 50000.0))
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid radius_m'}, status=400)
        fields.append('radius_m')
    if 'notes' in data:
        place.notes = (data.get('notes') or '')[:2000]
        fields.append('notes')
    if fields:
        place.save(update_fields=fields)
        if 'latitude' in fields or 'radius_m' in fields:
            # A moved/resized place invalidates what "inside" meant for it —
            # reseed silently on each member's next check rather than firing
            # a fake transition off the edit itself.
            from .models import FamilyMemberPlaceState
            FamilyMemberPlaceState.objects.filter(place=place).delete()
    return JsonResponse(_serialize_family_place(place))


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_place_delete_api(request, place_id):
    err = _require_api_intent(request)
    if err:
        return err
    place = _get_family_place_for_user(place_id, request.user)
    place.delete()
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["GET", "POST"])
def family_place_alerts_api(request, place_id):
    """The caller's own enter/exit subscription for one place.

    Opt-out, not opt-in — see family_tasks._notify. GET reports the
    effective settings (model defaults when no row exists yet), so the UI
    can show "on" without the member having had to visit this screen first.
    """
    from .models import FamilyPlaceAlert
    place = _get_family_place_for_user(place_id, request.user)
    if request.method == "POST":
        err = _require_api_intent(request)
        if err:
            return err
        try:
            data = _json_object(request.body or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        alert, _ = FamilyPlaceAlert.objects.get_or_create(place=place, user=request.user)
        if 'on_enter' in data:
            alert.on_enter = bool(data['on_enter'])
        if 'on_exit' in data:
            alert.on_exit = bool(data['on_exit'])
        alert.save(update_fields=['on_enter', 'on_exit'])
        return JsonResponse({'on_enter': alert.on_enter, 'on_exit': alert.on_exit})

    alert = FamilyPlaceAlert.objects.filter(place=place, user=request.user).first()
    return JsonResponse({
        'on_enter': alert.on_enter if alert else True,
        'on_exit': alert.on_exit if alert else True,
    })


@login_required
def family_locations_api(request, circle_id):
    """Latest fix (+ a short recent trail) per accepted, sharing member of
    one circle. A new query path, not a parameter on /api/track/ — that
    endpoint is scoped to device__user=request.user, a fundamentally
    different authorization axis than circle membership."""
    from .models import FamilyMembership

    _get_family_membership(circle_id, request.user, require_accepted=False)

    since = timezone.now() - timedelta(minutes=30)
    members = []
    for m in (FamilyMembership.objects
              .filter(circle_id=circle_id, accepted_at__isnull=False, share_location=True)
              .select_related('user')):
        latest = (Location.objects.filter(device__user=m.user)
                  .order_by('-timestamp')
                  .values('latitude', 'longitude', 'timestamp', 'battery', 'speed')
                  .first())
        trail = list(
            Location.objects.filter(device__user=m.user, timestamp__gte=since)
            .order_by('timestamp').values_list('longitude', 'latitude')
        ) if latest else []
        members.append({
            'user_id': m.user_id,
            'username': m.user.username,
            'display_name': m.user.first_name or m.user.username,
            'is_you': m.user_id == request.user.id,
            'latest': {
                'lat': latest['latitude'], 'lng': latest['longitude'],
                'timestamp': latest['timestamp'].isoformat(),
                'battery': latest['battery'], 'speed': latest['speed'],
            } if latest else None,
            'trail': trail,
        })
    return JsonResponse({'circle_id': int(circle_id), 'members': members})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_push_token_register_api(request):
    """Idempotent register — the app calls this on every launch and on
    onNewToken(), same shape as app_api_key's idempotent mint."""
    from .models import FamilyPushToken
    err = _require_api_intent(request)
    if err:
        return err
    try:
        data = _json_object(request.body or '{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    token = (data.get('token') or '').strip()
    if not token:
        return JsonResponse({'error': 'token required'}, status=400)
    device_label = (data.get('device_label') or '')[:100]
    # An FCM token is globally unique — if it was previously registered to a
    # different account (a shared/reset device), reassign it rather than
    # leaving two rows racing to own the same registration. Likewise replace
    # any older token already on file for this same device label.
    FamilyPushToken.objects.filter(token=token).exclude(user=request.user).delete()
    FamilyPushToken.objects.filter(user=request.user, device_label=device_label).exclude(token=token).delete()
    FamilyPushToken.objects.update_or_create(
        user=request.user, token=token, defaults={'device_label': device_label, 'last_error': ''},
    )
    return JsonResponse({'status': 'ok'})


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def family_push_token_unregister_api(request):
    from .models import FamilyPushToken
    err = _require_api_intent(request)
    if err:
        return err
    try:
        data = json.loads(request.body or '{}')
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected a JSON object.'}, status=400)
    token = (data.get('token') or '').strip()
    if token:
        FamilyPushToken.objects.filter(user=request.user, token=token).delete()
    return JsonResponse({'status': 'ok'})


# ═════════════════════════════════════════════════════════════════════════════
# Cell coverage
#
# Which towers the phone camps on, per SIM. The phone does the hard part — a
# 60s scan floor plus a per-cell change/move/heartbeat gate (see
# tracking/CellScanner.kt) — so what arrives here is already ~12x smaller than
# a raw scan would be. The server's job is to store it and to answer two
# questions the raw rows cannot: where is each tower, and how good was the
# signal where I stood.
# ═════════════════════════════════════════════════════════════════════════════

_CELL_MAX_SAMPLES = 500        # per push
_CELL_MAX_POINTS = 50_000      # returned by the dense sample read, strided beyond
_CELL_CACHE_TTL = 3600
_CELL_RAT_SET = {c[0] for c in CELL_RATS}
_CELL_ROLE_SET = {c[0] for c in CELL_ROLES}


def _cell_range_filter(request, qs):
    """Apply track_api's date-range params to a CellSample queryset.

    Mirrors track_api rather than sharing a helper with it, because that one is
    inlined and reaches for Location-specific fields; the parsing rules (and
    aware_local's DST handling of a local midnight) are what matter here.
    """
    if request.GET.get('all'):
        return qs
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    start_date, end_date = _checked_range(start_date, end_date)
    if start_date and end_date:
        try:
            start = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end_dt = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)
            if timezone.is_naive(start):
                start = aware_local(start)
            if timezone.is_naive(end_dt):
                end_dt = aware_local(end_dt, end_of_day=True)
            return qs.filter(timestamp__gte=start, timestamp__lte=end_dt)
        except (ValueError, TypeError):
            return qs
    hours = _hours_param(request.GET.get('hours', '24'))
    return qs.filter(timestamp__gte=timezone.now() - timedelta(hours=hours))


@login_required
@csrf_exempt
@require_http_methods(["POST"])
def cell_samples_push(request):
    """Ingest a batch of cell-tower observations from the Android app.

    Body: {"samples": [{client_id, timestamp, latitude, longitude, rat, role,
                        sim_slot, carrier, mcc, mnc, tac, cid, pci, earfcn,
                        band, dbm, asu, level, rsrq, accuracy, device_id}, ...]}

    @login_required alone is correct for both the browser and the app:
    ApiKeyAuthMiddleware already resolves request.user from an
    "Authorization: Bearer <key>" header. Deliberately NOT get_api_key_user —
    that dance exists for push_location because GPSLogger and OwnTracks put the
    key in a query param or JSON body, which does not apply here.

    Note there is no geometry column on CellSample, so the manual
    Point(lng, lat, srid=4326) assignment that push_location_batch needs before
    its bulk_create does NOT apply here — do not add it by pattern-matching.
    """
    err = _require_api_intent(request)
    if err:
        return err
    err = _require_json(request)
    if err:
        return err
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Expected an object'}, status=400)

    samples = data.get('samples') or []
    if not isinstance(samples, list):
        return JsonResponse({'error': 'samples must be a list'}, status=400)
    if len(samples) > _CELL_MAX_SAMPLES:
        return JsonResponse(
            {'error': f'Batch too large (max {_CELL_MAX_SAMPLES})'}, status=400)

    def _int(value, lo=None, hi=None):
        """Coerce to int, or None. Also rejects the CellInfo.UNAVAILABLE
        sentinel (Integer.MAX_VALUE) should one slip past the phone — it would
        otherwise land in the column looking like real data."""
        if value is None:
            return None
        try:
            n = int(value)
        except (TypeError, ValueError):
            return None
        if n in (2147483647, 9223372036854775807):
            return None
        if lo is not None and n < lo:
            return None
        if hi is not None and n > hi:
            return None
        return n

    user = request.user
    submitted = len(samples)
    to_create = []
    # Why rows were dropped, so a phone uploading thousands into a server that
    # stores hundreds is diagnosable from one log line instead of guesswork.
    skips = Counter()

    for row in samples:
        if not isinstance(row, dict):
            skips['not-an-object'] += 1
            continue
        client_id = str(row.get('client_id') or '').strip()[:32]
        rat = str(row.get('rat') or '').strip()
        role = str(row.get('role') or '').strip()
        if not client_id:
            skips['no-client-id'] += 1
            continue
        if rat not in _CELL_RAT_SET:
            skips[f'bad-rat:{rat[:12]}'] += 1
            continue
        if role not in _CELL_ROLE_SET:
            skips[f'bad-role:{role[:12]}'] += 1
            continue
        ts = _parse_timestamp(row.get('timestamp'))
        if not ts:
            skips['bad-timestamp'] += 1
            continue
        try:
            lat = float(row.get('latitude'))
            lng = float(row.get('longitude'))
        except (TypeError, ValueError):
            skips['bad-latlng'] += 1
            continue
        if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
            skips['latlng-out-of-range'] += 1
            continue
        try:
            accuracy = float(row.get('accuracy')) if row.get('accuracy') is not None else None
        except (TypeError, ValueError):
            accuracy = None
        to_create.append(CellSample(
            user=user,
            device_id=str(row.get('device_id') or '')[:100],
            client_id=client_id,
            timestamp=ts,
            latitude=lat, longitude=lng, accuracy=accuracy,
            rat=rat, role=role,
            sim_slot=_int(row.get('sim_slot'), -1, 31) if row.get('sim_slot') is not None else -1,
            carrier=str(row.get('carrier') or '')[:64],
            mcc=str(row.get('mcc') or '')[:3],
            mnc=str(row.get('mnc') or '')[:3],
            tac=_int(row.get('tac')),
            cid=_int(row.get('cid')),
            pci=_int(row.get('pci')),
            earfcn=_int(row.get('earfcn')),
            band=_int(row.get('band'), 1, 512),
            dbm=_int(row.get('dbm'), -200, 0),
            asu=_int(row.get('asu'), 0, 255),
            level=_int(row.get('level'), 0, 4),
            rsrq=_int(row.get('rsrq'), -50, 50),
        ))

    before = CellSample.objects.filter(user=user).count() if to_create else 0
    wholesale_failure = False
    if to_create:
        try:
            CellSample.objects.bulk_create(to_create, ignore_conflicts=True)
        except Exception as e:
            # The fallback used to swallow every per-row failure and still
            # answer 200, so a systematic problem (one NOT NULL column, one bad
            # coercion) made the phone mark the batch synced and delete it. Now
            # it is counted, logged, and — if nothing at all landed — reported
            # as a server error so the phone retries instead of discarding.
            logger.warning("Cell bulk_create failed, falling back per row: %s", e)
            saved = 0
            for obj in to_create:
                try:
                    obj.save()
                    saved += 1
                except Exception as row_err:
                    logger.warning("Cell sample rejected: %s", row_err)
            wholesale_failure = saved == 0
    after = CellSample.objects.filter(user=user).count() if to_create else 0
    # Counted by difference rather than len(bulk_create(...)): on PostgreSQL the
    # returned list includes rows skipped by ignore_conflicts, so len()
    # overcounts (the same pre-existing bug health ingest documents).
    accepted = max(0, after - before)

    if skips:
        logger.warning("Cell push from %s: %d submitted, %d accepted, skipped %s",
                       user.username, submitted, accepted, dict(skips))

    oldest, newest = _upload_span(to_create)
    _note_upload(request, user_id=user.id,
                 devices=','.join(sorted({c.device_id for c in to_create if c.device_id}))[:200],
                 submitted=submitted, stored=accepted, duplicates=max(0, len(to_create) - accepted),
                 rejected=submitted - len(to_create), oldest=oldest, newest=newest)

    if wholesale_failure:
        return JsonResponse(
            {'error': 'Could not store any samples', 'submitted': submitted},
            status=500)

    if accepted:
        _bust_cell_cache(user.id)

    # `accepted` is load-bearing on the wire, not decoration: the uploader reads
    # it and refuses to mark a batch synced when the server kept less than it
    # sent, which is the only thing standing between a silent server-side skip
    # and permanently deleted readings.
    return JsonResponse({'status': 'ok', 'submitted': submitted,
                         'accepted': accepted, 'skipped': submitted - len(to_create)})



def _cell_carrier_resolver():
    """A memoised carrier_key(carrier, mcc, mnc).

    carrier_key does string matching, so calling it per row over a whole
    history is wasteful when a user realistically has two or three carriers and
    the same (carrier, mcc, mnc) triple repeats for every one of their samples.
    """
    memo = {}

    def key_for(carrier, mcc, mnc):
        k = (carrier, mcc, mnc)
        if k not in memo:
            memo[k] = cell_utils.carrier_key(carrier, mcc, mnc)
        return memo[k]
    return key_for


@login_required
def cell_samples_api(request):
    """Per-sample signal readings for the map's dense cell layer.

    Returns parallel flat arrays with legends rather than an array of objects:
    per-row JSON keys would roughly triple the payload at this row count, the
    same reasoning fog_api's flat int array uses. Repeated cell identities and
    carriers are interned into legends for the same reason.

    The carrier legend carries the COLOURS, assigned server-side, so the map
    layer and the insights page cannot disagree about which hue means which
    network.
    """
    user = request.user
    cache_key = f"cell:samples:{user.id}:{_cell_gen(user.id)}:{request.META.get('QUERY_STRING', '')}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = _cell_range_filter(request, CellSample.objects.filter(user=user))
    if request.GET.get('role') == 'serving':
        qs = qs.exclude(role='neighbour')

    total = qs.count()
    # Strided rather than truncated: a cut-off would silently show only the
    # oldest slice of the range, which reads as a coverage hole rather than as
    # a cap being hit.
    stride = max(1, -(-total // _CELL_MAX_POINTS))

    rats = [c[0] for c in CELL_RATS]
    roles = [c[0] for c in CELL_ROLES]
    rat_idx = {v: i for i, v in enumerate(rats)}
    role_idx = {v: i for i, v in enumerate(roles)}
    key_for = _cell_carrier_resolver()
    cells, cell_idx, samples = [], {}, []
    sites, site_idx = [], {}
    carrier_idx, carrier_counts = {}, Counter()

    rows = (qs.order_by('timestamp')
              .values_list('longitude', 'latitude', 'dbm', 'rat', 'role',
                           'mcc', 'mnc', 'tac', 'cid', 'carrier', 'timestamp',
                           'level', 'band', 'sim_slot', 'pci', 'earfcn', 'rsrq')
              .iterator(chunk_size=5000))
    for i, (lng, lat, dbm, rat, role, mcc, mnc, tac, cid, carrier, ts,
            level, band, sim_slot, pci, earfcn, rsrq) in enumerate(rows):
        if i % stride:
            continue
        ckey = f"{mcc}-{mnc}-{tac}-{cid}" if cid is not None else ''
        ci = cell_idx.get(ckey)
        if ci is None:
            ci = cell_idx[ckey] = len(cells)
            cells.append(ckey)
        # The site a cell belongs to, so "show this tower's readings" can filter
        # the dense layer — a tower is a site now, not a single cell.
        if cid is None:
            si = -1
        else:
            _k, sname = cell_utils.site_key(rat, mcc, mnc, tac, cid)
            si = site_idx.get(sname)
            if si is None:
                si = site_idx[sname] = len(sites)
                sites.append(sname)
        ck = key_for(carrier, mcc, mnc)
        carrier_counts[ck] += 1
        ai = carrier_idx.setdefault(ck, len(carrier_idx))
        samples.append([
            round(lng, 6), round(lat, 6), dbm,
            rat_idx.get(rat, 0), role_idx.get(role, 0), ci, ai,
            int(ts.timestamp()), level, band, sim_slot, pci, earfcn, rsrq, si,
        ])

    # The legend is ordered by count, but the samples reference carriers by
    # first-seen index — so remap rather than reorder 50k rows.
    legend = cell_utils.build_carrier_legend(carrier_counts)
    order = {e['key']: n for n, e in enumerate(legend)}
    remap = {old: order[k] for k, old in carrier_idx.items()}
    for row in samples:
        row[6] = remap[row[6]]

    payload = {
        'fields': ['lng', 'lat', 'dbm', 'rat', 'role', 'cell', 'carrier',
                   'ts', 'level', 'band', 'sim', 'pci', 'earfcn', 'rsrq', 'site'],
        'rats': rats, 'roles': roles, 'cells': cells, 'sites': sites,
        'carriers': legend,
        'samples': samples,
        'count': total, 'returned': len(samples), 'stride': stride,
    }
    cache.set(cache_key, payload, _CELL_CACHE_TTL)
    return JsonResponse(payload)


# ~139m at the equator, matching the order of the fog-of-war grid. Small enough
# that a square reads as "here", large enough that a drive doesn't become a
# thousand separate tiles.
_COVERAGE_CELLS_PER_DEG = 800


@login_required
def cell_coverage_api(request):
    """Where each carrier actually had signal, as a grid of measured squares.

    Deliberately a grid of *observed* cells rather than a hull or an
    interpolated surface. A convex hull over a drive claims coverage across
    everything inside it, most of which was never measured; this only ever
    paints ground a reading was actually taken on, which is the honest answer
    to "where do I have service".

    One row per (grid square, carrier) — not per square — because a dual-SIM
    user's whole question is how the two networks differ, and collapsing to a
    dominant carrier would hide exactly that.
    """
    user = request.user
    cache_key = f"cell:coverage:{user.id}:{_cell_gen(user.id)}:{request.META.get('QUERY_STRING', '')}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = _cell_range_filter(request, CellSample.objects.filter(user=user))
    key_for = _cell_carrier_resolver()
    g = _COVERAGE_CELLS_PER_DEG
    # (gy, gx, carrier) -> [best_dbm, count]
    grid = {}
    carrier_counts = Counter()
    for lat, lng, dbm, carrier, mcc, mnc in (
        qs.exclude(role='neighbour')
          .values_list('latitude', 'longitude', 'dbm', 'carrier', 'mcc', 'mnc')
          .iterator(chunk_size=5000)
    ):
        if dbm is None:
            continue
        ck = key_for(carrier, mcc, mnc)
        carrier_counts[ck] += 1
        k = (int(math.floor(lat * g)), int(math.floor(lng * g)), ck)
        cur = grid.get(k)
        if cur is None:
            grid[k] = [dbm, 1]
        else:
            if dbm > cur[0]:
                cur[0] = dbm
            cur[1] += 1

    legend = cell_utils.build_carrier_legend(carrier_counts)
    order = {e['key']: n for n, e in enumerate(legend)}
    # Best signal last, so a strong square paints over a weak one where two
    # readings of different carriers share ground.
    out = sorted(
        ([gy, gx, order[ck], best, n] for (gy, gx, ck), (best, n) in grid.items()),
        key=lambda r: r[3])

    payload = {
        'fields': ['gy', 'gx', 'carrier', 'best_dbm', 'samples'],
        'cells_per_deg': g, 'carriers': legend,
        'cells': out, 'count': len(out),
    }
    cache.set(cache_key, payload, _CELL_CACHE_TTL)
    return JsonResponse(payload)


# Points kept per tower for the refinement step. The centroid is a running sum
# and the spread comes from a running bounding box, so this only bounds the
# cost of _refine on a cell seen tens of thousands of times.
_CELL_TOWER_MAX_POINTS = 400


@login_required
def cell_towers_api(request):
    """Estimated tower positions, aggregated from the samples.

    Deliberately ALL-TIME and not date-filtered, the argument fog-of-war makes
    for its own layer: a tower you once saw stays a tower you once saw, so
    scoping this to the map's range would make towers blink out of existence
    for a reason that has nothing to do with them.

    A CELL IS NOT A TOWER. Rows are grouped by *site* (cell_utils.site_key),
    not by cell: one mast carries three sectors on several bands each, so a
    per-cell grouping turned four visible masts into twenty-six markers — and
    split one site's readings across a dozen separate, weaker position
    estimates. Grouping by eNodeB fixes the count and pools the readings.

    THE CENTROID OF YOUR OBSERVATIONS IS NOT THE TOWER, and this used to draw
    it as though it were — which is why a tower only ever seen from one house
    appeared to be in that house. What the readings actually constrain is
    *distance* (weakly, from signal strength), and they say nothing whatever
    about direction until you have observed the cell from more than one place.
    So `confidence` is part of the answer: an 'unconstrained' tower carries a
    `range_m` and the map draws a ring, not a dot. See cell_utils.estimate_tower.

    Scanned in Python rather than aggregated in SQL because the spread test and
    the refinement both need the individual readings. Cached for an hour behind
    cell_gen, like the rest of this feature.
    """
    user = request.user
    cache_key = f"cell:towers:{user.id}:{_cell_gen(user.id)}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = CellSample.objects.filter(user=user, cid__isnull=False, dbm__isnull=False)
    key_for = _cell_carrier_resolver()
    acc = {}
    carrier_counts = Counter()
    for (mcc, mnc, tac, cid, rat, lat, lng, dbm, carrier, band, sim_slot, ts) in (
        qs.values_list('mcc', 'mnc', 'tac', 'cid', 'rat', 'latitude', 'longitude',
                       'dbm', 'carrier', 'band', 'sim_slot', 'timestamp')
          .iterator(chunk_size=5000)
    ):
        k, display = cell_utils.site_key(rat, mcc, mnc, tac, cid)
        a = acc.get(k)
        if a is None:
            a = acc[k] = {
                'id': display, 'mcc': mcc, 'mnc': mnc,
                'n': 0, 'pts': [], 'best': dbm, 'worst': dbm,
                'first': ts, 'last': ts, 'sim': sim_slot,
                'carrier': key_for(carrier, mcc, mnc),
                'cells': set(), 'bands': set(), 'rats': set(),
                'minlat': lat, 'maxlat': lat, 'minlng': lng, 'maxlng': lng,
            }
        a['n'] += 1
        a['cells'].add(cid)
        a['rats'].add(rat)
        if band:
            a['bands'].add(band)
        carrier_counts[a['carrier']] += 1
        if dbm > a['best']:
            a['best'] = dbm
        if dbm < a['worst']:
            a['worst'] = dbm
        if ts < a['first']:
            a['first'] = ts
        if ts > a['last']:
            a['last'] = ts
        a['minlat'] = min(a['minlat'], lat); a['maxlat'] = max(a['maxlat'], lat)
        a['minlng'] = min(a['minlng'], lng); a['maxlng'] = max(a['maxlng'], lng)
        # Strided so a cell seen 50,000 times doesn't hold 50,000 tuples.
        if len(a['pts']) < _CELL_TOWER_MAX_POINTS:
            a['pts'].append((lat, lng, dbm))
        elif a['n'] % 37 == 0:
            a['pts'][(a['n'] // 37) % _CELL_TOWER_MAX_POINTS] = (lat, lng, dbm)

    legend = cell_utils.build_carrier_legend(carrier_counts)
    order = {e['key']: n for n, e in enumerate(legend)}
    towers = []
    for a in acc.values():
        # Exact spread from the running bbox: half its diagonal is the radius
        # of the smallest circle round every reading, so it bounds the true max
        # distance from the centroid without keeping the points to measure it.
        spread = cell_utils.haversine_m(a['minlat'], a['minlng'], a['maxlat'], a['maxlng']) / 2
        est = cell_utils.estimate_tower(a['pts'], spread_m=spread)
        if not est:
            continue
        towers.append({
            'id': a['id'], 'mcc': a['mcc'], 'mnc': a['mnc'],
            'rat': sorted(a['rats'])[0] if a['rats'] else '',
            'rats': sorted(a['rats']),
            'sectors': len(a['cells']),
            'bands': sorted(a['bands']),
            'carrier': order.get(a['carrier'], 0),
            'sim_slot': a['sim'],
            'lat': est['lat'], 'lng': est['lng'],
            'spread_m': est['spread_m'], 'range_m': est['range_m'],
            'arcs': est.get('arcs', 0), 'confidence': est['confidence'],
            'samples': a['n'], 'best_dbm': a['best'], 'worst_dbm': a['worst'],
            'first_seen': a['first'].isoformat(), 'last_seen': a['last'].isoformat(),
        })
    towers.sort(key=lambda t: -t['samples'])

    payload = {'towers': towers, 'count': len(towers), 'carriers': legend}
    cache.set(cache_key, payload, _CELL_CACHE_TTL)
    return JsonResponse(payload)


# dBm buckets for the quality histogram, coarse enough to read at a glance and
# aligned to the thresholds the map's ramp uses.
_CELL_QUALITY_BUCKETS = (
    ('excellent', -85, 0, 'Excellent'),
    ('good', -95, -85, 'Good'),
    ('fair', -105, -95, 'Fair'),
    ('poor', -115, -105, 'Poor'),
    ('unusable', -999, -115, 'Unusable'),
)
_CELL_WEAK_SPOTS = 12


@login_required
def cell_insights_api(request):
    """Everything the Cell page shows, in one pass over the range.

    One endpoint rather than five, because every figure here comes from the
    same scan and splitting them would mean walking the history five times for
    one page load.
    """
    user = request.user
    cache_key = f"cell:insights:{user.id}:{_cell_gen(user.id)}:{request.META.get('QUERY_STRING', '')}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    qs = _cell_range_filter(request, CellSample.objects.filter(user=user))
    key_for = _cell_carrier_resolver()

    carrier_counts = Counter()
    carrier_dbm = {}          # key -> [sum, n, best, worst]
    rat_counts = Counter()
    rat_by_carrier = {}
    band_counts = Counter()
    quality = Counter()
    cells_seen = set()
    first_ts = last_ts = None
    g = _COVERAGE_CELLS_PER_DEG
    weak = {}                 # grid -> [best_dbm, n, carrier_key]
    total = 0

    for (lat, lng, dbm, rat, role, mcc, mnc, tac, cid, carrier, band, ts) in (
        qs.values_list('latitude', 'longitude', 'dbm', 'rat', 'role',
                       'mcc', 'mnc', 'tac', 'cid', 'carrier', 'band', 'timestamp')
          .iterator(chunk_size=5000)
    ):
        total += 1
        ck = key_for(carrier, mcc, mnc)
        carrier_counts[ck] += 1
        if first_ts is None or ts < first_ts:
            first_ts = ts
        if last_ts is None or ts > last_ts:
            last_ts = ts
        if cid is not None:
            cells_seen.add((mcc, mnc, tac, cid))
        if role != 'neighbour':
            rat_counts[rat] += 1
            rat_by_carrier.setdefault(ck, Counter())[rat] += 1
            if band:
                band_counts[(rat, band)] += 1
        if dbm is None:
            continue
        d = carrier_dbm.get(ck)
        if d is None:
            carrier_dbm[ck] = [dbm, 1, dbm, dbm]
        else:
            d[0] += dbm; d[1] += 1
            d[2] = max(d[2], dbm); d[3] = min(d[3], dbm)
        for key, lo, hi, _label in _CELL_QUALITY_BUCKETS:
            if lo <= dbm < hi:
                quality[key] += 1
                break
        # Weak spots are per grid square, scored on the BEST reading there:
        # somewhere you once got a good signal is not a dead zone, however many
        # bad readings you also took while walking around indoors.
        if role != 'neighbour':
            k = (int(math.floor(lat * g)), int(math.floor(lng * g)))
            w = weak.get(k)
            if w is None:
                weak[k] = [dbm, 1, ck]
            else:
                if dbm > w[0]:
                    w[0] = dbm
                w[1] += 1

    legend = cell_utils.build_carrier_legend(carrier_counts)
    names = {e['key']: e['name'] for e in legend}
    colors = {e['key']: e['color'] for e in legend}

    carriers = []
    for e in legend:
        k = e['key']
        d = carrier_dbm.get(k)
        n = carrier_counts[k]
        carriers.append({
            'key': k, 'name': e['name'], 'color': e['color'],
            'samples': n,
            'pct': round(100.0 * n / total, 1) if total else 0,
            'avg_dbm': round(d[0] / d[1]) if d and d[1] else None,
            'best_dbm': d[2] if d else None,
            'worst_dbm': d[3] if d else None,
            'rats': [{'rat': r, 'samples': c}
                     for r, c in rat_by_carrier.get(k, Counter()).most_common()],
        })

    # Only squares with enough readings to mean something, weakest first.
    weak_spots = sorted(
        ([gy, gx, best, n, ck] for (gy, gx), (best, n, ck) in weak.items() if n >= 3),
        key=lambda r: r[2])[:_CELL_WEAK_SPOTS]

    payload = {
        'total_samples': total,
        'distinct_cells': len(cells_seen),
        'first_seen': first_ts.isoformat() if first_ts else None,
        'last_seen': last_ts.isoformat() if last_ts else None,
        'carriers': carriers,
        'rats': [{'rat': r, 'samples': c,
                  'pct': round(100.0 * c / max(1, sum(rat_counts.values())), 1)}
                 for r, c in rat_counts.most_common()],
        'bands': [{'rat': r, 'band': b, 'samples': c}
                  for (r, b), c in band_counts.most_common(14)],
        'quality': [{'key': k, 'label': lbl, 'samples': quality.get(k, 0),
                     'pct': round(100.0 * quality.get(k, 0) / total, 1) if total else 0}
                    for k, _lo, _hi, lbl in _CELL_QUALITY_BUCKETS],
        'weak_spots': [{
            'lat': round((gy + 0.5) / g, 5), 'lng': round((gx + 0.5) / g, 5),
            'best_dbm': best, 'samples': n,
            'carrier': names.get(ck, ck), 'color': colors.get(ck, cell_utils.UNKNOWN_COLOR),
        } for gy, gx, best, n, ck in weak_spots],
    }
    cache.set(cache_key, payload, _CELL_CACHE_TTL)
    return JsonResponse(payload)


@login_required
def cells_view(request):
    return render(request, layout_templates(request, 'cells'))


# ---------------------------------------------------------------------------
# Flights (the personal flight log — see Flight in models.py)
# ---------------------------------------------------------------------------
#
# Times: the form shows the wall clock at each airport, which is what a
# boarding pass prints, so the API accepts either an aware ISO instant
# (``sched_dep``, what the AeroDataBox lookup supplies) or a naive local time
# (``sched_dep_local``) read in that airport's own zone. Both are stored UTC
# and returned both ways.

_FLIGHT_NO_RE = re.compile(r'^[A-Z0-9]{2,3}\s?\d{1,4}[A-Z]?$')
_FLIGHT_TIME_FIELDS = (('sched_dep', 'dep'), ('sched_arr', 'arr'),
                       ('actual_dep', 'dep'), ('actual_arr', 'arr'))
_FLIGHT_AIRPORT_KEYS = ('iata', 'icao', 'name', 'city', 'country', 'lat', 'lon', 'tz')


def _flight_zone(name):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name) if name else None
    except Exception:
        return None


def _flight_payload(f):
    out = {
        'id': f.id, 'flight_number': f.flight_number, 'date': f.date.isoformat(),
        'airline_name': f.airline_name, 'airline_iata': f.airline_iata,
        'airline_icao': f.airline_icao,
        'aircraft_model': f.aircraft_model, 'registration': f.registration,
        'seat': f.seat, 'seat_class': f.seat_class, 'seat_type': f.seat_type,
        'reason': f.reason, 'notes': f.notes, 'distance_km': f.distance_km,
        'source': f.source, 'fr24_url': f.fr24_url,
        'booking_ref': f.booking_ref, 'passenger_name': f.passenger_name,
        'checkin_seq': f.checkin_seq, 'ticket_number': f.ticket_number,
        'frequent_flyer': f.frequent_flyer, 'bcbp_raw': f.bcbp_raw,
        'has_boarding_pass_image': bool(f.boarding_pass_image),
        'has_track': bool(f.track_device_id and f.track_start),
        'track_distance_km': f.track_distance_km,
        'track_auto': f.track_auto,
        'icao24': f.icao24,
        'has_opensky_track': bool(f.opensky_track),
        'opensky_status': f.opensky_status,
        'opensky_message': f.opensky_message,
        # What the flight's map shows: the user's own recording wins over
        # OpenSky, which wins over the great-circle route.
        'track_source': ('recorded' if f.track_device_id and f.track_start
                         else 'opensky' if f.opensky_track else ''),
    }
    for side in ('dep', 'arr'):
        for k in _FLIGHT_AIRPORT_KEYS:
            out[f'{side}_{k}'] = getattr(f, f'{side}_{k}')
    for field, side in _FLIGHT_TIME_FIELDS:
        v = getattr(f, field)
        out[field] = v.isoformat() if v else None
        tz = _flight_zone(getattr(f, f'{side}_tz'))
        out[f'{field}_local'] = (v.astimezone(tz) if tz else v).strftime('%Y-%m-%dT%H:%M') if v else ''
    return out


def _clean_flight_airport(data, side, f):
    """Fill one airport onto `f` from the request.

    A known code fills every field from the bundled dataset, so a typed "JFK"
    becomes a full airport; anything the request supplies explicitly (the
    lookup sends the airline's own names) wins over that.
    """
    from . import airports
    from .tz_utils import zone_name_for_point

    code = (data.get(f'{side}_iata') or data.get(f'{side}_icao') or '').strip().upper()
    rec = airports.lookup(code) if code else None
    base = {k: '' for k in ('iata', 'icao', 'name', 'city', 'country', 'tz')}
    base.update({'lat': None, 'lon': None})
    if rec:
        base.update({k: rec[k] for k in ('iata', 'icao', 'name', 'city', 'country', 'lat', 'lon')})
    elif len(code) == 3:
        base['iata'] = code
    elif len(code) == 4:
        base['icao'] = code
    for k in ('name', 'city', 'country'):
        v = (data.get(f'{side}_{k}') or '').strip()
        if v:
            base[k] = v.upper() if k == 'country' else v
    for k in ('lat', 'lon'):
        if data.get(f'{side}_{k}') not in (None, ''):
            v = _safe_float(data.get(f'{side}_{k}'))
            if v is not None:
                base[k] = v
    if base['lat'] is None or base['lon'] is None or not (
            -90 <= base['lat'] <= 90 and -180 <= base['lon'] <= 180):
        base['lat'] = base['lon'] = None
    tz = (data.get(f'{side}_tz') or '').strip()
    if not _flight_zone(tz) and base['lat'] is not None:
        tz = zone_name_for_point(base['lat'], base['lon']) or ''
    base['tz'] = tz if _flight_zone(tz) else ''

    limits = {'iata': 3, 'icao': 4, 'name': 200, 'city': 120, 'country': 2, 'tz': 64}
    for k in _FLIGHT_AIRPORT_KEYS:
        v = base[k]
        if k in limits:
            v = (v or '')[:limits[k]]
        setattr(f, f'{side}_{k}', v)


def _apply_flight(f, data):
    """Validate the request onto `f`. Returns an error string, or None."""
    from .seat_layout import seat_type as _guess_seat_type
    before = (f.seat, f.aircraft_model, f.seat_class)
    guessed_before = _guess_seat_type(*before)
    num = re.sub(r'\s+', '', (data.get('flight_number') or '').upper())
    if num and not _FLIGHT_NO_RE.match(num):
        return 'That does not look like a flight number (e.g. UA123).'
    f.flight_number = num
    try:
        f.date = date.fromisoformat((data.get('date') or '').strip())
    except ValueError:
        return 'A date is required.'

    _clean_flight_airport(data, 'dep', f)
    _clean_flight_airport(data, 'arr', f)
    if not (f.dep_iata or f.dep_icao) or not (f.arr_iata or f.arr_icao):
        return 'Both airports are required.'

    for field, side in _FLIGHT_TIME_FIELDS:
        val = None
        iso = (data.get(field) or '').strip()
        loc = (data.get(f'{field}_local') or '').strip()
        try:
            if iso:
                val = datetime.fromisoformat(iso.replace('Z', '+00:00'))
                if timezone.is_naive(val):
                    val = timezone.make_aware(val, dt_timezone.utc)
            elif loc:
                naive = datetime.fromisoformat(loc)
                val = naive.replace(tzinfo=_flight_zone(getattr(f, f'{side}_tz')) or dt_timezone.utc)
        except ValueError:
            return f'Could not read the {field.replace("_", " ")} time.'
        setattr(f, field, val.astimezone(dt_timezone.utc) if val else None)

    f.airline_name = (data.get('airline_name') or '').strip()[:120]
    f.airline_iata = (data.get('airline_iata') or '').strip().upper()[:3]
    f.airline_icao = (data.get('airline_icao') or '').strip().upper()[:4]
    f.aircraft_model = (data.get('aircraft_model') or '').strip()[:120]
    f.registration = (data.get('registration') or '').strip().upper()[:16]
    f.seat = (data.get('seat') or '').strip().upper()[:8]
    f.notes = (data.get('notes') or '').strip()[:5000]
    for field, choices in (('seat_class', FLIGHT_SEAT_CLASSES), ('seat_type', FLIGHT_SEAT_TYPES),
                           ('reason', FLIGHT_REASONS)):
        v = (data.get(field) or '').strip()
        setattr(f, field, v if v in dict(choices) else '')
    for field, n, upper in (('booking_ref', 8, True), ('passenger_name', 64, False),
                            ('checkin_seq', 5, False), ('ticket_number', 16, False),
                            ('frequent_flyer', 24, True)):
        if field in data:
            v = (data.get(field) or '').strip()[:n]
            setattr(f, field, v.upper() if upper else v)
    if 'bcbp_raw' in data:
        f.bcbp_raw = (data.get('bcbp_raw') or '')[:2000]
    if 'icao24' in data:
        hexid = (data.get('icao24') or '').strip().lower()
        if hexid and not re.match(r'^[0-9a-f]{6}$', hexid):
            return "The Mode S address is six hex digits (e.g. a1b2c3)."
        f.icao24 = hexid
    if data.get('source') in dict(Flight.SOURCE_CHOICES):
        f.source = data['source']
    # Window/middle/aisle from the seat letter and the aircraft type, when the
    # user hasn't picked one. A type that is only the previous guess is
    # guessed again when the seat or aircraft changes, so it can't go stale;
    # a type the user chose is never touched.
    now = (f.seat, f.aircraft_model, f.seat_class)
    if not f.seat_type or (now != before and guessed_before and f.seat_type == guessed_before):
        f.seat_type = _guess_seat_type(*now)
    return None


def _flight_json(request):
    try:
        data = json.loads(request.body or '{}')
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@login_required
def flights_view(request):
    from . import flight_lookup
    return render(request, layout_templates(request, 'flights'), {
        # Only whether lookup works — the key itself never reaches a template.
        'FLIGHT_LOOKUP_ENABLED': flight_lookup.configured(SiteConfig.load()),
        'OPENSKY_ENABLED': __import__('tracker.opensky', fromlist=['configured']).configured(SiteConfig.load()),
    })


@login_required
def flight_lookup_api(request):
    """AeroDataBox legs for ?number=&date=. Saves nothing."""
    from . import flight_lookup
    num = re.sub(r'\s+', '', (request.GET.get('number') or '').upper())
    if not _FLIGHT_NO_RE.match(num):
        return JsonResponse({'error': 'Enter a flight number like UA123.'}, status=400)
    try:
        day = date.fromisoformat((request.GET.get('date') or '').strip())
    except ValueError:
        return JsonResponse({'error': 'Enter the departure date.'}, status=400)
    # Per account, not per IP: the quota being protected is the instance's.
    if _rate_limited(request, 'flight_lookup', 30, 86400,
                     identifier=str(request.user.id), include_ip=False):
        return JsonResponse({'error': 'Lookup limit reached for today. Fill the flight in by hand.'},
                            status=429)
    legs, err = flight_lookup.lookup(SiteConfig.load(), num, day.isoformat())
    if err:
        return JsonResponse({'error': err}, status=502)
    return JsonResponse({'legs': legs})


@csrf_exempt
@login_required
def flights_api(request):
    # Also the app's (Bearer, no CSRF token): see _require_api_intent.
    if request.method == 'GET':
        from . import flight_lookup
        flights = Flight.objects.filter(user=request.user).order_by('-date', '-sched_dep', '-id')
        return JsonResponse({
            'flights': [_flight_payload(f) for f in flights],
            'lookup_enabled': flight_lookup.configured(SiteConfig.load()),
        })
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed.'}, status=405)
    err = _require_api_intent(request)
    if err:
        return err
    data = _flight_json(request)
    if data is None:
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if Flight.objects.filter(user=request.user).count() >= 20000:
        return JsonResponse({'error': 'Flight log is full.'}, status=400)
    f = Flight(user=request.user)
    err = _apply_flight(f, data)
    if err:
        return JsonResponse({'error': err}, status=400)
    # Scanning the same boarding pass twice must not log the flight twice: the
    # caller gets the existing one back and decides (the app offers to update
    # it). allow_duplicate is the escape hatch for a genuinely repeated flight.
    if f.flight_number and not data.get('allow_duplicate'):
        dup = Flight.objects.filter(user=request.user, flight_number=f.flight_number,
                                    date=f.date, dep_iata=f.dep_iata, arr_iata=f.arr_iata).first()
        if dup:
            return JsonResponse({'error': 'This flight is already in your log.',
                                 'existing_id': dup.id}, status=409)
    f.save()
    _match_flight_track(f)
    note = _apply_track_change(request.user, f, data)
    _kick_opensky(f)
    f.refresh_from_db()
    return JsonResponse({'flight': _flight_payload(f), 'track_note': note})


@csrf_exempt
@login_required
@require_POST
def flight_update_api(request, flight_id):
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    data = _flight_json(request)
    if data is None:
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    before = _flight_track_key(f)
    before_icao = f.icao24
    err = _apply_flight(f, data)
    if err:
        return JsonResponse({'error': err}, status=400)
    if _flight_track_key(f) != before or f.icao24 != before_icao:
        # A different flight now: whatever OpenSky said about the old one no
        # longer applies.
        f.opensky_track = None
        f.opensky_status = f.opensky_message = ''
        f.opensky_attempts = 0
        f.opensky_checked_at = None
    f.save()
    # A linked track is left alone unless the edit changed which flight this
    # is: re-matching on every save (a note, a seat) could swap or drop a
    # track the user is happy with.
    if not f.track_device_id or _flight_track_key(f) != before:
        _match_flight_track(f)
    note = _apply_track_change(request.user, f, data)
    _kick_opensky(f)
    f.refresh_from_db()
    return JsonResponse({'flight': _flight_payload(f), 'track_note': note})


# ---------------------------------------------------------------------------
# Track previews: the form's track buttons change nothing until Save
# ---------------------------------------------------------------------------
#
# Find track (OpenSky), Use existing locations (re-match) and Upload file used
# to write to the flight the moment they were pressed — and on a new flight,
# save the flight first — so closing the form without saving still kept the
# result. They now run as previews: the result is drawn on the form's map and
# held server-side under a one-hour token, and Save commits it
# (`track_token`), or a removal (`track_remove`). Cancel commits nothing; the
# only cost left behind is the OpenSky credits a preview spent.

_TRACK_PREVIEW_TTL = 3600


def _track_preview_key(user_id, token):
    return f'trkprev:{user_id}:{token}'


def _stash_track_preview(user, payload):
    token = secrets.token_urlsafe(12)
    cache.set(_track_preview_key(user.id, token), payload, _TRACK_PREVIEW_TTL)
    return token


def _preview_flight(request, data):
    """An unsaved Flight from the form, for previewing against. Starts from
    the stored flight when editing so fields the form doesn't send survive."""
    fid = data.get('id')
    f = None
    if fid:
        f = Flight.objects.filter(id=fid, user=request.user).first()
    f = f or Flight(user=request.user)
    err = _apply_flight(f, data.get('flight') or {})
    return f, err


@csrf_exempt
@login_required
@require_POST
def flight_track_preview_api(request):
    """Preview a track for the form without saving: {action: 'match' |
    'opensky', flight: <form fields>, id?} -> {source, coords, message, token}."""
    from . import flight_detect, opensky
    err = _require_api_intent(request)
    if err:
        return err
    data = _flight_json(request)
    if data is None:
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    f, ferr = _preview_flight(request, data)
    if ferr:
        return JsonResponse({'error': ferr}, status=400)
    action = data.get('action')
    if action == 'match':
        m = flight_detect.match_track(f)
        other_day = None
        if m is None:
            # Nothing at the flight's own time: look a couple of days either
            # side and say what is there, rather than a bare "doesn't line up".
            m = flight_detect.nearby_recording(f)
            if m is None:
                return JsonResponse({'source': '', 'coords': [],
                                     'message': "None of your stored locations line up with this flight's "
                                                "airports, even a couple of days either side."})
            from zoneinfo import ZoneInfo
            try:
                tz = ZoneInfo(f.dep_tz) if f.dep_tz else ZoneInfo('UTC')
            except Exception:
                tz = ZoneInfo('UTC')
            local = m['start'].astimezone(tz)
            days = (local.date() - f.date).days
            other_day = {
                'date': local.date().isoformat(),
                'when': local.strftime('%b %-d, %-I:%M %p'),
                'days': days,
                'message': (f"There's no recording at this flight's time, but there is one of "
                            f"{f.dep_iata or f.dep_icao} → {f.arr_iata or f.arr_icao} on {local.strftime('%b %-d at %-I:%M %p')} "
                            f"local time, {abs(days)} day{'s' if abs(days) != 1 else ''} "
                            f"{'earlier' if days < 0 else 'later'}. Flightradar24 lists flights by UTC date, "
                            f"so its download for an evening flight is often the day before or after."),
            }
        coords = flight_detect.window_points(m['device'].id, m['start'], m['end'], max_points=1500)
        token = _stash_track_preview(request.user, {
            'kind': 'recorded', 'device_id': m['device'].id,
            'start': m['start'].isoformat(), 'end': m['end'].isoformat(), 'km': m['km'],
            'takeoff': m['takeoff'].isoformat() if m['takeoff'] else None,
            'landing': m['landing'].isoformat() if m['landing'] else None})
        return JsonResponse({'source': 'recorded', 'coords': coords, 'token': token, 'km': m['km'],
                             'other_day': other_day,
                             'message': f"Found in your locations ({m['device'].name or m['device'].device_id})."})
    if action == 'opensky':
        if not opensky.configured(SiteConfig.load()):
            return JsonResponse({'error': 'OpenSky is not set up on this instance (Admin panel → Flight data).'},
                                status=400)
        if _rate_limited(request, 'opensky_fetch', 40, 86400,
                         identifier=str(request.user.id), include_ip=False):
            return JsonResponse({'error': 'OpenSky fetch limit reached for today.'}, status=429)
        status, message, track, _attempted = opensky.compute(f, force=True)
        if not track:
            return JsonResponse({'source': '', 'coords': [], 'message': message, 'status': status})
        token = _stash_track_preview(request.user, {
            'kind': 'opensky', 'status': status, 'message': message, 'track': track, 'icao24': f.icao24})
        return JsonResponse({'source': 'opensky', 'coords': _opensky_coords(track), 'token': token,
                             'message': message, 'icao24': f.icao24})
    return JsonResponse({'error': 'Unknown preview.'}, status=400)


@csrf_exempt
@login_required
@require_POST
def flight_track_preview_file_api(request):
    """Parse an uploaded KML/KMZ/CSV without storing it: {coords, token,
    flight?} where `flight` is what a Flightradar24 header says, for filling
    an empty form. The points are only stored on Save."""
    err = _require_api_intent(request)
    if err:
        return err
    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file uploaded.'}, status=400)
    points, meta, perr = _read_track_upload(upload)
    if perr:
        return perr
    if not any(p[3] for p in points):
        return JsonResponse({'error': 'That file has no timestamps, so it cannot be matched to a flight. '
                                      'Flightradar24\'s KML and CSV downloads both have them.'}, status=400)
    timed = sorted((p for p in points if p[3]), key=lambda p: p[3])
    coords = _opensky_coords([[0, p[0], p[1]] for p in timed])
    token = _stash_track_preview(request.user, {
        'kind': 'file',
        'points': [[p[0], p[1], p[2], p[3].isoformat() if p[3] else None, p[4], p[5]] for p in points],
        'meta': {k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in meta.items()}})
    flight = None
    if meta.get('dep_iata') and meta.get('arr_iata'):
        # What the file says, as a flight the form can fill itself from.
        from . import airports
        from .tz_utils import zone_name_for_point
        from zoneinfo import ZoneInfo
        when = meta.get('actual_dep') or meta.get('sched_dep') or timed[0][3]
        ap = airports.lookup(meta['dep_iata'])
        try:
            tz = ZoneInfo(zone_name_for_point(ap['lat'], ap['lon']) or 'UTC') if ap else ZoneInfo('UTC')
        except Exception:
            tz = ZoneInfo('UTC')
        fdata = {k: meta.get(k, '') for k in ('flight_number', 'airline_name', 'aircraft_model',
                                               'registration', 'dep_iata', 'arr_iata')}
        fdata['date'] = when.astimezone(tz).date().isoformat()
        for k in ('sched_dep', 'sched_arr', 'actual_dep', 'actual_arr'):
            if meta.get(k):
                fdata[k] = meta[k].isoformat()
        tf = Flight(user=request.user)
        if not _apply_flight(tf, fdata):
            flight = _flight_payload(tf)
    # Checked against the form's flight now, rather than discovered after
    # Save: the usual miss is a Flightradar24 download of the same flight
    # number on the wrong day, since FR24 lists flights by UTC date.
    matches, mismatch = None, None
    form = request.POST.get('flight')
    if form:
        from . import flight_detect
        try:
            fdata = json.loads(form)
        except (TypeError, ValueError):
            fdata = None
        if isinstance(fdata, dict):
            ff = Flight(user=request.user)
            if not _apply_flight(ff, fdata):
                matches = flight_detect.matches_points(ff, [(p[3], p[0], p[1]) for p in timed])
                if not matches:
                    mismatch = _track_file_mismatch(ff, flight)
    return JsonResponse({'source': 'recorded', 'coords': coords, 'token': token, 'imported': len(points),
                         'flight': flight, 'matches': matches, 'mismatch': mismatch,
                         'message': f'{len(points):,} points in this file. They are imported when you save.'})


def _track_file_mismatch(form_flight, file_flight):
    """Why a track file doesn't fit the form's flight, in words, or a generic
    reason. `file_flight` is the payload of what its header says, if any."""
    if file_flight and file_flight.get('dep_iata') and file_flight.get('arr_iata') and \
            (file_flight['dep_iata'], file_flight['arr_iata']) != (form_flight.dep_iata, form_flight.arr_iata):
        return (f"This file is for {file_flight['dep_iata']} → {file_flight['arr_iata']}, "
                f"not {form_flight.dep_iata} → {form_flight.arr_iata}.")
    if file_flight and file_flight.get('date') and file_flight['date'] != form_flight.date.isoformat():
        when = file_flight.get('actual_dep_local') or file_flight.get('sched_dep_local') or ''
        local = when.replace('T', ' ') if when else file_flight['date']
        return (f"This file is for the {file_flight.get('flight_number') or 'flight'} that left "
                f"{file_flight.get('dep_iata') or ''} on {local} local time, not {form_flight.date.isoformat()}. "
                "Flightradar24 lists flights by UTC date, so an evening flight shows up under the next day there.")
    return "This file's points don't line up with this flight's airports and times."


def _apply_track_change(user, f, data):
    """Commit the form's staged track change on Save. Returns a note for the
    user, or None."""
    from . import opensky
    if data.get('track_remove'):
        Flight.objects.filter(pk=f.pk).update(
            track_device=None, track_start=None, track_end=None, track_distance_km=None,
            track_auto=False, opensky_track=None, opensky_status='removed',
            opensky_message='Removed. Find track or Upload file to add one again.')
        return None
    token = data.get('track_token')
    if not token or not isinstance(token, str):
        return None
    key = _track_preview_key(user.id, token)
    payload = cache.get(key)
    if payload is None:
        return 'The track preview expired before you saved, so it was not added. Run it again.'
    cache.delete(key)
    kind = payload.get('kind')
    if kind == 'recorded':
        dev = Device.objects.filter(id=payload.get('device_id'), user=user).first()
        if dev is None:
            return None
        upd = {'track_device': dev, 'track_start': datetime.fromisoformat(payload['start']),
               'track_end': datetime.fromisoformat(payload['end']),
               'track_distance_km': payload.get('km'), 'track_auto': True}
        if f.actual_dep is None and payload.get('takeoff'):
            upd['actual_dep'] = datetime.fromisoformat(payload['takeoff'])
        if f.actual_arr is None and payload.get('landing'):
            upd['actual_arr'] = datetime.fromisoformat(payload['landing'])
        Flight.objects.filter(pk=f.pk).update(**upd)
    elif kind == 'opensky':
        if payload.get('icao24') and not f.icao24:
            f.icao24 = payload['icao24']
        opensky.store(f, payload.get('status') or 'ok', payload.get('message') or '',
                      payload.get('track'), True)
    elif kind == 'file':
        from . import flight_detect
        points = []
        for p in payload.get('points') or []:
            ts = datetime.fromisoformat(p[3]) if p[3] else None
            points.append((p[0], p[1], p[2], ts, p[4], p[5]))
        # Only a file that is this flight goes into the user's history: storing
        # first and finding out afterwards left a different day's flight in
        # their locations.
        if not flight_detect.matches_points(f, [(p[3], p[0], p[1]) for p in points if p[3]]):
            return ("Nothing was imported: the file's points don't line up with this flight's airports "
                    "and times. A Flightradar24 download for the wrong day is the usual cause.")
        device, _ = Device.objects.get_or_create(
            user=user, device_id=_FLIGHT_KML_DEVICE, defaults={'name': 'Imported flight tracks'})
        _store_kml_points(user, device, points)
        _bust_user_cache(user.id)
        Flight.objects.filter(pk=f.pk).update(track_auto=True)
        f.refresh_from_db()
        _match_flight_track(f, force=True)
        f.refresh_from_db()
        if not f.track_device_id:
            return "The file's points were imported, but they don't line up with this flight's airports and date."
    return None


def _opensky_usage():
    from . import opensky
    try:
        return opensky.remaining()
    except Exception:
        return None


def _kick_opensky(f):
    """Fetch an OpenSky track in the background when the flight has no
    recording of its own (opensky.due decides; the save never waits)."""
    from . import opensky
    try:
        if opensky.configured(SiteConfig.load()) and opensky.due(f):
            opensky.kick(f.id)
    except Exception:
        logger.exception('could not start the OpenSky fetch for flight %s', f.pk)


@csrf_exempt
@login_required
@require_POST
def flight_opensky_api(request, flight_id):
    """Fetch this flight's OpenSky track now (the editor's button)."""
    from . import opensky
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    if not opensky.configured(SiteConfig.load()):
        return JsonResponse({'error': 'OpenSky is not set up on this instance (Admin panel → Flight data).'},
                            status=400)
    if _rate_limited(request, 'opensky_fetch', 40, 86400,
                     identifier=str(request.user.id), include_ip=False):
        return JsonResponse({'error': 'OpenSky fetch limit reached for today.'}, status=429)
    opensky.fetch(f, force=True)
    f.refresh_from_db()
    return JsonResponse({'flight': _flight_payload(f)})


@login_required
def flight_track_points_api(request, flight_id):
    """The track the flight's own map shows: {source, coords:[[lon, lat], ...]}.
    Recorded beats OpenSky; with neither, source is '' and the page draws the
    great-circle route itself.

    A recorded track also carries ``ids``, ``ids[i]`` being the ``Location``
    behind ``coords[i]``, so the map can delete a point (or a batch). OpenSky
    waypoints are not Locations, so that track has no ids."""
    from . import flight_detect
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    coords, ids, source = [], [], ''
    if f.track_device_id and f.track_start:
        coords, ids = flight_detect.track_points(f, max_points=1500, with_ids=True)
        source = 'recorded'
    if len(coords) < 2 and f.opensky_track:
        coords, ids, source = _opensky_coords(f.opensky_track), [], 'opensky'
    if len(coords) < 2:
        coords, ids, source = [], [], ''
    resp = JsonResponse({'source': source, 'coords': coords, 'ids': ids})
    resp['Cache-Control'] = 'private, no-store'
    return resp


def _opensky_coords(track, max_points=1500):
    """An OpenSky track as [[lon, lat], ...], longitudes unwrapped across the
    date line and evenly thinned."""
    pts = [p for p in track or [] if isinstance(p, list) and len(p) >= 3]
    if len(pts) > max_points:
        step = len(pts) / max_points
        pts = [pts[int(i * step)] for i in range(max_points)] + [pts[-1]]
    out, prev = [], None
    for p in pts:
        lon = p[2]
        if prev is not None:
            while lon - prev > 180:
                lon -= 360
            while lon - prev < -180:
                lon += 360
        prev = lon
        out.append([round(lon, 5), round(p[1], 5)])
    return out


# The device a flight-form KML upload lands under, so imported flight tracks
# are one tidy device rather than mixed into a phone's history.
_FLIGHT_KML_DEVICE = FLIGHT_KML_DEVICE


@csrf_exempt
@login_required
@require_POST
def flight_kml_api(request, flight_id):
    """Upload a track file for this flight — a Flightradar24 KML/KMZ or CSV,
    or any tracker's: its points are imported like any other import, then the
    flight is re-matched, so the file becomes the flight's recorded track,
    ahead of OpenSky's."""
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file uploaded.'}, status=400)
    points, meta, perr = _read_track_upload(upload)
    if perr:
        return perr
    if not any(p[3] for p in points):
        return JsonResponse({'error': 'That file has no timestamps, so it cannot be matched to the flight. '
                                      'Flightradar24\'s KML and CSV downloads both have them.'}, status=400)
    return JsonResponse(_attach_track_file(request.user, f, points, meta))


@csrf_exempt
@login_required
@require_POST
def flights_import_file_api(request):
    """Create a flight from a Flightradar24 KML alone: its header says the
    flight number, airports, times, airline and aircraft, and its points
    become the track. For a blank Add form; a file that doesn't say which
    flight it is gets a 400 asking for the airports first."""
    from . import airports
    from .tz_utils import zone_name_for_point
    from zoneinfo import ZoneInfo
    err = _require_api_intent(request)
    if err:
        return err
    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file uploaded.'}, status=400)
    points, meta, perr = _read_track_upload(upload)
    if perr:
        return perr
    if not (meta.get('dep_iata') and meta.get('arr_iata')):
        return JsonResponse({'error': "This file doesn't say which flight it is. Fill in the airports and "
                                      "date first, then upload it."}, status=400)
    if not any(p[3] for p in points):
        return JsonResponse({'error': 'That file has no timestamps.'}, status=400)
    # The flight's date is the local date of departure at the departure airport.
    when = meta.get('actual_dep') or meta.get('sched_dep') or min(p[3] for p in points if p[3])
    ap = airports.lookup(meta['dep_iata'])
    try:
        tz = ZoneInfo(zone_name_for_point(ap['lat'], ap['lon']) or 'UTC') if ap else ZoneInfo('UTC')
    except Exception:
        tz = ZoneInfo('UTC')
    day = when.astimezone(tz).date()
    data = {k: meta.get(k, '') for k in ('flight_number', 'airline_name', 'aircraft_model', 'registration',
                                          'dep_iata', 'arr_iata')}
    data['date'] = day.isoformat()
    for k in ('sched_dep', 'sched_arr', 'actual_dep', 'actual_arr'):
        if meta.get(k):
            data[k] = meta[k].isoformat()
    # Already logged? Attach to that flight rather than logging it twice.
    f = Flight.objects.filter(user=request.user, date=day, dep_iata=meta['dep_iata'],
                              arr_iata=meta['arr_iata'],
                              flight_number=data.get('flight_number') or '').first()
    created = f is None
    if created:
        f = Flight(user=request.user)
        aerr = _apply_flight(f, data)
        if aerr:
            return JsonResponse({'error': aerr}, status=400)
        f.save()
    payload = _attach_track_file(request.user, f, points, meta)
    payload['created'] = created
    return JsonResponse(payload)


def _flight_track_key(f):
    """What track matching depends on: when unchanged, the match would be too."""
    return (f.date, f.dep_iata, f.dep_icao, f.arr_iata, f.arr_icao,
            f.sched_dep, f.sched_arr, f.actual_dep, f.actual_arr)


def _match_flight_track(f, force=False):
    """Link the flight to its recorded track (flight_detect.apply_track).
    Best-effort: a matching failure must never fail the save it follows."""
    from . import flight_detect
    try:
        flight_detect.apply_track(f, force=force)
    except Exception:
        logger.exception('flight track matching failed for flight %s', f.pk)


@csrf_exempt
@login_required
@require_POST
def flight_track_api(request, flight_id):
    """Re-run track matching for one flight, overriding an earlier unlink."""
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    _match_flight_track(f, force=True)
    f.refresh_from_db()
    return JsonResponse({'flight': _flight_payload(f)})


@csrf_exempt
@login_required
@require_POST
def flight_track_unlink_api(request, flight_id):
    """Detach the recorded track; later saves stop re-matching it."""
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    # Remove whatever track the flight shows: clearing only the recording left
    # an OpenSky track in its place, so the button looked like it did nothing.
    Flight.objects.filter(pk=f.pk).update(track_device=None, track_start=None, track_end=None,
                                          track_distance_km=None, track_auto=False,
                                          opensky_track=None, opensky_status='removed',
                                          opensky_message='Removed. Find track or Upload file to add one again.')
    f.refresh_from_db()
    return JsonResponse({'flight': _flight_payload(f)})


@csrf_exempt
@login_required
@require_POST
def flights_tracks_match_api(request):
    """Match every flight that has no track yet (and wasn't unlinked) —
    for flights logged before their GPS points were imported."""
    from . import flight_detect
    err = _require_api_intent(request)
    if err:
        return err
    qs = Flight.objects.filter(user=request.user, track_auto=True, track_device__isnull=True)
    matched = 0
    for f in qs.order_by('-date')[:500]:
        try:
            matched += bool(flight_detect.apply_track(f))
        except Exception:
            logger.exception('flight track matching failed for flight %s', f.pk)
    return JsonResponse({'matched': matched})


@login_required
def flights_tracks_api(request):
    """Every linked track as {flight_id: [[lon, lat], ...]}, simplified for a
    whole-log map. One request for the map rather than one per flight."""
    from . import flight_detect
    out, sources = {}, {}
    for f in Flight.objects.filter(user=request.user, track_device__isnull=False,
                                   track_start__isnull=False)[:2000]:
        pts = flight_detect.track_points(f, max_points=400)
        if len(pts) >= 2:
            out[str(f.id)] = pts
            sources[str(f.id)] = 'recorded'
    # OpenSky tracks for the rest: a recording always takes precedence.
    for f in Flight.objects.filter(user=request.user, opensky_track__isnull=False)[:2000]:
        if str(f.id) in out:
            continue
        pts = _opensky_coords(f.opensky_track, max_points=400)
        if len(pts) >= 2:
            out[str(f.id)] = pts
            sources[str(f.id)] = 'opensky'
    resp = JsonResponse({'tracks': out, 'sources': sources})
    resp['Cache-Control'] = 'private, no-store'
    return resp


@csrf_exempt
@login_required
@require_POST
def flight_delete_api(request, flight_id):
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    if f.boarding_pass_image:
        delete_file(f.boarding_pass_image)
    f.delete()
    return JsonResponse({'ok': True})


@csrf_exempt
@login_required
def flight_pass_api(request, flight_id):
    """The boarding-pass photo: GET serves it, POST (multipart ``image``)
    replaces it. Owner-only, and never linked by its /media/ path — the pass
    shows a booking reference, which is enough to manage the booking."""
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    if request.method == 'GET':
        if not f.boarding_pass_image:
            return JsonResponse({'error': 'No boarding pass photo.'}, status=404)
        try:
            resp = FileResponse(f.boarding_pass_image.open('rb'), content_type='image/jpeg')
        except (OSError, ValueError):
            return JsonResponse({'error': 'The photo file is missing.'}, status=404)
        resp['Cache-Control'] = 'private, no-store'
        resp['X-Content-Type-Options'] = 'nosniff'
        return resp
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed.'}, status=405)
    err = _require_api_intent(request)
    if err:
        return err
    upload = request.FILES.get('image')
    if not upload:
        return JsonResponse({'error': 'No image uploaded.'}, status=400)
    if upload.size > 15 * 1024 * 1024:
        return JsonResponse({'error': 'That image is too large.'}, status=400)
    try:
        # Wider than the usual 1200px so the barcode stays readable later.
        full, _thumb = resize_photo(upload, max_width=2000, quality=88)
    except Exception:
        return JsonResponse({'error': 'That file is not an image Roamly can read.'}, status=400)
    if f.boarding_pass_image:
        delete_file(f.boarding_pass_image)
    f.boarding_pass_image.save(full.name, full, save=False)
    f.save(update_fields=['boarding_pass_image', 'updated_at'])
    return JsonResponse({'flight': _flight_payload(f)})


@csrf_exempt
@login_required
@require_POST
def flight_pass_delete_api(request, flight_id):
    err = _require_api_intent(request)
    if err:
        return err
    f = get_object_or_404(Flight, id=flight_id, user=request.user)
    if f.boarding_pass_image:
        delete_file(f.boarding_pass_image)
        f.boarding_pass_image = None
        f.save(update_fields=['boarding_pass_image', 'updated_at'])
    return JsonResponse({'flight': _flight_payload(f)})


# ---------------------------------------------------------------------------
# Hardware tracker (the ESP32 + GPS device in /trackerhw)
# ---------------------------------------------------------------------------
#
# Pairing is a device-authorisation flow with the code travelling the other way
# round: Settings (where the user is already signed in) shows a short sequence
# of the tracker's three buttons, the user presses it on the tracker, and the
# tracker submits it to `hw_pair_claim`. Whoever can press that sequence was
# looking at the signed-in Settings page, which is the whole proof needed.
#
# 3 buttons x 8 presses = 6,561 codes. That is small, so it is defended by
# what surrounds it rather than by its length: a code lives 10 minutes, a
# claim is rate-limited per IP, and failed claims share a *global* budget
# (_HW_PAIR_FAIL_LIMIT) that no amount of IP rotation resets. The prize for
# guessing one is also small — a device of the guesser's that can add points
# to the victim's account, which the victim sees appear in Settings.

_HW_PAIR_SYMBOLS = 'TMB'        # top (D0) / middle (D1) / bottom (D2)
_HW_PAIR_LEN = 8
_HW_PAIR_TTL_S = 600
_HW_PAIR_FAIL_LIMIT = 60        # failed claims instance-wide per window
_HW_PAIR_FAIL_WINDOW_S = 600
_HW_MAX_BATCH = 200             # the tracker sends 100; headroom for a future build
_HW_STATUS_KEYS = {
    'battery': (int, float), 'voltage': (int, float), 'charging': (bool,),
    'stored': (int,), 'quarantined': (int,), 'uptime_s': (int,),
    'gps_mode': (str,), 'interval_s': (int,), 'rssi': (int,),
    'free_kb': (int,), 'boots': (int,), 'fw': (str,),
}
_HW_ID_RE = re.compile(r'^[0-9A-F]{12}$')


def _posix_tz(zone_name):
    """POSIX TZ string (``EST5EDT,M3.2.0,M11.1.0``) for an IANA zone name.

    The tracker's C library understands POSIX TZ strings, not IANA names, and
    every TZif file ends with exactly that string as its footer — so read it
    rather than maintain a translation table. Returns '' when no zoneinfo
    source has the zone; the tracker then falls back to ``utc_offset_s``.
    """
    if not zone_name:
        return 'UTC0'
    data = None
    try:
        import importlib.resources as ir
        data = ir.files('tzdata').joinpath('zoneinfo', *zone_name.split('/')).read_bytes()
    except Exception:
        data = None
    if data is None:
        import zoneinfo
        for base in zoneinfo.TZPATH:
            try:
                with open(os.path.join(base, *zone_name.split('/')), 'rb') as f:
                    data = f.read()
                break
            except OSError:
                continue
    if not data or not data.startswith(b'TZif'):
        return ''
    footer = data.rstrip(b'\n').rsplit(b'\n', 1)[-1].decode('ascii', 'ignore').strip()
    return footer if footer and len(footer) < 64 else ''


def _hw_time_payload(user):
    """Server time + the user's local zone, for the tracker's clock display."""
    from .tz_utils import zone_name_for_user, timezone_for_user
    now = timezone.now()
    zone = zone_name_for_user(user)
    offset = timezone_for_user(user).utcoffset(now.replace(tzinfo=None)) or timedelta(0)
    return {
        'server_time': int(now.timestamp()),
        'tz_name': zone or 'UTC',
        'tz': _posix_tz(zone),
        'utc_offset_s': int(offset.total_seconds()),
    }


def _hw_tracker_from_request(request):
    """The HardwareTracker whose key is in the Bearer header, or None.

    Deliberately not ``get_api_key_user``: that resolves a *user*, and an
    upload has to land on this tracker's own Device no matter which other keys
    the account holds.
    """
    auth = request.META.get('HTTP_AUTHORIZATION') or ''
    if not auth.lower().startswith('bearer '):
        return None
    key = auth[7:].strip()
    if not key:
        return None
    tracker = (
        HardwareTracker.objects.select_related('device', 'api_key', 'user')
        .filter(api_key__key=key, api_key__is_active=True, user__is_active=True)
        .first()
    )
    if tracker:
        now = timezone.now()
        APIKey.objects.filter(pk=tracker.api_key_id).update(last_used=now)
        tracker.last_seen_at = now
    return tracker


def _hw_tracker_payload(t):
    return {
        'id': t.id,
        'name': t.device.name or t.device.device_id,
        'device_id': t.device.device_id,
        'hw_id': t.hw_id,
        'model': t.model,
        'firmware': t.firmware,
        'paired_at': t.paired_at.isoformat() if t.paired_at else None,
        'last_seen_at': t.last_seen_at.isoformat() if t.last_seen_at else None,
        'last_upload_at': t.last_upload_at.isoformat() if t.last_upload_at else None,
        'points_uploaded': t.points_uploaded,
        'status': t.last_status or {},
        'key_active': bool(t.api_key_id and t.api_key and t.api_key.is_active),
    }


@login_required
@require_POST
def hw_pair_start(request):
    """Mint a button sequence for pairing a tracker to the signed-in account."""
    uid = request.user.id
    old = cache.get(f'hwpair:user:{uid}')
    if old:
        cache.delete(f'hwpair:code:{old}')
    cache.delete(f'hwpair:done:{uid}')
    for _ in range(20):
        code = ''.join(secrets.choice(_HW_PAIR_SYMBOLS) for _ in range(_HW_PAIR_LEN))
        # cache.add is the uniqueness check: two accounts pairing at once must
        # never share a code, or one claim would bind to the wrong account.
        if cache.add(f'hwpair:code:{code}', uid, _HW_PAIR_TTL_S):
            cache.set(f'hwpair:user:{uid}', code, _HW_PAIR_TTL_S)
            return JsonResponse({'status': 'ok', 'code': code, 'expires_in': _HW_PAIR_TTL_S})
    return JsonResponse({'error': 'Could not allocate a pairing code, try again.'}, status=503)


@login_required
def hw_pair_status(request):
    """Polled by Settings while the user presses the sequence on the tracker."""
    uid = request.user.id
    done = cache.get(f'hwpair:done:{uid}')
    if done:
        t = (HardwareTracker.objects.select_related('device', 'api_key')
             .filter(id=done, user=request.user).first())
        if t:
            return JsonResponse({'state': 'paired', 'tracker': _hw_tracker_payload(t)})
    if cache.get(f'hwpair:user:{uid}'):
        return JsonResponse({'state': 'waiting'})
    return JsonResponse({'state': 'expired'})


@login_required
@require_POST
def hw_pair_cancel(request):
    uid = request.user.id
    code = cache.get(f'hwpair:user:{uid}')
    if code:
        cache.delete(f'hwpair:code:{code}')
    cache.delete(f'hwpair:user:{uid}')
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@require_POST
def hw_pair_claim(request):
    """The tracker submits the sequence it was given; on a match, it gets a key.

    Public by necessity (the tracker has no credential yet). Re-pairing a board
    that was already paired to this account reuses its Device — so its history
    stays one track — and rotates its key.
    """
    err = _require_json(request)
    if err:
        return err
    if _rate_limited(request, 'hwpair', 20, _HW_PAIR_FAIL_WINDOW_S):
        return JsonResponse({'status': 'error', 'error': 'rate_limited'}, status=429)
    fail_key = 'hwpair:fail:global'
    try:
        if (cache.get(fail_key) or 0) >= _HW_PAIR_FAIL_LIMIT:
            return JsonResponse({'status': 'error', 'error': 'rate_limited'}, status=429)
    except Exception:
        pass
    try:
        data = _json_object(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'error': 'bad_json'}, status=400)

    code = str(data.get('code') or '').strip().upper()
    hw_id = re.sub(r'[^0-9A-Fa-f]', '', str(data.get('hw_id') or '')).upper()
    if not _HW_ID_RE.match(hw_id):
        return JsonResponse({'status': 'error', 'error': 'bad_hw_id'}, status=400)
    uid = None
    if len(code) == _HW_PAIR_LEN and all(c in _HW_PAIR_SYMBOLS for c in code):
        uid = cache.get(f'hwpair:code:{code}')
    if not uid:
        try:
            cache.add(fail_key, 0, _HW_PAIR_FAIL_WINDOW_S)
            cache.incr(fail_key)
        except Exception:
            pass
        return JsonResponse({'status': 'error', 'error': 'bad_code'}, status=404)
    # Single use: burn the code before doing anything else.
    cache.delete(f'hwpair:code:{code}')
    cache.delete(f'hwpair:user:{uid}')

    from django.contrib.auth import get_user_model
    user = get_user_model().objects.filter(id=uid, is_active=True).first()
    if not user:
        return JsonResponse({'status': 'error', 'error': 'bad_code'}, status=404)

    model = str(data.get('model') or '')[:64]
    fw = str(data.get('fw') or '')[:32]
    with transaction.atomic():
        device, _ = Device.objects.get_or_create(
            user=user, device_id=f'hw-{hw_id.lower()}',
            defaults={'name': f'Roamly Tracker {hw_id[-4:]}'},
        )
        tracker = HardwareTracker.objects.filter(user=user, hw_id=hw_id).first()
        if tracker and tracker.api_key_id:
            APIKey.objects.filter(pk=tracker.api_key_id).delete()
        key = APIKey(user=user, name=f'Hardware tracker {hw_id[-4:]}')
        key.save()
        if tracker is None:
            tracker = HardwareTracker(user=user, hw_id=hw_id, device=device)
        tracker.api_key = key
        tracker.model = model
        tracker.firmware = fw
        tracker.last_seen_at = timezone.now()
        tracker.save()
    cache.set(f'hwpair:done:{uid}', tracker.id, _HW_PAIR_TTL_S)
    _log_action(request, 'api_key_create', description=f'Hardware tracker {hw_id[-4:]} paired', user=user)
    return JsonResponse({
        'status': 'ok',
        'api_key': key.key,
        'device_id': device.device_id,
        'name': device.name,
        'max_batch': 100,
        **_hw_time_payload(user),
    })


@csrf_exempt
@require_http_methods(['GET'])
def hw_hello(request):
    """Pre-flight before an upload: is the server up, and does it still know me?

    The tracker calls this before sending anything, so an unpaired key (401) or
    an older server without these endpoints (404) is found out *before* a batch
    is read off flash — never by a failed upload halfway through a backlog.
    """
    tracker = _hw_tracker_from_request(request)
    if not tracker:
        return JsonResponse({'status': 'error', 'error': 'unpaired'}, status=401)
    tracker.save(update_fields=['last_seen_at'])
    return JsonResponse({
        'status': 'ok',
        'device_id': tracker.device.device_id,
        'name': tracker.device.name,
        'max_batch': 100,
        **_hw_time_payload(tracker.user),
    })


def _hw_clean_status(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, types in _HW_STATUS_KEYS.items():
        v = raw.get(k)
        if isinstance(v, bool) and bool not in types:
            continue
        if isinstance(v, types):
            out[k] = v[:32] if isinstance(v, str) else v
    return out


def _hw_parse_point(raw, now_ts):
    """Validate one point. Returns (Location kwargs, None) or (None, reason)."""
    if not isinstance(raw, dict):
        return None, 'not_object'
    try:
        t = int(raw['t'])
        lat = float(raw['lat'])
        lon = float(raw['lon'])
    except (KeyError, TypeError, ValueError):
        return None, 'missing_field'
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None, 'bad_coords'
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None, 'bad_coords'
    # 2020-01-01 .. one day ahead. A GPS that has not yet decoded the date (or
    # a NEO-6 hitting a week-number rollover) reports years like 1999 or 2079;
    # storing those would put a point decades off the timeline for good.
    if t < 1577836800 or t > now_ts + 86400:
        return None, 'bad_time'
    def num(name, lo, hi):
        v = _safe_float(raw.get(name))
        return v if v is not None and math.isfinite(v) and lo <= v <= hi else None
    return {
        'latitude': lat,
        'longitude': lon,
        'timestamp': datetime.fromtimestamp(t, tz=dt_timezone.utc),
        'altitude': num('alt', -1000, 20000),
        'accuracy': num('acc', 0, 100000),
        'speed': num('spd', 0, 400),
        'battery': num('batt', 0, 100),
    }, None


# A NEO-6M at rest reports Doppler speeds of ~0.1-0.5 m/s (0.3-1.5 km/h) that
# are pure noise; stored as-is they read as a crawl on every stationary point.
_HW_SPEED_FLOOR_MPS   = 0.56   # under 2 km/h: always noise
_HW_SPEED_STILL_MPS   = 1.5    # under 5.4 km/h: noise if the position didn't move
_HW_STILL_IMPLIED_MPS = 0.5    # "didn't move": implied speed to each neighbour


def _hw_zero_still_speeds(fields_list):
    """Zero speeds the position itself contradicts. Mutates the dicts in place.

    Walking (~1.3 m/s) moves the fix, so its implied speed to the neighbouring
    points is ~1.3 m/s too and it is left alone; a stationary tracker's Doppler
    jitter is not backed by any movement of the position.
    """
    pts = sorted(fields_list, key=lambda f: f['timestamp'])
    for i, f in enumerate(pts):
        spd = f.get('speed')
        if spd is None or spd == 0:
            continue
        if spd < _HW_SPEED_FLOOR_MPS:
            f['speed'] = 0.0
            continue
        if spd >= _HW_SPEED_STILL_MPS:
            continue
        implied = []
        for j in (i - 1, i + 1):
            if 0 <= j < len(pts):
                dt = abs((pts[j]['timestamp'] - f['timestamp']).total_seconds())
                if 0 < dt <= 300:
                    d = _haversine_km(f['latitude'], f['longitude'],
                                      pts[j]['latitude'], pts[j]['longitude']) * 1000
                    implied.append(d / dt)
        if implied and max(implied) < _HW_STILL_IMPLIED_MPS:
            f['speed'] = 0.0


@csrf_exempt
@require_POST
def hw_upload(request):
    """Accept a batch of stored points and say exactly which ones are now safe.

    The tracker deletes a point from its flash only when its ``seq`` comes back
    in ``confirmed`` — and ``confirmed`` is built by reading rows back out of
    the database after the insert, not from ``bulk_create``'s return value,
    which with ``ignore_conflicts`` returns every object whether or not it was
    written. A re-sent point (the tracker lost the previous response) is
    confirmed by the same read-back, so retries are idempotent.

    ``rejected`` points are ones no retry can fix (impossible coordinates or
    time); the tracker moves those to a quarantine file rather than deleting
    them, so nothing is silently lost on either side.
    """
    err = _require_json(request)
    if err:
        return err
    tracker = _hw_tracker_from_request(request)
    if not tracker:
        return JsonResponse({'status': 'error', 'error': 'unpaired'}, status=401)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'error': 'bad_json'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'status': 'error', 'error': 'bad_json'}, status=400)
    points = data.get('points') or []
    if not isinstance(points, list):
        return JsonResponse({'status': 'error', 'error': 'bad_points'}, status=400)
    if len(points) > _HW_MAX_BATCH:
        return JsonResponse({'status': 'error', 'error': 'batch_too_large', 'max_batch': _HW_MAX_BATCH}, status=413)

    device = tracker.device
    now_ts = int(time.time())
    rejected = []
    wanted = {}          # seq -> (timestamp, lat, lon)
    to_create = []
    parsed = []
    for raw in points:
        seq = raw.get('seq') if isinstance(raw, dict) else None
        if not isinstance(seq, int):
            continue     # without a seq the tracker could not act on any answer
        fields, reason = _hw_parse_point(raw, now_ts)
        if reason:
            rejected.append({'seq': seq, 'reason': reason})
            continue
        parsed.append((seq, fields))
    _hw_zero_still_speeds([f for _, f in parsed])
    for seq, fields in parsed:
        wanted[seq] = (fields['timestamp'], round(fields['latitude'], 7), round(fields['longitude'], 7))
        loc = Location(device=device, **fields)
        # bulk_create bypasses Location.save(), which is what fills the PostGIS
        # column — see push_location_batch.
        if HAS_POSTGIS and Point:
            loc.location = Point(fields['longitude'], fields['latitude'], srid=4326)
        to_create.append(loc)

    hw_dupes = _already_stored(to_create) if to_create else 0
    if to_create:
        try:
            Location.objects.bulk_create(to_create, ignore_conflicts=True)
        except Exception:
            logger.exception('hw_upload bulk_create failed; falling back to per-row')
            for loc in to_create:
                try:
                    with transaction.atomic():
                        loc.save()
                except Exception:
                    pass   # the read-back below decides; an unsaved row is simply not confirmed

    confirmed = []
    if wanted:
        present = {
            (ts, round(lat, 7), round(lon, 7))
            for ts, lat, lon in Location.objects.filter(
                device=device, timestamp__in={v[0] for v in wanted.values()},
            ).values_list('timestamp', 'latitude', 'longitude')
        }
        confirmed = sorted(seq for seq, key in wanted.items() if key in present)

    if to_create:
        # Glitch clusters, over this batch plus enough history to see the track
        # it left from (the run may have started in the previous batch).
        try:
            first = min(l.timestamp for l in to_create)
            last = max(l.timestamp for l in to_create)
            _flag_glitch_clusters([device.id], first - timedelta(seconds=_CLUSTER_MAX_SPAN_S), last)
        except Exception:
            logger.exception('hw_upload: cluster flagging failed')   # never fails an upload
        ensure_auto_geocode(tracker.user_id)
        newest = max(to_create, key=lambda l: l.timestamp)
        ensure_family_geofence_check(
            tracker.user_id, [(device.device_id, newest.latitude, newest.longitude, newest.timestamp)])
        _bust_user_cache(tracker.user_id)

    status = _hw_clean_status(data.get('status'))
    if status:
        tracker.last_status = status
        if status.get('fw'):
            tracker.firmware = status['fw']
    tracker.last_upload_at = timezone.now()
    tracker.points_uploaded = (tracker.points_uploaded or 0) + len(confirmed)
    tracker.save(update_fields=['last_status', 'firmware', 'last_upload_at',
                                'points_uploaded', 'last_seen_at'])
    oldest, newest = _upload_span(to_create)
    _note_upload(request, user_id=tracker.user_id, devices=device.device_id, submitted=len(points),
                 stored=None if hw_dupes is None else max(0, len(confirmed) - hw_dupes),
                 duplicates=hw_dupes, rejected=len(rejected), oldest=oldest, newest=newest)
    return JsonResponse({
        'status': 'ok',
        'batch_id': data.get('batch_id'),
        'received': len(points),
        'confirmed': confirmed,
        'rejected': rejected,
    })


@login_required
def hw_trackers_api(request):
    trackers = (HardwareTracker.objects.filter(user=request.user)
                .select_related('device', 'api_key'))
    return JsonResponse({'trackers': [_hw_tracker_payload(t) for t in trackers]})


@login_required
@require_POST
def hw_tracker_rename(request, tracker_id):
    t = get_object_or_404(HardwareTracker.objects.select_related('device'), id=tracker_id, user=request.user)
    try:
        name = str(json.loads(request.body.decode('utf-8')).get('name') or '').strip()[:100]
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not name:
        return JsonResponse({'error': 'Name required'}, status=400)
    t.device.name = name
    t.device.save(update_fields=['name'])
    _bust_user_cache(request.user.id)
    return JsonResponse({'status': 'ok'})


@login_required
@require_POST
def hw_tracker_unpair(request, tracker_id):
    """Revoke the tracker's key. Its Device and every point it uploaded stay."""
    t = get_object_or_404(HardwareTracker, id=tracker_id, user=request.user)
    if t.api_key_id:
        APIKey.objects.filter(pk=t.api_key_id).delete()
    hw = t.hw_id
    t.delete()
    _log_action(request, 'api_key_delete', description=f'Hardware tracker {hw[-4:]} unpaired')
    return JsonResponse({'status': 'ok'})
