# Legal pages: hosted and self-hosted editions

_Read when: Terms, privacy policy, notices, signup consent, `ROAMLY_HOSTED`, LICENSE, or adding anything that collects data, sets a cookie, makes an outbound request or bundles third-party code or data._

**Two editions, one switch.** `settings.ROAMLY_HOSTED` (env `ROAMLY_HOSTED`, default false) picks which legal pages `/terms/` and `/privacy/` render. `views._legal_edition()` returns `'hosted'` or `'selfhosted'` and the views render `tracker/legal/{terms,privacy}_<edition>.html`. Both extend `tracker/legal/base.html` (nav, footer, CSS, `CUSTOM_JS_SNIPPET` injection — a new legal template needs no injection line of its own). **Both privacy pages are in numbered legal form** (2026-12): articles `1.`…, clauses numbered by hand (`<div class="cl"><span class="cn">3.2</span>…`, so cross-references like "Article 5" stay stable), lettered sub-clauses, defined terms, and "Schedule 1" (outbound recipients) and "Schedule 2" (cookies) tables, all inside `<div class="legal-doc">` (styles in `base.html`). Cross-references are written by hand: renumbering an article means updating the links. The terms pages are still in the older lowercase house style. `/notices/` (`notices_view`, `legal/notices.html`) is edition-independent: licenses and data credits. The old `tracker/privacy.html` / `terms.html` are gone.

**Self-hosted (default)** describes what the *software* does and names the instance operator as the party responsible. It deliberately promises nothing about encryption, backups or retention beyond the software's behaviour, and says the Roamly authors hold no data and are not a party. **Hosted** is the service agreement for the maintainer's public instance: 18+, free as-is service, no warranty, US$50 cap, no-covert-tracking clause, copyright-notice process, explicit "not encrypted at rest / shared server / operator can read everything / Cloudflare sees traffic", Maine-based governing law via config.

**Nothing personal ships in the image.** `LEGAL_OPERATOR_NAME` and `LEGAL_GOVERNING_LAW` are env vars (exposed to templates by `context_processors.custom_js_snippet` along with `HOSTED_SERVICE` and `LEGAL_VERSION`); unset, the hosted pages fall back to "the operator of this service" / "the jurisdiction where the operator resides". The contact address is the existing `SiteConfig.contact_email` (Admin panel → Contact), shown as `CONTACT_EMAIL`. `docker-compose.yml` enumerates env vars, so the three are in both `docker-compose.yml` and `.example`, and in `.env.example`.

**Retention on the privacy page is live.** `privacy_view` passes `SiteConfig.access_log_retention_days` / `event_log_retention_days` (0 = keep forever, for both) so the page states what the instance does. If custom JS is configured, both privacy pages say so (`CUSTOM_JS_SNIPPET` truthy).

**Signup clickwrap (hosted only).** `signup.html` renders a required `accept_terms` checkbox when `HOSTED_SERVICE`; `signup_view` rejects a POST without it (non-field error) and writes `terms=<LEGAL_VERSION>; confirmed 18+` into the `description` of the `signup` `ActionLog` row. Signup completes in a later request when email verification is on, so the note is stashed in `session['pending_verify']['terms']` and written by `verify_view`. No model or migration: the acceptance record is the signup log row, which is kept for `event_log_retention_days` (default forever). Self-hosted signup is unchanged. Existing hosted accounts predate the checkbox: tell them the terms changed.

**`LEGAL_VERSION`** (`roamly/settings.py`, a date string) is the "last updated" shown on the pages and recorded at signup. Bump it when the substance of either document changes.

**`LICENSE` is AGPL-3.0** (added 2026-11; the repo had none, so all rights were reserved by default). The terms and `/notices/` point to it and to the source repo (AGPL §13: users of a networked instance must be offered its source).

**When you change X, update Y** — the pages are only as true as this list is complete:
- a new outbound request (any `requests.`, `urlopen`, tile URL, SDK, routing/snapping provider) → the "who gets your data" table in **both** privacy pages, and `notices.html` if it has attribution terms;
- a new cookie, localStorage key or `set_cookie` → the cookie tables (both privacy pages);
- a new model that stores personal data, a new log, or a retention change → "what we collect" and the retention table;
- a new bundled library, font, dataset or map provider → `notices.html` (and check its license is AGPL-compatible and its attribution is shown);
- a new feature that shares or reveals location to other people → the "other people" section and the no-covert-tracking clause in the terms;
- anything that touches children, health data or payments → stop and get a lawyer.

**Known gaps** (flagged, not fixed): provenance and licenses of `static/tracker/data/world-countries.json` and `us-states.json` are not recorded in the repo; the Android app shows no in-app link to the privacy policy (Health Connect's rationale screen should point at it); the official APK's Firebase project belongs to the maintainer; no DMCA agent is registered; accounts that predate the hosted checkbox never accepted the current terms.

Battery logging (2026-12-19, same `LEGAL_VERSION` date): both privacy pages describe the opt-in battery snapshots (clause 2.4 self-hosted, 3.3 list hosted), kept until account deletion and shown only to the owner. Other apps' use (2026-12-23, `LEGAL_VERSION` bumped; its own switch, "Include other apps", plus Android's Usage access) is part of the same clauses. Tested by `test_privacy_describes_battery_logging`.

Backup server media (2026-12-20, `LEGAL_VERSION` bumped): both privacy pages now say the backup server holds a copy of photos and other uploads by default (media mirroring, `tracker/ha/media.py`), that the copy travels encrypted between the servers, and that the Cloudflare DNS API row applies only to the DNS-switch failover method (the tunnel-connector method uses no Cloudflare API).

Admin diagnostics (2026-12-19, `LEGAL_VERSION` bumped): both privacy pages list the access log's referrer **domain** (never the page or search terms), `utm_source`, app version and bot classification, the new **upload log** (same retention as the access log, deleted with the account) and the extra daily totals. Tested by `test_privacy_describes_referrers_and_the_upload_log`.

Activity links (2026-12-22, `LEGAL_VERSION` bumped): both privacy pages say what a public activity link shows and that it keeps no list of who opened it.

Water data (coastlines, lakes, ferry routes, for boat detection) is one more Overpass download: it sends the same visited-area bounding boxes as roads and subway, so the Overpass row and the OSM attribution now name it. Last audit of the schedule against the code (2026-12-01) added road snapping/routing (Mapbox or a user's OSRM), geoBoundaries and the MapLibre font server; `LEGAL_VERSION` was bumped to match.

Tests: `tracker/tests/test_legal.py` (edition selection, load-bearing sentences, retention text, signup gate incl. the email-verification path).
