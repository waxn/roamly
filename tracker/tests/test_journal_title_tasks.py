"""Nightly journal titles: written ahead for untitled days, never over a title, opt-in, bounded."""
import json
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracker import ai_tasks, journal_title_tasks as jt
from tracker.models import JournalEntry, UserProfile

pytestmark = pytest.mark.django_db

NIGHT = datetime(2026, 6, 20, 1, 30, tzinfo=dt_timezone.utc)     # inside the window
NOON = datetime(2026, 6, 20, 12, 0, tzinfo=dt_timezone.utc)      # outside it


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(timezone, 'now', lambda: NIGHT)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(django_user_model):
    u = django_user_model.objects.create_user('nora', password='pw-123456')
    UserProfile.objects.update_or_create(user=u, defaults={
        'ai_ask_enabled': True, 'ai_base_url': 'https://llm.example/v1', 'ai_api_key': 'k',
        'ai_model': 'm', 'journal_auto_title': True})
    return u


@pytest.fixture
def provider(monkeypatch):
    class P:
        calls = []
        reply = json.dumps({'title': 'Rain and soup', 'emoji': 'x'})
        error = None

    P.calls = []

    def chat(profile, messages, tools=None):
        P.calls.append(messages)
        if P.error:
            raise P.error
        return {'choices': [{'message': {'content': P.reply}}]}

    monkeypatch.setattr(ai_tasks, '_provider_chat', chat)
    return P


def _entry(user, day, **kw):
    kw.setdefault('body', 'Walked to the harbour, had soup.')
    e = JournalEntry.objects.create(user=user, date=day, **kw)
    return e


def _profile(user):
    return UserProfile.objects.get(user=user)


def _today():
    return timezone.localtime().date()


def test_titles_yesterday_and_today(user, provider):
    y = _entry(user, _today() - timedelta(days=1))
    t = _entry(user, _today(), body='', quick_note='Soup at the harbour')
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 2
    y.refresh_from_db(), t.refresh_from_db()
    assert y.title == 'Rain and soup' and t.title == 'Rain and soup'
    assert y.mood == ''          # the night job only titles; the mood stays the writer's call


def test_never_overwrites_a_title(user, provider):
    e = _entry(user, _today() - timedelta(days=1), title='My own title', quick_note='Harbour, soup')
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    e.refresh_from_db()
    assert e.title == 'My own title' and provider.calls == []


def test_writes_the_note_for_a_titled_day_with_a_body(user, provider):
    provider.reply = json.dumps({'title': 'Robot title', 'note': 'Walked to the harbour; soup'})
    e = _entry(user, _today() - timedelta(days=1), title='My own title')
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 1
    e.refresh_from_db()
    assert e.title == 'My own title' and e.quick_note == 'Walked to the harbour; soup'


def test_a_note_only_day_keeps_just_its_note(user, provider):
    provider.reply = json.dumps({'title': 'Soup', 'note': 'Robot note'})
    e = _entry(user, _today() - timedelta(days=1), body='', quick_note='Soup at the harbour')
    jt.pregenerate_for(_profile(user), force=True, pause=0)
    e.refresh_from_db()
    assert e.quick_note == 'Soup at the harbour'


def test_title_typed_during_the_provider_call_survives(user, monkeypatch):
    e = _entry(user, _today() - timedelta(days=1))

    def chat(profile, messages, tools=None):
        JournalEntry.objects.filter(pk=e.pk).update(title='Typed meanwhile')
        return {'choices': [{'message': {'content': json.dumps({'title': 'Robot title'})}}]}

    monkeypatch.setattr(ai_tasks, '_provider_chat', chat)
    jt.pregenerate_for(_profile(user), force=True, pause=0)
    e.refresh_from_db()
    assert e.title == 'Typed meanwhile'


def test_empty_days_and_old_days_are_skipped(user, provider):
    _entry(user, _today() - timedelta(days=1), body='', quick_note='')
    _entry(user, _today() - timedelta(days=jt.LOOKBACK_DAYS + 2))
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    assert provider.calls == []


