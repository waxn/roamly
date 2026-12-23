"""Photos on a recorded activity: add, caption, remove.

The files live under ``activities/`` in MEDIA_ROOT and /media/ serves them to the
activity's owner only (views._media_allowed). A public activity link serves them
through its own route instead (activity_share.py), so no /media/ URL is ever
handed to a viewer.
"""
import json

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Max
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import views
from .image_utils import ImageTooLarge, UnsupportedImage
from .media_cleanup import delete_file
from .models import Activity, ActivityPhoto

MAX_PHOTOS = 30
MAX_BYTES = 15 * 1024 * 1024
CAPTION_MAX = 300


def photo_payload(p):
    """One photo, for its owner."""
    return {
        'id': p.id,
        'url': p.image.url,
        'thumbnail': (p.thumbnail or p.image).url,
        'caption': p.caption,
    }


def photos_payload(act):
    return [photo_payload(p) for p in act.photos.all()]


def delete_photo_files(photo):
    """The two files behind ``photo``. Call after its row is gone."""
    delete_file(photo.image)
    delete_file(photo.thumbnail)


@login_required
@csrf_exempt
@require_http_methods(['POST'])
def activity_photos_api(request, activity_id):
    """Add photos (multipart ``photos``, one or more). Each is turned upright, resized
    and re-encoded, which drops its metadata, GPS included. One that cannot be used
    is reported in ``rejected`` and does not stop the others."""
    err = views._require_api_intent(request)
    if err:
        return err
    act = views._get_activity(request, activity_id)
    if not act:
        return JsonResponse({'error': 'Not found'}, status=404)
    uploads = request.FILES.getlist('photos')
    if not uploads:
        return JsonResponse({'error': 'No photo was sent'}, status=400)
    from .trip_blog import process_photo

    created, rejected = [], []
    room = MAX_PHOTOS - act.photos.count()
    for f in uploads:
        reason = None
        if len(created) >= room:
            reason = f'An activity can have {MAX_PHOTOS} photos'
        elif f.size > MAX_BYTES:
            reason = 'Larger than 15 MB'
        else:
            try:
                full, thumb, _w, _h, _exif = process_photo(f)
            except (ImageTooLarge, UnsupportedImage) as exc:
                reason = str(exc)
            except Exception:
                reason = 'Not a photo Roamly can read'
        if reason is None:
            with transaction.atomic():
                # Uploads of one activity take turns, so two at once cannot
                # both slip under the limit or land on the same position.
                Activity.objects.select_for_update().get(pk=act.pk)
                if act.photos.count() >= MAX_PHOTOS:
                    reason = f'An activity can have {MAX_PHOTOS} photos'
                else:
                    last = act.photos.aggregate(m=Max('order'))['m']
                    created.append(ActivityPhoto.objects.create(
                        activity=act, image=full, thumbnail=thumb,
                        order=0 if last is None else last + 1))
        if reason:
            rejected.append({'name': f.name, 'error': reason})
    if not created:
        return JsonResponse({'error': rejected[0]['error'], 'rejected': rejected}, status=400)
    return JsonResponse({'status': 'ok', 'photos': [photo_payload(p) for p in created],
                         'rejected': rejected})


def _own_photo(request, photo_id):
    return ActivityPhoto.objects.filter(pk=photo_id, activity__user=request.user).first()


@login_required
@csrf_exempt
@require_http_methods(['POST'])
def activity_photo_update_api(request, photo_id):
    """Change a photo's caption."""
    err = views._require_api_intent(request) or views._require_json(request)
    if err:
        return err
    photo = _own_photo(request, photo_id)
    if not photo:
        return JsonResponse({'error': 'Not found'}, status=404)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get('caption'), str):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    photo.caption = data['caption'].replace('\x00', '').strip()[:CAPTION_MAX]
    photo.save(update_fields=['caption'])
    return JsonResponse({'status': 'ok', 'photo': photo_payload(photo)})


@login_required
@csrf_exempt
@require_http_methods(['POST', 'DELETE'])
def activity_photo_delete_api(request, photo_id):
    err = views._require_api_intent(request)
    if err:
        return err
    photo = _own_photo(request, photo_id)
    if not photo:
        return JsonResponse({'error': 'Not found'}, status=404)
    photo.delete()
    delete_photo_files(photo)
    return JsonResponse({'status': 'ok'})
