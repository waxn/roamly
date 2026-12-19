"""Who sent a request, where it came from, and whether it is an attack probe.

Pure functions, no Django imports, so the request logger can call them on
every request and the tests can call them without a database.

* ``classify_client(ua, app_header)`` -> ``(kind, name, bot_category)``.
  ``kind`` is ``browser``, ``app`` (Roamly's own app and tracker, and the
  third-party GPS loggers that push to /api/push/), ``bot`` (crawlers,
  previewers, monitors, scanners) or ``script`` (curl, python-requests, a
  headless browser, an empty User-Agent). ``name`` is a short label for every
  kind but ``browser``; ``bot_category`` is set only for bots.
* ``referrer_domain(referer, own_host)`` -> the external site a visitor came
  from, host only, or ``''`` for direct traffic and internal navigation.
* ``referrer_category(domain)`` -> direct / app / search / ai / social /
  community / other.
* ``is_probe(path)`` -> True for paths that only a vulnerability scanner asks
  for (``/wp-login.php``, ``/.env``, ``/.git/config`` ...). Roamly has none of
  them, so a hit is never a lost user.
* ``browser_family(ua)`` / ``os_family(ua)`` -> coarse labels for the admin
  panel's performance card.

Matching is by User-Agent, which anyone can forge: a scraper that claims to
be Chrome is counted as a browser. The categories are a diagnostic, not a
security boundary.
"""

import re
from functools import lru_cache
from urllib.parse import urlsplit

