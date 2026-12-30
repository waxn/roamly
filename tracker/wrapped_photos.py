"""The year's photos for Roamly Wrapped: a spread of the user's own pictures.

Only pictures the user added themself count: their journal, their recorded
activities, their posts on a trip blog, and their notes and places on an
adventure. Another member's photo of the same trip never appears.

``/media/`` still decides who may load each file. Journal photos carry
``src='journal'`` so ``wrapped_api`` can leave them out while Journals is locked
(the payload is cached, the lock is per browser, so that is decided per request).
"""
from collections import defaultdict
from datetime import datetime

from django.utils import timezone

MAX_PHOTOS = 36
_PER_DAY = 3


def _item(src, image, thumb, ep, caption='', place='', lat=None, lon=None, fav=False):
    return {'src': src, 'url': image.url, 'thumb': (thumb or image).url, 'at': int(ep),
            'caption': (caption or '').strip()[:120], 'place': (place or '').strip()[:80],
            'lat': lat, 'lon': lon, 'fav': bool(fav)}


def _noon(day):
    from .tz_utils import aware_local
    return aware_local(datetime(day.year, day.month, day.day, 12)).timestamp()


def _candidates(user, start, end):
    from .models import (ActivityPhoto, AdventureBlurbPhoto, AdventureDayPhoto, JournalPhoto,
                         TripPostMedia)
    d0, d1 = start.date(), end.date()

    for p in (JournalPhoto.objects.filter(entry__user=user, entry__date__gte=d0, entry__date__lt=d1)
              .select_related('entry')):
        e = p.entry
        yield _item('journal', p.image, p.thumbnail, _noon(e.date), p.caption or e.title,
                    e.location_name, e.pin_latitude, e.pin_longitude, e.is_favorite)
    for p in (ActivityPhoto.objects.filter(activity__user=user, activity__start_time__gte=start,
                                           activity__start_time__lt=end).select_related('activity')):
        yield _item('activity', p.image, p.thumbnail, p.activity.start_time.timestamp(),
                    p.caption or p.activity.title)
    for p in (TripPostMedia.objects.filter(post__author=user, post__published=True, media_type='image',
                                           post__taken_at__gte=start, post__taken_at__lt=end)
              .exclude(image='').select_related('post')):
        t = p.post
        yield _item('trip', p.image, p.thumbnail, t.taken_at.timestamp(), t.text,
                    t.place_name or t.city, t.latitude, t.longitude)
    for p in (AdventureDayPhoto.objects.filter(day_note__author=user, media_type='image',
                                               day_note__date__gte=d0, day_note__date__lt=d1)
              .exclude(image='').select_related('day_note__place')):
        n = p.day_note
        yield _item('adventure', p.image, p.thumbnail, _noon(n.date), n.title,
                    n.place.title if n.place else '',
                    n.place.latitude if n.place else None, n.place.longitude if n.place else None)
    for p in (AdventureBlurbPhoto.objects.filter(blurb__author=user, media_type='image',
                                                 blurb__created_at__gte=start, blurb__created_at__lt=end)
              .exclude(image='').select_related('blurb')):
        b = p.blurb
        yield _item('adventure', p.image, p.thumbnail, b.created_at.timestamp(), b.title,
                    b.location_name, b.latitude, b.longitude)


def collect(user, start, end, where, trips=()):
    """``{'total': n, 'items': [...]}``: at most ``MAX_PHOTOS``, spread over the year.

    A photo without a position takes the user's own at that moment, from
    ``where`` (wrapped_journey). Each gets ``trip``, the index of the chapter it
    was taken on, or None.
    """
    items = sorted(_candidates(user, start, end), key=lambda p: p['at'])
    total = len(items)
    per_day = defaultdict(list)
    for p in items:
        per_day[timezone.localtime(datetime.fromtimestamp(p['at'], tz=start.tzinfo)).date()].append(p)
    picked = []
    for day in sorted(per_day):
        picked += sorted(per_day[day], key=lambda p: not p['fav'])[:_PER_DAY]
    if len(picked) > MAX_PHOTOS:
        favs = [p for p in picked if p['fav']][:MAX_PHOTOS // 2]
        rest = [p for p in picked if not p['fav']]
        want = MAX_PHOTOS - len(favs)
        if len(rest) > want:
            rest = [rest[int(i * len(rest) / want)] for i in range(want)]
        picked = sorted(favs + rest, key=lambda p: p['at'])
    for p in picked:
        if p['lat'] is None or p['lon'] is None or not p['place']:
            at = where(p['at'])
            if at:
                if p['lat'] is None or p['lon'] is None:
                    p['lat'], p['lon'] = round(at[0], 4), round(at[1], 4)
                p['place'] = p['place'] or at[2]
        p['date'] = timezone.localtime(datetime.fromtimestamp(p['at'], tz=start.tzinfo)).date().isoformat()
        p['trip'] = next((i for i, t in enumerate(trips)
                          if t['start'] - 43200 <= p['at'] <= t['end'] + 43200), None)
    return {'total': total, 'items': picked}
