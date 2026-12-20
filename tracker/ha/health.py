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

from . import alerts, cloudflare
from .config import ACTIVE, CONNECTOR, DRAINING, FENCED, NORMAL, PRIMARY, STANDBY, role, set_state
from .sync import PeerIncompatible, SyncError, discard_outage, export_outage, import_outage, peer_request

logger = logging.getLogger(__name__)

DRAIN_WAIT_S = 10
DNS_ALERT_AFTER = 6          # 3 minutes of 30-second checks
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


def ping_payload(version):
    """What this node tells the other one about itself (the ping answer)."""
    import shutil
    from django.conf import settings
    from ..models import HANodeConfig
    from .config import current_state
    cfg = HANodeConfig.load()
    out = {'ok': True, 'role': role(), 'state': current_state(), 'version': version,
           'mode': cfg.failover_mode,
           'last_tick_at': cfg.last_tick_at.isoformat() if cfg.last_tick_at else None}
    try:
        du = shutil.disk_usage(settings.MEDIA_ROOT)
        out['disk_free'] = du.free
        out['disk_total'] = du.total
    except OSError:
        pass
    return out


def ping(base):
    """GET /api/ha/ping/ on ``base``; returns the peer's status dict or raises.
    The answer is authenticated (crypto.py), so ``role`` can be trusted."""
    info = peer_request('GET', '/api/ha/ping/', base=base, timeout=10).json()
    try:
        from ..models import HANodeConfig
        # A connector-mode standby that pings the main tunnel while its own
        # connector runs may reach itself: that answer says nothing about the peer.
        if info.get('role') != role():
            HANodeConfig.objects.filter(pk=1).update(peer_info=dict(info, seen_at=timezone.now().isoformat()))
    except Exception:
        logger.exception('HA: could not store the peer status')
    return info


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
        except PeerIncompatible as e:
            out[name] = f"{REACHABLE_PREFIX}{e}"
        except SyncError as e:
            out[name] = str(e)
    return out


# A path that reached a running Roamly that can't be used (older version,
# other secret, clock skew). Up, so never a reason to take over.
REACHABLE_PREFIX = 'up but unusable: '


def _healthy(result):
    return any(v == 'ok' or v.startswith(REACHABLE_PREFIX) for v in result.values())


def _alert_incompatible(result):
    bad = [v[len(REACHABLE_PREFIX):] for v in result.values() if v.startswith(REACHABLE_PREFIX)]
    if bad and not any(v == 'ok' for v in result.values()):
        alerts.raise_alert(
            'incompatible', "The backup server can't work with the main server",
            "The main server is up, but its answers can't be used:\n\n"
            + '\n'.join(f"  {b}" for b in bad)
            + "\n\nThe backup server will NOT take over while this lasts (the main server is up), but its "
              "copy is not updating either. Usual causes: the two run different Roamly versions, "
              "HA_SYNC_SECRET differs, or the clocks are more than five minutes apart.")
    elif any(v == 'ok' for v in result.values()):
        alerts.clear_alert('incompatible', 'The backup server works with the main server again')


# ── standby ───────────────────────────────────────────────────────────────────

def standby_tick(cfg):
    """One health check on the standby; promotes when the primary is gone."""
    from ..models import HANodeConfig
    result = check_primary(cfg)
    healthy = _healthy(result)
    failures = 0 if healthy else cfg.consecutive_failures + 1
    HANodeConfig.objects.filter(pk=1).update(
        last_health=result, last_health_at=timezone.now(), consecutive_failures=failures)

    _alert_primary_reachability(cfg, result, healthy, failures)
    _alert_incompatible(result)
    check_connector(cfg)
    _alert_failback_stalled(cfg, healthy)

    # The scheduler syncs only from a primary it can actually use.
    usable = any(v == 'ok' for v in result.values())
    if cfg.state == DRAINING:
        _resolve_stale_drain(cfg)
        return usable
    if cfg.state != NORMAL or healthy:
        return usable
    if not cfg.auto_failover or failures < max(1, cfg.failover_checks):
        return False
    # Re-check right before acting: a standby whose own link just came back
    # must not take the site away from a healthy primary.
    recheck = check_primary(cfg)
    if _healthy(recheck):
        HANodeConfig.objects.filter(pk=1).update(consecutive_failures=0)
        return any(v == 'ok' for v in recheck.values())
    promote(f"primary unreachable on every path for {failures} checks")
    return False


PRIMARY_DOWN_ALERT_AFTER = 2
FAILBACK_STALLED_AFTER = timedelta(minutes=15)