# (name, category, pattern). First match wins, so specific names come before
# the generic catch-all at the end. Patterns are searched case-insensitively.
_BOTS = [
    # AI crawlers and AI assistants fetching a page for a user.
    ('GPTBot', 'ai', r'GPTBot'),
    ('ChatGPT-User', 'ai', r'ChatGPT-User'),
    ('OAI-SearchBot', 'ai', r'OAI-SearchBot'),
    ('ClaudeBot', 'ai', r'ClaudeBot'),
    ('Claude-User', 'ai', r'Claude-User'),
    ('Claude-SearchBot', 'ai', r'Claude-SearchBot'),
    ('anthropic-ai', 'ai', r'anthropic-ai'),
    ('PerplexityBot', 'ai', r'PerplexityBot'),
    ('Perplexity-User', 'ai', r'Perplexity-User'),
    ('CCBot', 'ai', r'CCBot'),
    ('Bytespider', 'ai', r'Bytespider'),
    ('Amazonbot', 'ai', r'Amazonbot'),
    ('Meta AI', 'ai', r'meta-externalagent|meta-externalfetcher'),
    ('cohere-ai', 'ai', r'cohere-ai|cohere-training'),
    ('Diffbot', 'ai', r'Diffbot'),
    ('YouBot', 'ai', r'YouBot'),
    ('AI2Bot', 'ai', r'AI2Bot'),
    ('Timpibot', 'ai', r'Timpibot'),
    ('ImagesiftBot', 'ai', r'ImagesiftBot'),
    ('MistralAI-User', 'ai', r'MistralAI-User'),
    ('Google-CloudVertexBot', 'ai', r'Google-CloudVertexBot'),
    # Search engines.
    ('Googlebot', 'search', r'Googlebot|Google-InspectionTool|GoogleOther|Storebot-Google|AdsBot-Google'),
    ('Bingbot', 'search', r'bingbot|BingPreview|msnbot'),
    ('Applebot', 'search', r'Applebot'),
    ('DuckDuckBot', 'search', r'DuckDuckBot|DuckAssistBot'),
    ('YandexBot', 'search', r'Yandex(Bot|Images|Mobile|Accessibility|Metrika)?'),
    ('Baiduspider', 'search', r'Baiduspider'),
    ('Yahoo Slurp', 'search', r'Slurp'),
    ('Sogou', 'search', r'Sogou'),
    ('SeznamBot', 'search', r'SeznamBot'),
    ('Qwantbot', 'search', r'Qwant'),
    ('MojeekBot', 'search', r'MojeekBot'),
    ('PetalBot', 'search', r'PetalBot'),
    ('Brave Search', 'search', r'Bravebot'),
    # SEO and marketing crawlers.
    ('AhrefsBot', 'seo', r'AhrefsBot|AhrefsSiteAudit'),
    ('SemrushBot', 'seo', r'SemrushBot|SiteAuditBot'),
    ('MJ12bot', 'seo', r'MJ12bot'),
    ('DotBot', 'seo', r'DotBot'),
    ('DataForSeoBot', 'seo', r'DataForSeoBot'),
    ('BLEXBot', 'seo', r'BLEXBot'),
    ('SerpstatBot', 'seo', r'serpstatbot'),
    ('Barkrowler', 'seo', r'Barkrowler'),
    ('Screaming Frog', 'seo', r'Screaming Frog'),
    ('SEOkicks', 'seo', r'SEOkicks'),
    ('Moz', 'seo', r'rogerbot'),
    # Link previews from chat and social apps.
    ('Facebook', 'social', r'facebookexternalhit|facebookcatalog|Facebot'),
    ('Twitterbot', 'social', r'Twitterbot'),
    ('LinkedInBot', 'social', r'LinkedInBot'),
    ('Slackbot', 'social', r'Slackbot|Slack-ImgProxy'),
    ('Discordbot', 'social', r'Discordbot'),
    ('TelegramBot', 'social', r'TelegramBot'),
    ('WhatsApp', 'social', r'WhatsApp'),
    ('Pinterest', 'social', r'Pinterest'),
    ('Redditbot', 'social', r'redditbot'),
    ('Bluesky', 'social', r'Bluesky|Cardyb'),
    ('Mastodon', 'social', r'Mastodon|Pleroma|Akkoma|Misskey'),
    ('Iframely', 'social', r'Iframely'),
    ('Embedly', 'social', r'Embedly'),
    ('Skype', 'social', r'SkypeUriPreview'),
    # Uptime and monitoring services.
    ('UptimeRobot', 'monitor', r'UptimeRobot'),
    ('Pingdom', 'monitor', r'Pingdom'),
    ('StatusCake', 'monitor', r'StatusCake'),
    ('Better Stack', 'monitor', r'Better ?Uptime|BetterStack'),
    ('Uptime Kuma', 'monitor', r'Uptime-Kuma'),
    ('Site24x7', 'monitor', r'Site24x7'),
    ('HetrixTools', 'monitor', r'HetrixTools'),
    ('Datadog', 'monitor', r'Datadog'),
    ('Cloudflare', 'monitor', r'Cloudflare-(Healthchecks|Traffic-Manager|Diagnose)'),
    ('Google Monitoring', 'monitor', r'GoogleStackdriverMonitoring'),
    # Internet-wide scanners and vulnerability tools.
    ('Censys', 'scanner', r'CensysInspect|censys'),
    ('Palo Alto Expanse', 'scanner', r'Expanse'),
    ('zgrab', 'scanner', r'zgrab'),
    ('masscan', 'scanner', r'masscan'),
    ('Nmap', 'scanner', r'Nmap'),
    ('Nuclei', 'scanner', r'Nuclei'),
    ('LeakIX', 'scanner', r'l9explore|l9tcpid|LeakIX'),
    ('InternetMeasurement', 'scanner', r'InternetMeasurement'),
    ('ModatScanner', 'scanner', r'ModatScanner'),
    ('Shodan', 'scanner', r'Shodan'),
    ('Odin', 'scanner', r'odin\.io|OdinBot'),
    ('WPScan', 'scanner', r'WPScan'),
    ('sqlmap', 'scanner', r'sqlmap'),
    ('Nikto', 'scanner', r'Nikto'),
    ('Netcraft', 'scanner', r'Netcraft'),
    ('visionheight', 'scanner', r'visionheight'),
    ('Keydrop', 'scanner', r'keydrop'),
]
_BOT_RES = [(name, cat, re.compile(pat, re.I)) for name, cat, pat in _BOTS]

# Anything else that says it is a bot. Captures the token that does, so an
# unknown "FooCrawler/1.0" is listed as FooCrawler rather than lumped together.
_GENERIC_BOT = re.compile(
    r'([A-Za-z0-9._-]*(?:bot|crawler|spider|scraper|scanner|fetcher|preview|checker)[A-Za-z0-9._-]*)',
    re.I)

# GPS loggers that push to /api/push/. Counted as apps, not scripts.
_TRACKING_APPS = [
    ('OwnTracks', re.compile(r'OwnTracks', re.I)),
    ('GPSLogger', re.compile(r'GPSLogger', re.I)),
    ('Overland', re.compile(r'Overland', re.I)),
    ('Traccar', re.compile(r'Traccar', re.I)),
    ('Home Assistant', re.compile(r'HomeAssistant|Home Assistant', re.I)),
    ('Roamly tracker', re.compile(r'ESP32HTTPClient|roamly-hw|RoamlyTracker', re.I)),
]

