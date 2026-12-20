"""Alert emails for the backup server.

Every HA event that needs a human, and every failure, is emailed to all admin
accounts (``UserProfile.is_admin``). Both nodes send their own: the standby is
the only one that can tell you the main server died, and the main server is
the only one that can tell you the backup went quiet. The SMTP settings and the
admin accounts reach the standby with the pairing bundle and ordinary sync, so
it can email with the main server gone.

Three kinds:

* ``raise_alert(key, ...)`` opens a problem. It is emailed once when it opens,
  again as a reminder every ``remind`` while it stays open, and never on every
  tick. ``clear_alert(key, ...)`` closes it and emails the recovery, only if it
  was open.
* ``event(...)`` is a one-off (a failover, a failback, a finished bootstrap),
  with a short per-key cooldown so a flapping step can't flood the inbox.

State lives in ``HANodeConfig.alerts`` so a restart neither repeats nor loses
an open alert. Sending runs in a background thread with the SMTP timeout; a
failure to send is logged and never reaches the HA loop.
"""

import logging
import socket
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

REMIND_DEFAULT = timedelta(hours=12)
EVENT_COOLDOWN = timedelta(minutes=10)


def recipients():
    from django.contrib.auth.models import User
    return sorted({e.strip() for e in User.objects.filter(
        is_active=True, profile__is_admin=True).exclude(email='').values_list('email', flat=True) if e.strip()})


def email_ready():
    return bool(getattr(settings, 'EMAIL_ENABLED', False))


def _node_label():
    from .config import PRIMARY, STANDBY, role
    r = role()
    name = {PRIMARY: 'main server', STANDBY: 'backup server'}.get(r, 'server')
    return name


def _admin_link():
    base = (getattr(settings, 'SITE_URL', '') or '').rstrip('/')
    return f"{base}/admin-panel/#ha" if base else ''


def _compose(subject, body, kind):
    node = _node_label()
    tag = {'problem': 'PROBLEM', 'reminder': 'STILL A PROBLEM', 'resolved': 'RESOLVED', 'event': ''}[kind]
    full_subject = f"[Roamly {node}] {tag + ': ' if tag else ''}{subject}"
    lines = [
        body.strip(),
        '',
        f"Sent by the {node} ({socket.gethostname()}) at {timezone.now():%Y-%m-%d %H:%M:%S %Z}.",
    ]
    link = _admin_link()
    if link:
        lines.append(f"Status and history: {link}")
    lines.append("You get this because your Roamly account is an admin account.")
    return full_subject, '\n'.join(lines)


def _send_now(subject, body, to):
    from django.core.mail import send_mail
    send_mail(subject, body, None, to, fail_silently=False)


def _send(subject, body, kind):
    """Queue one email to every admin. Never raises."""
    try:
        to = recipients()
    except Exception:
        logger.exception('HA alert: could not read the admin accounts')
        return False
    full_subject, text = _compose(subject, body, kind)
    if not email_ready() or not to:
        logger.warning('HA alert not emailed (%s): %s', 'no SMTP' if not email_ready() else 'no admin email',
                       full_subject)
        return False

    def run():
        try:
            _send_now(full_subject, text, to)
        except Exception as e:
            logger.warning('HA alert email failed: %s', e)
            try:
                from .health import log_event
                log_event(f"Alert email could not be sent: {e.__class__.__name__}: {e}"[:300], error=True)
            except Exception:
                pass

    try:
        from ..scheduler_utils import db_thread
        db_thread(run, name='ha-alert').start()
    except Exception:
        logger.exception('HA alert: could not start the sender')
        return False
    return True


def _update_state(fn):
    """Apply ``fn(alerts_dict) -> what_to_send`` under a row lock."""
    from ..models import HANodeConfig
    HANodeConfig.load()
    with transaction.atomic():
        cfg = HANodeConfig.objects.select_for_update().get(pk=1)
        alerts = dict(cfg.alerts or {})
        out = fn(alerts)
        HANodeConfig.objects.filter(pk=1).update(alerts=alerts)
    return out


def _now_iso():
    return timezone.now().isoformat()


def _parse(iso):
    from django.utils.dateparse import parse_datetime
    try:
        return parse_datetime(iso) if iso else None
    except (TypeError, ValueError):
        return None


