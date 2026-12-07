"""/media/ serves a file only to people allowed to see the rows naming it."""
import json
import os
from datetime import date, datetime, timezone as dt_tz

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import trip_blog as tb
from tracker.models import (
    Adventure, AdventureBlurb, AdventureBlurbPhoto, AdventureMember, Device, Flight,
    JournalEntry, JournalPhoto, TripBlog, TripBlogMember, TripPost, TripPostMedia,
    TripShareLink, TripShareUse, UserProfile,
)
from tracker.views import signed_media_url

pytestmark = pytest.mark.django_db

WHEN = datetime(2024, 5, 1, 12, 0, tzinfo=dt_tz.utc)


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    cache.clear()


def _file(settings, name, content=b'0123456789'):
    path = os.path.join(settings.MEDIA_ROOT, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as fh:
        fh.write(content)
    return name


def _get(client, name, **extra):
    r = client.get(f'/media/{name}', **extra)
    body = b''.join(r.streaming_content) if r.streaming else r.content
    return r.status_code, body


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user('owner', password='pw-123456')


@pytest.fixture
def stranger(django_user_model):
    return django_user_model.objects.create_user('stranger', password='pw-123456')


def test_journal_photo_and_boarding_pass_are_owner_only(client, settings, owner, stranger):
    name = _file(settings, 'journals/abc.jpg')
    entry = JournalEntry.objects.create(user=owner, date=date(2024, 5, 1))
    JournalPhoto.objects.create(entry=entry, image=name)
    bp = _file(settings, 'boarding_passes/0123456789ab.jpg')
    Flight.objects.create(user=owner, flight_number='LH1', date=date(2024, 5, 1),
                          dep_iata='FRA', arr_iata='MUC', boarding_pass_image=bp)
    for target in (name, bp):
        assert _get(client, target)[0] == 404
        client.force_login(stranger)
        assert _get(client, target)[0] == 404
        client.force_login(owner)
        assert _get(client, target) == (200, b'0123456789')
        client.logout()


def test_profile_pictures_stay_public(client, settings, owner):
    name = _file(settings, 'profiles/me.jpg')
    UserProfile.objects.create(user=owner, profile_picture=name)
    status, _ = _get(client, name)
    assert status == 200


def test_unreferenced_upload_chunks_and_traversal_are_404(client, settings, owner):
    client.force_login(owner)
    assert _get(client, _file(settings, 'journals/orphan.jpg'))[0] == 404
    assert _get(client, _file(settings, 'tripblog/uploads/x.part'))[0] == 404
    assert client.get('/media/../manage.py').status_code == 404


def _adventure(owner, settings, **kw):
    device = Device.objects.create(user=owner, device_id='p1')
    adv = Adventure.objects.create(device=device, name='Alps', creator=owner,
                                   start_time=WHEN, end_time=WHEN, **kw)
    blurb = AdventureBlurb.objects.create(adventure=adv, author=owner, title='Hut', text='')
    name = _file(settings, 'adventures/blurbs/hut.jpg')
    AdventureBlurbPhoto.objects.create(blurb=blurb, image=name)
    return adv, name


def test_adventure_media_follows_membership_and_public_pin(client, settings, owner, stranger, django_user_model):
    adv, name = _adventure(owner, settings)
    friend = django_user_model.objects.create_user('friend', password='pw-123456')
    AdventureMember.objects.create(adventure=adv, user=friend, role='member')
    assert _get(client, name)[0] == 404
    client.force_login(stranger)
    assert _get(client, name)[0] == 404
    client.force_login(friend)
    assert _get(client, name)[0] == 200
    client.logout()

    # Public without a PIN: anyone. With a PIN: once unlocked.
    Adventure.objects.filter(pk=adv.pk).update(public_slug='alps')
    assert _get(client, name)[0] == 200
    client.force_login(owner)
    client.post(f'/api/trips/{adv.id}/update/', content_type='application/json',
                data=json.dumps({'access_pin': '4321'}))
    client.logout()
    cache.clear()
    assert _get(client, name)[0] == 404
    client.post('/api/trip/alps/verify-pin/', content_type='application/json',
                data=json.dumps({'pin': '4321'}))
    assert _get(client, name)[0] == 200


def test_trip_blog_media_needs_membership_or_an_active_link(client, settings, owner, stranger):
    blog = TripBlog.objects.create(name='T', creator=owner, start_date=date(2024, 5, 1))
    TripBlogMember.objects.create(blog=blog, user=owner, role='owner', accepted_at=timezone.now())
    post = TripPost.objects.create(blog=blog, author=owner, text='x', taken_at=WHEN,
                                   local_date=date(2024, 5, 1), published=True)
    draft = TripPost.objects.create(blog=blog, author=owner, text='y', taken_at=WHEN,
                                    local_date=date(2024, 5, 1), published=False)
    pub = _file(settings, 'tripblog/photos/pub.jpg')
    hidden = _file(settings, 'tripblog/photos/draft.jpg')
    TripPostMedia.objects.create(post=post, image=pub)
    TripPostMedia.objects.create(post=draft, image=hidden)

    client.force_login(owner)
    assert _get(client, pub)[0] == 200 and _get(client, hidden)[0] == 200
    client.logout()
    assert _get(client, pub)[0] == 404

    link = TripShareLink.objects.create(blog=blog)
    raw = tb.new_viewer_raw()
    TripShareUse.objects.create(link=link, viewer_key=tb.viewer_hash(raw))
    client.cookies[tb.VIEWER_COOKIE] = raw
    assert _get(client, pub)[0] == 200
    assert _get(client, hidden)[0] == 404
    TripShareLink.objects.filter(pk=link.pk).update(revoked_at=timezone.now())
    cache.clear()
    assert _get(client, pub)[0] == 404

    # A digest email's signed URL needs no session at all.
    client.cookies.clear()
    url = signed_media_url(pub)
    assert client.get(url).status_code == 200
    assert client.get(url.replace('sig=', 'sig=x')).status_code == 404


def test_byte_ranges(client, settings, owner):
    name = _file(settings, 'profiles/v.jpg', b'abcdefghij')
    r = client.get(f'/media/{name}', HTTP_RANGE='bytes=2-4')
    assert r.status_code == 206 and b''.join(r.streaming_content) == b'cde'
    assert r['Content-Range'] == 'bytes 2-4/10' and r['Content-Length'] == '3'
    r = client.get(f'/media/{name}', HTTP_RANGE='bytes=-3')
    assert r.status_code == 206 and b''.join(r.streaming_content) == b'hij'
    r = client.get(f'/media/{name}', HTTP_RANGE='bytes=7-')
    assert b''.join(r.streaming_content) == b'hij'
    r = client.get(f'/media/{name}', HTTP_RANGE='bytes=10-')
    assert r.status_code == 416 and r['Content-Range'] == 'bytes */10'
    r = client.get(f'/media/{name}', HTTP_RANGE='bytes=0-1,4-5')
    assert r.status_code == 200 and b''.join(r.streaming_content) == b'abcdefghij'
    r = client.head(f'/media/{name}')
    assert r.status_code == 200 and r['Content-Length'] == '10' and r['Accept-Ranges'] == 'bytes'
    assert r['Content-Type'] == 'image/jpeg' and r['X-Content-Type-Options'] == 'nosniff'


def test_signed_urls_expire_and_cover_one_path(client, settings, owner, monkeypatch):
    """A signed URL carries its own timestamp and stops working after
    MEDIA_SIG_MAX_AGE_S; it never opens a different file."""
    import time as real_time
    from types import SimpleNamespace
    from django.core import signing
    from tracker import views

    entry = JournalEntry.objects.create(user=owner, date=date(2024, 5, 1))
    name = _file(settings, 'journals/sig.jpg')
    other = _file(settings, 'journals/other.jpg')
    JournalPhoto.objects.create(entry=entry, image=name)
    JournalPhoto.objects.create(entry=entry, image=other)
    url = signed_media_url(name)
    assert client.get(url).status_code == 200
    assert client.get(url.replace(name, other)).status_code == 404

    later = real_time.time() + views.MEDIA_SIG_MAX_AGE_S + 60
    monkeypatch.setattr(signing, 'time', SimpleNamespace(time=lambda: later))
    assert client.get(url).status_code == 404


def test_old_untimed_signatures_still_open_email_images_only(client, settings, owner):
    """Digest mails sent before signatures carried a timestamp keep their
    pictures, but an untimed signature opens nothing outside those folders."""
    from django.core.signing import Signer

    def legacy(n):
        return f'/media/{n}?sig=' + Signer(salt='roamly.media').signature(n)

    blog = TripBlog.objects.create(name='T', creator=owner, start_date=date(2024, 5, 1))
    post = TripPost.objects.create(blog=blog, author=owner, text='x', taken_at=WHEN,
                                   local_date=date(2024, 5, 1), published=True)
    thumb = _file(settings, 'tripblog/photos/thumbs/t.jpg')
    video = _file(settings, 'tripblog/videos/v.mp4')
    TripPostMedia.objects.create(post=post, image=_file(settings, 'tripblog/photos/t.jpg'), thumbnail=thumb)
    TripPostMedia.objects.create(post=post, media_type='video', video=video)
    entry = JournalEntry.objects.create(user=owner, date=date(2024, 5, 1))
    journal = _file(settings, 'journals/j.jpg')
    JournalPhoto.objects.create(entry=entry, image=journal)

    assert client.get(legacy(thumb)).status_code == 200
    assert client.get(legacy(video)).status_code == 404
    assert client.get(legacy(journal)).status_code == 404


def _session_free(url):
    """Fetch as the phone's external video player would: no session, no cookie."""
    from django.test import Client
    return Client().get(url).status_code


def test_api_video_urls_play_without_a_session(client, settings, owner):
    """The app hands a video URL to the phone's own player, which sends no
    session: the URL an authorized API response carries must work on its own,
    while the bare path still needs the session."""
    # Trip blog: the feed a member reads.
    blog = TripBlog.objects.create(name='T', creator=owner, start_date=date(2024, 5, 1))
    TripBlogMember.objects.create(blog=blog, user=owner, role='owner', accepted_at=timezone.now())
    post = TripPost.objects.create(blog=blog, author=owner, text='x', taken_at=WHEN,
                                   local_date=date(2024, 5, 1), published=True)
    clip = _file(settings, 'tripblog/videos/clip.mp4')
    TripPostMedia.objects.create(post=post, media_type='video', video=clip, status='ready')
    # Adventure: a private adventure's blurb video, read through the detail API.
    adv, _ = _adventure(owner, settings)
    vid = _file(settings, 'adventures/blurbs/videos/hut.mp4')
    AdventureBlurbPhoto.objects.create(blurb=adv.blurbs.get(), media_type='video', video=vid)

    client.force_login(owner)
    feed = client.get(f'/api/tripblog/{blog.id}/feed/').json()
    blog_url = next(m['url'] for d in feed['days'] for p in d['posts'] for m in p['media'] if m['type'] == 'video')
    detail = client.get(f'/api/trips/{adv.id}/').json()
    adv_media = next(m for m in detail['photos'].values() if m['type'] == 'video')
    assert adv_media['url'] == adv_media['video']

    for url, name in ((blog_url, clip), (adv_media['url'], vid)):
        assert url.startswith(f'/media/{name}?sig=')
        assert _session_free(url) == 200
        assert _session_free(f'/media/{name}') == 404