# HTTP libraries and tools: automated, but not announcing themselves as a bot.
_SCRIPTS = [
    ('curl', re.compile(r'^curl/', re.I)),
    ('Wget', re.compile(r'^Wget/', re.I)),
    ('python-requests', re.compile(r'python-requests', re.I)),
    ('python-httpx', re.compile(r'python-httpx', re.I)),
    ('aiohttp', re.compile(r'aiohttp', re.I)),
    ('python-urllib', re.compile(r'Python-urllib|urllib3', re.I)),
    ('Scrapy', re.compile(r'Scrapy', re.I)),
    ('Go-http-client', re.compile(r'Go-http-client', re.I)),
    ('okhttp', re.compile(r'^okhttp/', re.I)),
    ('Java', re.compile(r'^Java/|Apache-HttpClient', re.I)),
    ('libwww-perl', re.compile(r'libwww-perl', re.I)),
    ('Node.js', re.compile(r'node-fetch|axios|undici|^node$|got \(', re.I)),
    ('Ruby', re.compile(r'^Ruby|Faraday', re.I)),
    ('PHP', re.compile(r'GuzzleHttp|^PHP/', re.I)),
    ('Postman', re.compile(r'PostmanRuntime', re.I)),
    ('Insomnia', re.compile(r'insomnia', re.I)),
    ('Headless Chrome', re.compile(r'HeadlessChrome', re.I)),
    ('PhantomJS', re.compile(r'PhantomJS', re.I)),
    ('Playwright', re.compile(r'Playwright', re.I)),
    ('HTTPie', re.compile(r'HTTPie', re.I)),
    ('Dart', re.compile(r'^Dart/', re.I)),
    ('Reqwest', re.compile(r'reqwest', re.I)),
]


@lru_cache(maxsize=4096)
def _classify_ua(ua):
    ua = (ua or '').strip()
    if not ua:
        return ('script', 'Empty User-Agent', '')
    if ua.startswith('Roamly'):
        return ('app', 'Roamly app', '')
    for name, cat, rx in _BOT_RES:
        if rx.search(ua):
            return ('bot', name, cat)
    for name, rx in _TRACKING_APPS:
        if rx.search(ua):
            return ('app', name, '')
    for name, rx in _SCRIPTS:
        if rx.search(ua):
            return ('script', name, '')
    m = _GENERIC_BOT.search(ua)
    if m:
        return ('bot', m.group(1)[:60], 'other')
    # A browser always says Mozilla/5.0 (or, very old, Opera/). Anything else
    # is some tool we have no name for.
    if not ua.startswith(('Mozilla/', 'Opera/')):
        return ('script', ua.split('/')[0].split(' ')[0][:60] or 'Unknown', '')
    return ('browser', '', '')


def classify_client(ua, app_header='', path=''):
    """(kind, name, bot_category) for one request. See the module docstring."""
    if path.startswith('/api/hw/'):
        return ('app', 'Roamly tracker', '')
    if app_header == 'app':
        return ('app', 'Roamly app', '')
    return _classify_ua((ua or '')[:500])


def referrer_domain(referer, own_host=''):
    """The host of an external Referer, lowercased, without ``www.`` or a port.

    Blank for no Referer, a same-site one (``own_host``), or one that does not
    parse. Only the host is kept: a search query or a private URL in the
    path never reaches the log.
    """
    if not referer:
        return ''
    try:
        parts = urlsplit(referer.strip())
        host = (parts.hostname or '').lower()
    except ValueError:
        return ''
    if not host:
        return ''
    if host.startswith('www.'):
        host = host[4:]
    own = (own_host or '').lower().split(':')[0]
    if own.startswith('www.'):
        own = own[4:]
    if own and host == own:
        return ''
    if parts.scheme == 'android-app':
        return f'app:{host}'[:253]
    return host[:253]


