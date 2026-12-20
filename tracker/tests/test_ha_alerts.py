"""Backup-server alert emails (tracker/ha/alerts.py): each problem is emailed
once when it opens, reminded about, and its recovery emailed once."""
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.utils import timezone

from tracker.ha import alerts
from tracker.models import HANodeConfig, UserProfile

pytestmark = pytest.mark.django_db


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(alerts, '_send', lambda subject, body, kind: out.append((kind, subject, body)) or True)
    return out


def test_a_problem_is_emailed_once_then_reminded(sent):
    assert alerts.raise_alert('x', 'Broken', 'details') == 'problem'
    assert alerts.raise_alert('x', 'Broken', 'details') is None
    assert [k for k, *_ in sent] == ['problem']
    # Pretend the last email went out long ago.
    cfg = HANodeConfig.load()
    a = cfg.alerts
    a['x']['sent'] = (timezone.now() - timedelta(hours=13)).isoformat()
    HANodeConfig.objects.filter(pk=1).update(alerts=a)
    assert alerts.raise_alert('x', 'Broken', 'details') == 'reminder'


def test_recovery_is_emailed_only_for_an_open_problem(sent):
    assert alerts.clear_alert('x', 'Fixed') is False
    alerts.raise_alert('x', 'Broken', 'details')
    assert alerts.clear_alert('x', 'Fixed') is True
    assert [k for k, *_ in sent] == ['problem', 'resolved']
    assert 'x' not in alerts.open_alerts()


def test_events_have_a_cooldown(sent):
    assert alerts.event('Took over', 'b', key='promoted') is True
    assert alerts.event('Took over', 'b', key='promoted') is False
    assert alerts.event('Took over', 'b', key='promoted', cooldown=timedelta(0)) is True
    # Event cooldown markers are not open problems.
    assert alerts.open_alerts() == {}


def test_recipients_are_the_admin_accounts():
    a = User.objects.create_user('admin1', email='a@example.com')
    UserProfile.objects.update_or_create(user=a, defaults={'is_admin': True})
    b = User.objects.create_user('user1', email='b@example.com')
    UserProfile.objects.get_or_create(user=b)
    c = User.objects.create_user('admin2', email='')
    UserProfile.objects.update_or_create(user=c, defaults={'is_admin': True})
    assert alerts.recipients() == ['a@example.com']


def test_the_test_button_reports_missing_smtp(settings):
    settings.EMAIL_ENABLED = False
    ok, msg = alerts.send_test()
    assert ok is False and 'EMAIL_HOST' in msg


def test_the_test_button_sends(settings):
    settings.EMAIL_ENABLED = True
    a = User.objects.create_user('admin1', email='a@example.com')
    UserProfile.objects.update_or_create(user=a, defaults={'is_admin': True})
    ok, _ = alerts.send_test()
    assert ok is True
    assert len(mail.outbox) == 1 and 'Test alert' in mail.outbox[0].subject
