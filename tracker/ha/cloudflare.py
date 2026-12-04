"""The public CNAME on Cloudflare: read it, point it at a tunnel.

The record is the single source of truth for which node is live: only the node
whose tunnel it points at accepts writes. Proxied records switch in seconds
with no TTL wait. The token needs Zone → DNS → Edit on that one zone (API
tokens can't be scoped to a single record).
"""

import logging

import requests

from .config import cloudflare_env

logger = logging.getLogger(__name__)

API = 'https://api.cloudflare.com/client/v4'
TIMEOUT = 15


class CloudflareError(Exception):
    pass


def configured():
    cf = cloudflare_env()
    return bool(cf['token'] and cf['zone'] and cf['record'])


def _call(method, json_body=None):
    cf = cloudflare_env()
    if not (cf['token'] and cf['zone'] and cf['record']):
        raise CloudflareError('Cloudflare is not configured (CLOUDFLARE_API_TOKEN / _ZONE_ID / _RECORD_ID)')
    url = f"{API}/zones/{cf['zone']}/dns_records/{cf['record']}"
    try:
        resp = requests.request(method, url, json=json_body, timeout=TIMEOUT, allow_redirects=False,
                                headers={'Authorization': f"Bearer {cf['token']}"})
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise CloudflareError(f'Cloudflare API unreachable: {e}') from e
    if not data.get('success'):
        errors = '; '.join(str(e.get('message')) for e in data.get('errors') or []) or f'HTTP {resp.status_code}'
        raise CloudflareError(f'Cloudflare API error: {errors}')
    return data['result']


def current_target():
    """The record's current content (a tunnel's <id>.cfargotunnel.com)."""
    return (_call('GET').get('content') or '').strip().rstrip('.').lower()


def point_at(target):
    """Point the record at ``target`` and read it back. Returns True only when
    the read-back shows the new target."""
    target = target.strip().rstrip('.').lower()
    if not target:
        raise CloudflareError('No tunnel target configured')
    _call('PATCH', {'content': target})
    return current_target() == target


def same_target(a, b):
    return (a or '').strip().rstrip('.').lower() == (b or '').strip().rstrip('.').lower()
