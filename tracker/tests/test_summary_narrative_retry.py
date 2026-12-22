"""A scheduled recap whose AI narrative fails is held and tried again.

The provider is often briefly unreachable at midnight, when the daily recap is
due, and mailing the generic line then wasted the day's recap. The scheduler now
leaves the cursor alone so the next hourly sweep retries, and only falls back to
the generic line once ``NARRATIVE_RETRY_WINDOW`` has passed since the boundary.
"""
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from tracker import ai_tasks, summary_email_tasks as s
from tracker.models import SummaryEmailLog, UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture
def profile(django_user_model):
    u = django_user_model.objects.create_user('linus', email='l@example.com', password='pw-123456')
    p, _ = UserProfile.objects.get_or_create(user=u)
    p.summary_daily = True
    p.save(update_fields=['summary_daily'])
    return p


def _patches(narrative):
    overview = {'total_points': 5, 'cities': 1, 'states': 1, 'countries': 1}
    return [
        mock.patch.object(s.email_utils, 'email_enabled', return_value=True),
        mock.patch.object(UserProfile, 'ai_configured', new_callable=mock.PropertyMock, return_value=True),
        mock.patch('tracker.views._compute_overview_from_qs', return_value=overview),
        mock.patch('tracker.views._compute_distance_from_qs',
                   return_value={'distances': [1.0], 'total_km': 1.0}),
        mock.patch.object(s, '_period_visits', return_value=[]),
        mock.patch.object(s, '_top_cities', return_value=[]),
        mock.patch.object(s, '_narrative', return_value=narrative),
        mock.patch.object(s.email_utils, '_send', return_value=True),
    ]


def _run(profile, narrative, hours_after_boundary):
    """One scheduled pass for ``profile``, ``hours_after_boundary`` into the day."""
    real_localtime = timezone.localtime
    boundary = s._local_midnight(timezone.localtime().date())
    now = boundary + timedelta(hours=hours_after_boundary)
    ps = _patches(narrative) + [
        mock.patch.object(s.timezone, 'localtime',
                          side_effect=lambda *a, **k: real_localtime(*a, **k) if a else real_localtime(now)),
        mock.patch.object(s, 'user_timezone', return_value=mock.MagicMock()),
    ]
    for p in ps:
        p.start()
    try:
        s._process_user(profile.user_id, only_period='daily')
    finally:
        for p in reversed(ps):
            p.stop()
    profile.refresh_from_db()
    return boundary


def test_failed_narrative_is_held_and_cursor_left(profile):
    _run(profile, None, hours_after_boundary=0.3)
    assert not SummaryEmailLog.objects.exists()
    assert profile.summary_last_daily is None


def test_retry_sends_once_the_provider_answers(profile):
    _run(profile, None, hours_after_boundary=0.3)
    boundary = _run(profile, ['You went to the library.'], hours_after_boundary=1.3)
    log = SummaryEmailLog.objects.get()
    assert 'You went to the library.' in log.body_text
    assert profile.summary_last_daily == boundary


def test_generic_line_once_the_window_runs_out(profile):
    hours = s.NARRATIVE_RETRY_WINDOW.total_seconds() / 3600 + 0.5
    boundary = _run(profile, None, hours_after_boundary=hours)
    log = SummaryEmailLog.objects.get()
    assert "Here's a look back at your day on Roamly." in log.body_text
    assert profile.summary_last_daily == boundary


def test_test_send_never_waits(profile):
    """The Settings test button (force, no stamp) mails the generic line at once."""
    ps = _patches(None)
    for p in ps:
        p.start()
    try:
        s._process_user(profile.user_id, only_period='daily', force=True, stamp=False, allow_empty=True)
    finally:
        for p in reversed(ps):
            p.stop()
    log = SummaryEmailLog.objects.get()
    assert log.is_test and "Here's a look back" in log.body_text


def test_narrative_returns_none_on_provider_error(profile):
    with mock.patch.object(ai_tasks, '_provider_chat', side_effect=ai_tasks.AIProviderError('down')):
        assert s._narrative(profile, 'daily', 'day', {'from': '2026-12-20'}, timeline=['x']) is None


def test_narrative_returns_none_on_empty_reply(profile):
    reply = {'choices': [{'message': {'content': '  '}}]}
    with mock.patch.object(ai_tasks, '_provider_chat', return_value=reply):
        assert s._narrative(profile, 'daily', 'day', {'from': '2026-12-20'}, timeline=['x']) is None
