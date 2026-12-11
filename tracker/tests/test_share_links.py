"""Location share links are built from the address the owner is using.

They used settings.SITE_URL, which only request-less code (emails) should use.
An install whose .env still carried a placeholder handed out links to
https://example.com/share/... while every other copyable link on the page
(adventure invites, the GPSLogger URL) used the real address.
"""
import pytest
from django.test import override_settings

from tracker.models import LocationShare, UserProfile

pytestmark = pytest.mark.django_db


@override_settings(SITE_URL='https://example.com', ALLOWED_HOSTS=['roamly.test'])
def test_share_url_uses_the_request_host(client, django_user_model):
    u = django_user_model.objects.create_user('sharer', password='pw-123456')
    UserProfile.objects.get_or_create(user=u)
    LocationShare.objects.create(user=u, token='tok-abc', label='Mum')
    client.force_login(u)
    r = client.get('/api/shares/', HTTP_HOST='roamly.test')
    assert r.status_code == 200
    (share,) = r.json()['shares']
    assert share['url'] == 'http://roamly.test/share/tok-abc/'
