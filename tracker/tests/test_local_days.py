"""Day buckets and "today" follow the user's zone, not UTC."""
import json
from datetime import datetime, timezone as dt_tz

import pytest
from django.utils import timezone

from tracker.models import Device, Location
from tracker.views import _group_by_day

pytestmark = pytest.mark.django_db


def test_search_days_are_local_days(django_user_model):
    u = django_user_model.objects.create_user('nyc', password='pw-123456')
    d = Device.objects.create(user=u, device_id='p')
    # 22:00 in New York on May 1 is already May 2 in UTC.
    Location.objects.create(device=d, latitude=40.7, longitude=-74.0,
                            timestamp=datetime(2024, 5, 2, 2, 0, tzinfo=dt_tz.utc))
    with timezone.override('America/New_York'):
        days = _group_by_day(Location.objects.filter(device=d))
    assert [row['date'] for row in days] == ['2024-05-01']


def test_flagged_day_window_is_the_local_day(rf, django_user_model):
    from tracker.views import flagged_locations_api
    u = django_user_model.objects.create_user('nyc2', password='pw-123456')
    d = Device.objects.create(user=u, device_id='p')
    Location.objects.create(device=d, latitude=40.7, longitude=-74.0, flag='suspect',
                            timestamp=datetime(2024, 5, 2, 2, 0, tzinfo=dt_tz.utc))
    req = rf.get('/api/diagnostics/flagged/', {'date': '2024-05-01'})
    req.user = u
    with timezone.override('America/New_York'):
        data = json.loads(flagged_locations_api(req).content)
    assert len(data['flagged']) == 1