def test_opt_out_and_unconfigured_make_no_call(user, provider):
    _entry(user, _today() - timedelta(days=1))
    UserProfile.objects.filter(user=user).update(journal_auto_title=False)
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    UserProfile.objects.filter(user=user).update(journal_auto_title=True, ai_api_key='')
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    UserProfile.objects.filter(user=user).update(ai_api_key='k', ai_ask_enabled=False)
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    assert provider.calls == []


def test_waits_for_the_night_window(user, provider, monkeypatch):
    _entry(user, _today() - timedelta(days=1))
    monkeypatch.setattr(timezone, 'now', lambda: NOON)
    assert jt.pregenerate_for(_profile(user), pause=0) == 0
    assert provider.calls == []


def test_skips_an_entry_still_being_edited(user, provider):
    e = _entry(user, _today() - timedelta(days=1))
    JournalEntry.objects.filter(pk=e.pk).update(updated_at=NIGHT - timedelta(minutes=2))
    assert jt.pregenerate_for(_profile(user), pause=0) == 0
    assert provider.calls == []
    JournalEntry.objects.filter(pk=e.pk).update(updated_at=NIGHT - timedelta(minutes=jt.SETTLE_MINUTES + 5))
    assert jt.pregenerate_for(_profile(user), pause=0) == 1


def test_idempotent_across_sweeps(user, provider):
    _entry(user, _today() - timedelta(days=1))
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 1
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    assert len(provider.calls) == 1


def test_bounded_calls_per_night(user, provider, monkeypatch):
    monkeypatch.setattr(jt, 'MAX_CALLS_PER_NIGHT', 2)
    monkeypatch.setattr(jt, 'LOOKBACK_DAYS', 5)
    for n in range(5):
        _entry(user, _today() - timedelta(days=n))
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 2
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0     # same night: still capped
    assert len(provider.calls) == 2


def test_provider_failure_fails_soft_and_stops(user, provider):
    for n in range(4):
        _entry(user, _today() - timedelta(days=n))
    provider.error = ai_tasks.AIProviderError('down')
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    assert len(provider.calls) == jt.MAX_FAILURES_PER_NIGHT
    assert not JournalEntry.objects.filter(user=user).exclude(title='').exists()


def test_unusable_reply_is_not_retried_the_same_night(user, provider):
    _entry(user, _today() - timedelta(days=1))
    provider.reply = 'not json'
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    assert len(provider.calls) == 1


def test_sweep_only_visits_opted_in_accounts(user, django_user_model, provider, monkeypatch):
    other = django_user_model.objects.create_user('off', password='pw-123456')
    UserProfile.objects.update_or_create(user=other, defaults={
        'ai_ask_enabled': True, 'ai_base_url': 'https://llm.example/v1', 'ai_api_key': 'k',
        'ai_model': 'm', 'journal_auto_title': False})
    seen = []
    monkeypatch.setattr(jt, 'pregenerate_for', lambda profile, **kw: seen.append(profile.user_id) or 0)
    jt._sweep()
    assert seen == [user.id]


def test_a_note_removed_on_the_map_is_not_refilled(client, user, provider):
    provider.reply = json.dumps({'title': 'Rain and soup', 'note': 'Robot note'})
    e = _entry(user, _today() - timedelta(days=1), title='Mine', quick_note='AI wrote this')
    client.force_login(user)
    r = client.post(f'/api/notes/{e.date.isoformat()}/', data=json.dumps({'note': ''}),
                    content_type='application/json')
    assert r.status_code == 200
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    e.refresh_from_db()
    assert e.quick_note == ''


def test_a_note_cleared_in_the_editor_is_not_refilled(client, user, provider):
    provider.reply = json.dumps({'title': 'Rain and soup', 'note': 'Robot note'})
    e = _entry(user, _today() - timedelta(days=1), title='Mine')
    client.force_login(user)
    r = client.post(f'/api/journals/{e.date.isoformat()}/autofill/?note=0')
    assert r.status_code == 200 and r.json() == {}
    assert provider.calls == []                    # nothing else wanted: no credits spent
    assert jt.pregenerate_for(_profile(user), force=True, pause=0) == 0
    e.refresh_from_db()
    assert e.quick_note == ''