def _alert_failback_stalled(cfg, healthy):
    """The backup is still live although the main server has answered for a
    while: the take-back isn't happening (automatic take-back off, or failing)."""
    from django.core.cache import cache
    key = 'ha_active_healthy_since'
    if cfg.state != ACTIVE or not healthy:
        cache.delete(key)
        if cfg.state == NORMAL:
            alerts.clear_alert('failback_stalled', 'The main server has the site again')
        return
    since = cache.get(key)
    if since is None:
        cache.set(key, time.time(), 86400)
        return
    if time.time() - since > FAILBACK_STALLED_AFTER.total_seconds():
        alerts.raise_alert(
            'failback_stalled', 'The main server is back but has not taken the site back',
            "The backup server has reached the main server for over 15 minutes and is still serving "
            "the site. Either automatic take-back is off on the main server, or it keeps failing "
            "(you'd have a separate email for that). Press \"Take the site back now\" in the main "
            "server's admin panel.", remind=timedelta(hours=6))


def _paths(result):
    return '\n'.join(f"  {name}: {v}" for name, v in result.items())


def _alert_primary_reachability(cfg, result, healthy, failures):
    if healthy:
        alerts.clear_alert('primary_down', 'The main server is reachable again',
                           f"The backup server reaches the main server again.\n\n{_paths(result)}")
        return
    if failures < PRIMARY_DOWN_ALERT_AFTER:
        return
    if cfg.state != NORMAL:
        what = 'The backup server is live and keeps checking.'
    elif not cfg.auto_failover:
        what = ('Automatic takeover is OFF on the backup server, so nothing else happens. '
                'Press "Take over now" in its admin panel to switch by hand.')
    else:
        left = max(0, cfg.failover_checks - failures)
        what = (f"If it stays unreachable for {left} more check(s) (one a minute), the backup "
                "server takes over the site automatically. You'll get another email when it does.")
    alerts.raise_alert('primary_down', 'The main server is unreachable',
                       f"The backup server can't reach the main server on any path "
                       f"({failures} checks in a row).\n\n{_paths(result)}\n\n{what}")


def promote(reason, manual=False):
    """Point the public CNAME at this standby's tunnel and start taking uploads."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    if role() != STANDBY:
        raise SyncError('Only a standby can be promoted')
    if cfg.state == ACTIVE:
        return True
    if cfg.failover_mode == CONNECTOR:
        return _promote_connector(cfg, reason, manual)
    try:
        ok = cloudflare.point_at(cfg.standby_tunnel_target)
    except cloudflare.CloudflareError as e:
        log_event(f"Promotion failed: {e}", error=True)
        _alert_promote_failed(str(e))
        return False
    if not ok:
        log_event("Promotion failed: the DNS record did not read back as this node's tunnel", error=True)
        _alert_promote_failed("the DNS record did not read back as this node's tunnel")
        return False
    set_state(ACTIVE, promoted_at=timezone.now(), consecutive_failures=0)
    why = 'by an admin' if manual else reason
    log_event(f"Promoted to active ({why}); taking point uploads")
    _alert_promoted(why)
    return True


CONNECTOR_STALE = timedelta(minutes=2)
CONNECTOR_UP_WAIT_S = 45


def connector_alive(cfg):
    return bool(cfg.connector_seen_at and timezone.now() - cfg.connector_seen_at < CONNECTOR_STALE)


def _promote_connector(cfg, reason, manual):
    """Connector mode: go ACTIVE, which tells the ha-connector container to
    start the main tunnel's second connector, and wait for it to register."""
    from ..models import HANodeConfig
    if not connector_alive(cfg):
        err = ("the ha-connector container is not running on the backup server "
               "(sudo docker compose ps; it needs COMPOSE_PROFILES=connector in .env)")
        log_event(f"Promotion failed: {err}", error=True)
        _alert_promote_failed(err)
        return False
    if not (cfg.connector_state or {}).get('token', False):
        err = 'ROAMLY_MAIN_TUNNEL_TOKEN is not set for the ha-connector container'
        log_event(f"Promotion failed: {err}", error=True)
        _alert_promote_failed(err)
        return False
    set_state(ACTIVE, promoted_at=timezone.now(), consecutive_failures=0)
    why = 'by an admin' if manual else reason
    log_event(f"Promoted to active ({why}); starting the main tunnel's connector here")
    deadline = time.monotonic() + CONNECTOR_UP_WAIT_S
    up = False
    while time.monotonic() < deadline:
        time.sleep(3)
        st = HANodeConfig.objects.filter(pk=1).values_list('connector_state', flat=True).first() or {}
        if st.get('running') and st.get('connections', 0) > 0:
            up = True
            break
    if up:
        log_event("The main tunnel's connector is up here: taking point uploads")
        _alert_promoted(why)
    else:
        # Stay ACTIVE: the container keeps trying, and check_connector emails
        # until it is up.
        log_event("The connector has not registered yet; still trying", error=True)
        _alert_promote_failed("the tunnel connector started but has not connected to Cloudflare yet "
                              "(it keeps trying). Check the backup's internet connection and "
                              "ROAMLY_MAIN_TUNNEL_TOKEN.")
    return True


