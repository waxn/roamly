"""Health checks, failover and failback.

**Standby, every minute:** check the primary over two independent paths —
the private network (``peer_url``, e.g. Tailscale) and the primary's own public
tunnel hostname (``primary_check_url``, e.g. https://primary.example.com) —
never the public site name, which points at the standby itself after a
failover. Only when *both* fail ``failover_checks`` times in a row does it
re-check once more, then point the public CNAME at its own tunnel, read the
record back, and only then start taking point uploads (state ACTIVE).

**Primary, every 30 s:** read the CNAME. The record is the single source of
truth: if it points anywhere but the primary's tunnel, the primary goes
read-only (FENCED) so the two nodes can never both take writes, even when they
can't reach each other. When fenced, the primary drives failback:

1. tell the standby to stop taking uploads (DRAINING) and wait for in-flight
   requests to finish;
2. pull the points it took while active and insert them by natural key;
3. point the CNAME back at the primary's tunnel and read it back;
4. clear its own fence, then tell the standby to drop its outage copies and go
   back to following.

If anything before step 3 fails, the standby is told to resume being active and
the primary stays fenced, so uploads keep landing somewhere. A standby left
DRAINING (the primary died mid-failback) goes back to ACTIVE after a while if
the record still points at it, or back to following if it doesn't.
"""

import logging
import time
from datetime import timedelta

from django.utils import timezone

from . import cloudflare
from .config import ACTIVE, DRAINING, FENCED, NORMAL, PRIMARY, STANDBY, role, set_state
from .sync import SyncError, discard_outage, export_outage, import_outage, peer_request

logger = logging.getLogger(__name__)

DRAIN_WAIT_S = 10
DRAINING_TIMEOUT = timedelta(minutes=10)
MAX_EVENTS = 50


def log_event(message, error=False):
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    events = [[timezone.now().isoformat(), message]] + list(cfg.events or [])
    fields = {'events': events[:MAX_EVENTS]}
    if error:
        fields.update(last_error=message[:2000], last_error_at=timezone.now())
    HANodeConfig.objects.filter(pk=1).update(**fields)
    (logger.warning if error else logger.info)("HA: %s", message)


def ping(base):
    """GET /api/ha/ping/ on ``base``; returns the peer's status dict or raises."""
    return peer_request('GET', '/api/ha/ping/', base=base, timeout=10).json()


def check_primary(cfg):
    """{'private': ok|error, 'public': ok|error} for the two paths to the primary."""
    out = {}
    for name, base in (('private', cfg.peer_url), ('public', cfg.primary_check_url)):
        if not base:
            out[name] = 'not configured'
            continue
        try:
            info = ping(base)
            out[name] = 'ok' if info.get('role') == PRIMARY else f"answered as {info.get('role')}"
        except SyncError as e:
            out[name] = str(e)
    return out


def _healthy(result):
    return any(v == 'ok' for v in result.values())


# ── standby ───────────────────────────────────────────────────────────────────

def standby_tick(cfg):
    """One health check on the standby; promotes when the primary is gone."""
    from ..models import HANodeConfig
    result = check_primary(cfg)
    healthy = _healthy(result)
    failures = 0 if healthy else cfg.consecutive_failures + 1
    HANodeConfig.objects.filter(pk=1).update(
        last_health=result, last_health_at=timezone.now(), consecutive_failures=failures)

    if cfg.state == DRAINING:
        _resolve_stale_drain(cfg)
        return healthy
    if cfg.state != NORMAL or healthy:
        return healthy
    if not cfg.auto_failover or failures < max(1, cfg.failover_checks):
        return healthy
    # Re-check right before acting: a standby whose own link just came back
    # must not take the site away from a healthy primary.
    if _healthy(check_primary(cfg)):
        HANodeConfig.objects.filter(pk=1).update(consecutive_failures=0)
        return True
    promote(f"primary unreachable on every path for {failures} checks")
    return False