_REFERRER_GROUPS = [
    ('search', re.compile(
        r'(^|\.)(google\.[a-z.]+|bing\.com|duckduckgo\.com|search\.yahoo\.com|yahoo\.com|yandex\.[a-z.]+'
        r'|baidu\.com|ecosia\.org|search\.brave\.com|startpage\.com|qwant\.com|kagi\.com|mojeek\.com'
        r'|ya\.ru|naver\.com|seznam\.cz|so\.com|sogou\.com)$')),
    ('ai', re.compile(
        r'(^|\.)(chatgpt\.com|chat\.openai\.com|perplexity\.ai|claude\.ai|gemini\.google\.com'
        r'|copilot\.microsoft\.com|you\.com|phind\.com|poe\.com|chat\.mistral\.ai|deepseek\.com)$')),
    ('social', re.compile(
        r'(^|\.)(facebook\.com|fb\.com|m\.facebook\.com|l\.facebook\.com|instagram\.com|t\.co|twitter\.com'
        r'|x\.com|linkedin\.com|lnkd\.in|reddit\.com|old\.reddit\.com|youtube\.com|youtu\.be|tiktok\.com'
        r'|pinterest\.[a-z.]+|bsky\.app|threads\.net|mastodon\.social|discord\.com|t\.me|telegram\.org'
        r'|whatsapp\.com|snapchat\.com|tumblr\.com|vk\.com)$')),
    ('community', re.compile(
        r'(^|\.)(news\.ycombinator\.com|lobste\.rs|github\.com|gitlab\.com|codeberg\.org|producthunt\.com'
        r'|alternativeto\.net|stackoverflow\.com|medium\.com|substack\.com|dev\.to|lemmy\.[a-z.]+'
        r'|selfh\.st|awesome-selfhosted\.net)$')),
]


def referrer_category(domain):
    """direct / app / search / ai / social / community / other for a stored
    referrer domain. ``app`` is an Android app that opened the link (Gmail,
    a chat app), which sends ``android-app://<package>`` as its Referer."""
    if not domain:
        return 'direct'
    if domain.startswith('app:'):
        return 'app'
    for name, rx in _REFERRER_GROUPS:
        if rx.search(domain):
            return name
    return 'other'


# Paths that exist only on other software. Roamly serves none of them, so a
# request for one is a scanner looking for a known hole. Anchored at the root
# where the real thing lives there, to keep Roamly's own routes out.
_PROBE = re.compile(
    r'\.(php\d?|asp|aspx|jsp|cgi|pl|env|ini|bak|old|swp|sql|log|yml|yaml|toml|cfg|conf|config)(\?|/|$)'
    r'|(^|/)\.(env|git|svn|hg|aws|ssh|docker|vscode|idea|htaccess|htpasswd|DS_Store|npmrc|bash_history)(/|$|\.)'
    r'|(^|/)(wp-admin|wp-login|wp-content|wp-includes|wp-json|wordpress|xmlrpc)(/|$|\.)'
    r'|(^|/)(phpmyadmin|phpMyAdmin|pma|myadmin|mysql|adminer|phpinfo)(/|$|\.)'
    r'|^/(cgi-bin|boaform|HNAP1|actuator|server-status|server-info|solr|vendor|owa|ecp|autodiscover'
    r'|_ignition|telescope|manager/html|jenkins|druid|geoserver|remote/login|global-protect|sslvpn'
    r'|webui|setup\.cgi|cgi|shell|console|api/v1/pods|containers/json|version|\.well-known/security\.txt\.php'
    r'|login\.action|struts|axis2|jmx-console|invoker|hudson|nifi|portal/redlion|dns-query|mgmt'
    r'|developmentserver|ReportServer|sitecore|magento|joomla|administrator|typo3|umbraco|bitrix'
    r'|aws|backup|backups|old|bak|test\.php|info\.php|config\.json|credentials|secrets)(/|$|\.|\?)'
    r'|\.\./|%2e%2e|%252e|/etc/passwd|win\.ini|\$\{jndi:',
    re.I)


@lru_cache(maxsize=8192)
def is_probe(path):
    return bool(path) and bool(_PROBE.search(path))


_BROWSERS = [
    ('Samsung Internet', re.compile(r'SamsungBrowser')),
    ('Edge', re.compile(r'Edg(e|A|iOS)?/')),
    ('Opera', re.compile(r'OPR/|Opera')),
    ('Vivaldi', re.compile(r'Vivaldi')),
    ('Brave', re.compile(r'Brave')),
    ('Firefox', re.compile(r'Firefox/|FxiOS')),
    ('Chrome', re.compile(r'Chrome/|CriOS')),
    ('Safari', re.compile(r'Safari/')),
]
_OSES = [
    ('Android', re.compile(r'Android')),
    ('iOS', re.compile(r'iPhone|iPad|iPod')),
    ('Windows', re.compile(r'Windows')),
    ('macOS', re.compile(r'Mac OS X|Macintosh')),
    ('ChromeOS', re.compile(r'CrOS')),
    ('Linux', re.compile(r'Linux|X11')),
]


@lru_cache(maxsize=4096)
def browser_family(ua):
    for name, rx in _BROWSERS:
        if rx.search(ua or ''):
            return name
    return 'Other'


@lru_cache(maxsize=4096)
def os_family(ua):
    for name, rx in _OSES:
        if rx.search(ua or ''):
            return name
    return 'Other'