def check_connector(cfg):
    """(Standby, connector mode, every health check.) Alert while failover
    would not work: the runner container gone, its token missing, or a route
    of the main tunnel the backup can't reach."""
    if cfg.failover_mode != CONNECTOR:
        alerts.clear_alert('connector', 'Connector failover is ready again')
        return
    st = cfg.connector_state or {}
    problems = []
    if not connector_alive(cfg):
        problems.append("the ha-connector container is not running (check sudo docker compose ps on "
                        "the backup; .env needs COMPOSE_PROFILES to include connector)")
    else:
        if not st.get('token'):
            problems.append('ROAMLY_MAIN_TUNNEL_TOKEN is not set in its .env')
        if not st.get('binary', True):
            problems.append('cloudflared is missing from the image')
        if st.get('error'):
            problems.append(st['error'])
        bad = {svc: why for svc, why in (st.get('routes') or {}).items() if why != 'ok'}
        for svc, why in bad.items():
            problems.append(f"route {svc}: {why}")
        if cfg.state == ACTIVE and not st.get('connections'):
            problems.append('the backup is live but its tunnel connector is not connected')
    if problems:
        alerts.raise_alert('connector', 'Failover through the tunnel connector would not work',
                           "The backup server found a problem that would stop it from serving your "
                           "site during an outage:\n\n" + '\n'.join(f"  - {p}" for p in problems),
                           remind=timedelta(hours=12))
    else:
        alerts.clear_alert('connector', 'Connector failover is ready again')


def _alert_promote_failed(err):
    alerts.raise_alert(
        'failover_failed', 'The backup server could not take over',
        f"The main server is unreachable, but the backup server could not take over the site: {err}\n\n"
        "Your site is probably down right now. Phones keep their points and upload them later, so no "
        "location data is lost. The backup server retries every minute.", remind=timedelta(hours=1))


def _alert_promoted(why):
    alerts.clear_alert('failover_failed', 'The backup server took over after all')
    alerts.event(
        'The backup server has taken over your site',
        f"The backup server is now serving your site ({why}).\n\n"
        "While it is in charge, phones keep uploading and the map stays viewable; editing, settings "
        "and sign-ups wait. Everyone is signed out once and can sign in again with the same account.\n\n"
        "When the main server is back, it takes the site back by itself and pulls in every point the "
        "backup received. You'll get an email when that is done.", key='promoted', cooldown=timedelta(minutes=1))


def _resolve_stale_drain(cfg):
    """A drain the primary never finished: follow wherever the record points.
    In connector mode there is no record, so after the timeout the backup goes
    back to ACTIVE and the main server retries; its outage points are only
    ever dropped on the main server's own "resume"."""
    if cfg.failover_mode == CONNECTOR:
        if cfg.state_changed_at and timezone.now() - cfg.state_changed_at > DRAINING_TIMEOUT:
            set_state(ACTIVE)
            log_event("Failback did not complete; active again")
            alerts.event('Handing the site back stalled',
                         "The main server started taking the site back but never finished. The backup "
                         "server is live again and the main server will retry.", key='drain_stalled')
        return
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
        alerts.event('Handing the site back stalled',
                     "The main server started taking the site back but never finished. The backup "
                     "server is live again and the main server will retry.", key='drain_stalled')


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
    if cfg.failover_mode == CONNECTOR:
        _primary_tick_connector(cfg)
        return
    if not cloudflare.configured() or not cfg.primary_tunnel_target:
        return
    try:
        target = cloudflare.current_target()
    except cloudflare.CloudflareError as e:
        # Can't see Cloudflare: then the tunnel can't either, and no public
        # traffic arrives. Keep the current state.
        failures = cfg.dns_failures + 1
        HANodeConfig.objects.filter(pk=1).update(last_dns_check_at=timezone.now(), dns_failures=failures)
        log_event(f"DNS check failed: {e}", error=True)
        if failures >= DNS_ALERT_AFTER:
            alerts.raise_alert('dns', "The main server can't read its DNS record",
                               f"The main server has failed to read the site's DNS record from Cloudflare "
                               f"{failures} times in a row: {e}\n\nUntil it can, it can't notice a "
                               "takeover or hand the site back. Check CLOUDFLARE_API_TOKEN (expired or "
                               "revoked?) and this server's internet connection.")
        return
    HANodeConfig.objects.filter(pk=1).update(last_dns_check_at=timezone.now(), last_dns_target=target,
                                             dns_failures=0)
    alerts.clear_alert('dns', 'The main server reads its DNS record again')
    ours = cloudflare.same_target(target, cfg.primary_tunnel_target)
    if not ours and cfg.state != FENCED:
        set_state(FENCED)
        log_event(f"The public record points at {target}, not this node: read-only until failback")
        alerts.event('This server is now read-only: the backup server has the site',
                     f"The site's DNS record points at {target}, not at the main server, so the main "
                     "server went read-only to keep the two from both taking changes."
                     + (" It will take the site back automatically once it can reach the backup server."
                        if cfg.auto_failback else
                        " Automatic take-back is OFF: press \"Take the site back now\" in its admin panel."),
                     key='fenced', cooldown=timedelta(minutes=1))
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