def promote(reason, manual=False):
    """Point the public CNAME at this standby's tunnel and start taking uploads."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    if role() != STANDBY:
        raise SyncError('Only a standby can be promoted')
    if cfg.state == ACTIVE:
        return True
    try:
        ok = cloudflare.point_at(cfg.standby_tunnel_target)
    except cloudflare.CloudflareError as e:
        log_event(f"Promotion failed: {e}", error=True)
        return False
    if not ok:
        log_event("Promotion failed: the DNS record did not read back as this node's tunnel", error=True)
        return False
    set_state(ACTIVE, promoted_at=timezone.now(), consecutive_failures=0)
    log_event(f"Promoted to active ({'by an admin' if manual else reason}); taking point uploads")
    return True


def _resolve_stale_drain(cfg):
    """A drain the primary never finished: follow wherever the record points."""
    try:
        target = cloudflare.current_target()
    except cloudflare.CloudflareError as e:
        log_event(f"DNS check failed while draining: {e}", error=True)
        return
    if cloudflare.same_target(target, cfg.primary_tunnel_target):
        resume_following(cfg)
    elif cfg.state_changed_at and timezone.now() - cfg.state_changed_at > DRAINING_TIMEOUT:
        set_state(ACTIVE)
        log_event("Failback did not complete; active again")


def resume_following(cfg):
    """Back to plain standby after a failback: drop the outage copies (the
    primary has them now) and let replication take over again."""
    discard_outage(cfg.last_location_id)
    set_state(NORMAL, promoted_at=None, consecutive_failures=0)
    log_event("Failback complete; following the primary again")


def control(action):
    """(Standby.) Handle the primary's failback calls."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    if action == 'drain':
        if cfg.state not in (ACTIVE, DRAINING):
            raise SyncError(f'not active (state {cfg.state})')
        set_state(DRAINING)
        log_event("Draining for failback: no longer taking uploads")
        return {'ok': True, 'after_id': cfg.last_location_id}
    if action == 'undrain':
        if cfg.state == DRAINING:
            set_state(ACTIVE)
            log_event("Failback aborted by the primary; active again")
        return {'ok': True}
    if action == 'resume':
        if cfg.state in (ACTIVE, DRAINING):
            resume_following(cfg)
        return {'ok': True}
    raise SyncError(f'unknown action {action!r}')


# ── primary ───────────────────────────────────────────────────────────────────

def primary_tick(cfg):
    """One DNS check on the primary; fences on a record pointing away, and
    fails back when allowed."""
    from ..models import HANodeConfig
    if not cloudflare.configured() or not cfg.primary_tunnel_target:
        return
    try:
        target = cloudflare.current_target()
    except cloudflare.CloudflareError as e:
        # Can't see Cloudflare: then the tunnel can't either, and no public
        # traffic arrives. Keep the current state.
        HANodeConfig.objects.filter(pk=1).update(last_dns_check_at=timezone.now())
        log_event(f"DNS check failed: {e}", error=True)
        return
    HANodeConfig.objects.filter(pk=1).update(last_dns_check_at=timezone.now(), last_dns_target=target)
    ours = cloudflare.same_target(target, cfg.primary_tunnel_target)
    if not ours and cfg.state != FENCED:
        set_state(FENCED)
        log_event(f"The public record points at {target}, not this node: read-only until failback")
        cfg.state = FENCED
    elif ours and cfg.state == FENCED:
        set_state(NORMAL)
        log_event("The public record points here again: writable")
        cfg.state = NORMAL
    if ours and cfg.peer_url:
        # The record is ours but the standby still thinks it is active (someone
        # pointed the record back by hand): its outage points still need pulling.
        try:
            peer_state = ping(cfg.peer_url).get('state')
        except SyncError:
            peer_state = None
        if peer_state in (ACTIVE, DRAINING):
            failback()
        return
    if cfg.state == FENCED and cfg.auto_failback:
        try:
            ping(cfg.peer_url)
        except SyncError:
            return   # standby unreachable from here; try again next tick
        failback()


def failback(manual=False):
    """(Primary.) Take the site back from an active standby."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    if role() != PRIMARY:
        raise SyncError('Only the primary can fail back')
    if not cfg.primary_tunnel_target:
        raise SyncError('No primary tunnel target configured')
    log_event(f"Failback started{' by an admin' if manual else ''}")
    try:
        drained = peer_request('POST', '/api/ha/control/', json_body={'action': 'drain'}).json()
    except SyncError as e:
        log_event(f"Failback: the standby would not drain: {e}", error=True)
        return False
    time.sleep(DRAIN_WAIT_S)
    try:
        after_id = int(drained.get('after_id') or 0)
        rows = peer_request('GET', f'/api/ha/outage/?after={after_id}', timeout=600).json()['points']
        inserted, skipped = import_outage(rows)
        log_event(f"Failback: pulled {inserted} point(s) taken during the outage"
                  + (f", skipped {skipped} for unknown accounts" if skipped else ''))
        if not cloudflare.point_at(cfg.primary_tunnel_target):
            raise SyncError('the DNS record did not read back as this node\'s tunnel')
    except (SyncError, cloudflare.CloudflareError, KeyError, ValueError) as e:
        log_event(f"Failback failed: {e}", error=True)
        try:
            peer_request('POST', '/api/ha/control/', json_body={'action': 'undrain'})
        except SyncError:
            pass
        return False
    set_state(NORMAL, last_failback_at=timezone.now())
    try:
        peer_request('POST', '/api/ha/control/', json_body={'action': 'resume'})
    except SyncError as e:
        # The standby notices the record on its own and resumes following.
        log_event(f"Failback: could not tell the standby to resume ({e}); it will on its own")
    log_event("Failback complete: this node is live again")
    return True


__all__ = ['standby_tick', 'primary_tick', 'promote', 'failback', 'control', 'check_primary',
           'export_outage', 'log_event']