def _peek(key):
    """The stored alert for ``key`` without a lock: the HA loop calls these
    every tick, so the common nothing-changed case must not write."""
    from ..models import HANodeConfig
    try:
        return (HANodeConfig.objects.filter(pk=1).values_list('alerts', flat=True).first() or {}).get(key)
    except Exception:
        return None


def raise_alert(key, subject, body, remind=REMIND_DEFAULT):
    """Open (or keep open) the problem ``key``. Emails on open and as a reminder."""
    cur = _peek(key)
    if cur is not None:
        last = _parse(cur.get('sent'))
        if last is not None and (not remind or timezone.now() - last < remind):
            return None

    def apply(alerts):
        now = timezone.now()
        cur = alerts.get(key)
        if cur is None:
            alerts[key] = {'since': now.isoformat(), 'sent': now.isoformat(), 'subject': subject}
            return 'problem'
        last = _parse(cur.get('sent'))
        cur['subject'] = subject
        if remind and (last is None or now - last >= remind):
            cur['sent'] = now.isoformat()
            return 'reminder'
        return None
    try:
        kind = _update_state(apply)
    except Exception:
        logger.exception('HA alert state could not be saved')
        kind = 'problem'
    if kind:
        _log(f"Alert{' (reminder)' if kind == 'reminder' else ''}: {subject}", error=True)
        _send(subject, body, kind)
    return kind


def clear_alert(key, subject, body=''):
    """Close the problem ``key`` and email the recovery, if it was open."""
    if _peek(key) is None:
        return False

    def apply(alerts):
        cur = alerts.pop(key, None)
        return cur
    try:
        was = _update_state(apply)
    except Exception:
        logger.exception('HA alert state could not be saved')
        return False
    if not was:
        return False
    since = _parse(was.get('since'))
    took = f" It lasted {_human(timezone.now() - since)}." if since else ''
    _log(f"Resolved: {subject}")
    _send(subject, (body or subject) + took, 'resolved')
    return True


def is_open(key):
    from ..models import HANodeConfig
    return key in (HANodeConfig.load().alerts or {})


def event(subject, body, key=None, cooldown=EVENT_COOLDOWN):
    """A one-off notice. ``key`` (default: the subject) rate-limits repeats."""
    key = 'event:' + (key or subject)

    def apply(alerts):
        now = timezone.now()
        last = _parse((alerts.get(key) or {}).get('sent'))
        if last and now - last < cooldown:
            return False
        alerts[key] = {'sent': now.isoformat(), 'event': True}
        # Event keys are only cooldown markers: prune the stale ones.
        for k in [k for k, v in alerts.items() if (v or {}).get('event') and k != key]:
            t = _parse(alerts[k].get('sent'))
            if t is None or now - t > timedelta(days=1):
                alerts.pop(k, None)
        return True
    try:
        go = _update_state(apply)
    except Exception:
        logger.exception('HA alert state could not be saved')
        go = True
    if go:
        _send(subject, body, 'event')
    return go


def open_alerts():
    from ..models import HANodeConfig
    return {k: v for k, v in (HANodeConfig.load().alerts or {}).items() if not (v or {}).get('event')}


def send_test():
    """The admin panel's "Send a test alert" button. Sends synchronously so the
    admin sees the SMTP error, if any."""
    to = recipients()
    if not email_ready():
        return False, 'Email is off on this node: EMAIL_HOST is not set.'
    if not to:
        return False, 'No admin account has an email address.'
    subject, text = _compose('Test alert', 'This is a test of the backup-server alert emails. '
                             'If you can read this, alerts from this node reach you.', 'event')
    try:
        _send_now(subject, text, to)
    except Exception as e:
        return False, f'Sending failed: {e.__class__.__name__}: {e}'
    return True, f"Sent to {', '.join(to)}."


def _log(message, error=False):
    try:
        from .health import log_event
        log_event(message, error=error)
    except Exception:
        logger.exception('HA: could not log %s', message)


def _human(delta):
    s = int(delta.total_seconds())
    if s < 120:
        return f"{s} seconds"
    if s < 7200:
        return f"{s // 60} minutes"
    if s < 172800:
        return f"{s // 3600} hours"
    return f"{s // 86400} days"
