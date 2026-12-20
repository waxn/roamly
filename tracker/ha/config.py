"""Node role and secrets for active-passive HA.

The role is deployment-level, so it comes from the environment
(``ROAMLY_HA_ROLE=primary|standby``; unset means HA is off), never from the
database the two nodes share a copy of. Secrets come from the environment too,
so a leaked standby database doesn't hand over DNS control:

* ``HA_SYNC_SECRET``       — shared HMAC key for the node-to-node API
* ``CLOUDFLARE_API_TOKEN`` — zone-scoped DNS Edit token
* ``CLOUDFLARE_ZONE_ID`` / ``CLOUDFLARE_RECORD_ID`` — the public CNAME

``ROAMLY_SCHEDULERS=off`` turns every background scheduler off on any node (a
standby has them off regardless: their advisory locks live on each node's own
database, so they could not stop two nodes both sending the nightly emails).
"""

import os

from django.core.cache import cache

PRIMARY = 'primary'
STANDBY = 'standby'
OFF = 'off'

# Node states (HANodeConfig.state)
NORMAL = 'normal'          # primary serving, or standby following
FENCED = 'fenced'          # primary that found the DNS record pointing away: read-only
ACTIVE = 'active'          # standby that took over: accepts point uploads only
DRAINING = 'draining'      # standby handing back: read-only while the primary pulls

# Failover modes (HANodeConfig.failover_mode)
DNS = 'dns'                # flip the public CNAME to the standby's own tunnel
CONNECTOR = 'connector'    # run a second connector of the main tunnel on the standby

_STATE_CACHE_KEY = 'ha:state'


def role():
    r = (os.environ.get('ROAMLY_HA_ROLE') or '').strip().lower()
    return r if r in (PRIMARY, STANDBY) else OFF


def enabled():
    return role() != OFF


def is_standby():
    return role() == STANDBY


def schedulers_enabled():
    if (os.environ.get('ROAMLY_SCHEDULERS') or '').strip().lower() in ('off', '0', 'false', 'no'):
        return False
    return not is_standby()


def sync_secret():
    return os.environ.get('HA_SYNC_SECRET') or ''


def cloudflare_env():
    return {
        'token': os.environ.get('CLOUDFLARE_API_TOKEN') or '',
        'zone': os.environ.get('CLOUDFLARE_ZONE_ID') or '',
        'record': os.environ.get('CLOUDFLARE_RECORD_ID') or '',
    }


def secrets_present():
    cf = cloudflare_env()
    return {
        'HA_SYNC_SECRET': bool(sync_secret()),
        'CLOUDFLARE_API_TOKEN': bool(cf['token']),
        'CLOUDFLARE_ZONE_ID': bool(cf['zone']),
        'CLOUDFLARE_RECORD_ID': bool(cf['record']),
    }


def _cached():
    """(state, bootstrapped) for this node, cached for a few seconds: the
    middleware reads it on every non-GET request."""
    st = cache.get(_STATE_CACHE_KEY)
    if st is None:
        from ..models import HANodeConfig
        cfg = HANodeConfig.load()
        st = (cfg.state or NORMAL, cfg.last_bootstrap_at is not None)
        cache.set(_STATE_CACHE_KEY, st, 5)
    return st


def current_state():
    if not enabled():
        return NORMAL
    return _cached()[0]


def set_state(state, **fields):
    from ..models import HANodeConfig
    from django.utils import timezone
    # .update() skips auto_now, so the change time is stamped explicitly: the
    # standby times a stalled drain from it.
    HANodeConfig.objects.filter(pk=1).update(state=state, state_changed_at=timezone.now(), **fields)
    cache.delete(_STATE_CACHE_KEY)


def read_only_reason():
    """Why this node refuses ordinary writes right now, or '' if it doesn't.

    A standby is read-only except for its own sync ingestion; once ACTIVE it
    also takes point uploads. A standby that has never been bootstrapped is an
    empty, ordinary instance (so its first admin account can be signed up).
    A FENCED primary is read-only."""
    r = role()
    if r == OFF:
        return ''
    st, bootstrapped = _cached()
    if r == STANDBY:
        if st == ACTIVE:
            return 'active'
        return 'standby' if bootstrapped else ''
    if st == FENCED:
        return 'fenced'
    return ''