def _primary_tick_connector(cfg):
    """Connector mode: no record to read. The main server is never fenced
    (the backup only ever takes point uploads, and those are merged back), so
    all it does is notice a live backup and take the site back."""
    if not cfg.peer_url:
        return
    try:
        peer_state = ping(cfg.peer_url).get('state')
    except SyncError:
        return
    if peer_state not in (ACTIVE, DRAINING):
        alerts.clear_alert('standby_live', 'The backup server is following again')
        return
    if cfg.auto_failback or peer_state == DRAINING:
        failback()
    else:
        alerts.raise_alert(
            'standby_live', 'The backup server is still serving part of your site',
            "The main server is up, but the backup server's tunnel connector is still running, so "
            "Cloudflare sends some visitors to the backup (read-only apart from uploads). Automatic "
            "take-back is OFF: press \"Take the site back now\" in this server's admin panel.",
            remind=timedelta(hours=6))


def failback(manual=False):
    """(Primary.) Take the site back from an active standby."""
    from ..models import HANodeConfig
    cfg = HANodeConfig.load()
    if role() != PRIMARY:
        raise SyncError('Only the primary can fail back')
    connector = cfg.failover_mode == CONNECTOR
    if not connector and not cfg.primary_tunnel_target:
        raise SyncError('No primary tunnel target configured')
    log_event(f"Failback started{' by an admin' if manual else ''}")
    try:
        drained = peer_request('POST', '/api/ha/control/', json_body={'action': 'drain'}).json()
    except SyncError as e:
        log_event(f"Failback: the standby would not drain: {e}", error=True)
        _alert_failback_failed(f"the backup server would not stop taking uploads: {e}")
        return False
    time.sleep(DRAIN_WAIT_S)
    try:
        after_id = int(drained.get('after_id') or 0)
        rows = peer_request('GET', f'/api/ha/outage/?after={after_id}', timeout=600).json()['points']
        inserted, skipped = import_outage(rows)
        log_event(f"Failback: pulled {inserted} point(s) taken during the outage"
                  + (f", skipped {skipped} for unknown accounts" if skipped else ''))
        if not connector and not cloudflare.point_at(cfg.primary_tunnel_target):
            raise SyncError('the DNS record did not read back as this node\'s tunnel')
    except (SyncError, cloudflare.CloudflareError, KeyError, ValueError) as e:
        log_event(f"Failback failed: {e}", error=True)
        _alert_failback_failed(str(e))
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
    alerts.clear_alert('failback', 'Taking the site back worked on a retry')
    alerts.event('The main server has the site back',
                 f"The main server is live again and pulled in the {inserted} point(s) the backup "
                 "server received during the outage. The backup server is following it again.",
                 key='failback_done', cooldown=timedelta(minutes=1))
    return True


def _alert_failback_failed(err):
    alerts.raise_alert(
        'failback', "The main server couldn't take the site back yet",
        f"Taking the site back from the backup server failed: {err}\n\nThe backup server stays live "
        "(so uploads keep landing) and the main server retries every 30 seconds.",
        remind=timedelta(hours=2))


__all__ = ['standby_tick', 'primary_tick', 'promote', 'failback', 'control', 'check_primary',
           'export_outage', 'log_event']
