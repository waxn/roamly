// Shared UI helpers for every page (extracted from base.html): snapshot control,
// sortable headers, roamlyFetch.

        // Classic's phone tab bar scrolls sideways once its tabs outgrow the
        // screen (base.css); start it with the current page's tab in view.
        (function() {
            const inner = document.querySelector('.bottom-nav-inner');
            const active = inner && inner.querySelector('a.active');
            if (!active || inner.scrollWidth <= inner.clientWidth) return;
            inner.scrollLeft = active.offsetLeft - (inner.clientWidth - active.offsetWidth) / 2;
        })();

        // Shared "updated X ago · ↻ Recalculate" control for snapshot-backed
        // pages (Stats / Visits / Places). A page includes #snapshot-bar in its
        // header, calls setSnapshotUpdated(computed_at) when its data loads, and
        // defines window.onSnapshotReady to re-fetch after a recalculation.
        (function() {
            function relTime(iso) {
                if (!iso) return 'never';
                const s = (Date.now() - new Date(iso)) / 1000;
                if (s < 60) return 'just now';
                if (s < 3600) return Math.floor(s / 60) + 'm ago';
                if (s < 86400) return Math.floor(s / 3600) + 'h ago';
                return Math.floor(s / 86400) + 'd ago';
            }
            window.setSnapshotUpdated = function(iso) {
                const el = document.getElementById('snapshot-updated');
                if (!el) return;
                el.textContent = iso ? ('updated ' + relTime(iso)) : 'not computed yet';
                el.title = iso ? new Date(iso).toLocaleString() : '';
            };
            const btn = document.getElementById('snapshot-recalc');
            if (!btn) return;
            let polling = false;
            function finish() {
                polling = false;
                btn.disabled = false;
                btn.innerHTML = '↻ Recalculate';
            }
            async function poll() {
                let s;
                try {
                    s = await window.roamlyFetch('/api/stats/recompute/status/', {toast: false});
                } catch (e) {
                    // A failed status poll used to be treated as COMPLETION: the
                    // button reset and setSnapshotUpdated(undefined) overwrote a
                    // perfectly good "updated 5m ago" with "not computed yet",
                    // which is actively wrong. Leave the displayed timestamp
                    // alone and say the check failed.
                    finish();
                    if (window.roamlyToast) {
                        window.roamlyToast("Couldn't check whether the recalculation finished. "
                            + 'It may still be running — reload in a minute.', {type: 'error'});
                    }
                    return;
                }
                if (s.status === 'running') { setTimeout(poll, 2000); return; }
                finish();
                if (s.status === 'error') {
                    if (window.roamlyToast) {
                        window.roamlyToast('The recalculation failed. Your existing stats are unchanged.',
                                           {type: 'error'});
                    }
                    return;   // again: do NOT blank the timestamp
                }
                window.setSnapshotUpdated(s.computed_at);
                if (typeof window.onSnapshotReady === 'function') window.onSnapshotReady();
            }
            btn.addEventListener('click', async function() {
                if (polling) return;
                polling = true;
                btn.disabled = true;
                btn.innerHTML = '<span class="spinner" style="width:0.85rem;height:0.85rem;border-width:2px;"></span> Recalculating…';
                try {
                    // The POST's failure used to be swallowed by an empty catch
                    // and the poll started anyway, so a rejected request looked
                    // exactly like a running one.
                    await window.roamlyFetch('/api/stats/recompute/', {
                        method: 'POST', errorMessage: "Couldn't start the recalculation"});
                } catch (e) {
                    finish();
                    return;
                }
                setTimeout(poll, 1200);
            });
        })();

        // ── Sortable table headers ─────────────────────────────────────────
        // data_table and visits mark sort columns with <th class="sortable"
        // onclick=...>, which a keyboard cannot reach and a screen reader does
        // not announce as a control. Rather than editing 28 tags, make them all
        // operable here, and keep aria-sort in step with the arrow glyph — the
        // attribute was previously used nowhere in the app.
        (function() {
            function syncAriaSort(root) {
                (root || document).querySelectorAll('th.sortable').forEach(function(th) {
                    if (!th.hasAttribute('tabindex')) {
                        th.tabIndex = 0;
                        th.setAttribute('role', 'columnheader');
                        th.setAttribute('aria-label',
                            (th.textContent || '').trim() + ' — activate to sort');
                    }
                    const arrow = th.querySelector('.sort-arrow');
                    const glyph = arrow ? (arrow.textContent || '').trim() : '';
                    th.setAttribute('aria-sort',
                        glyph.includes('▲') ? 'ascending'
                        : glyph.includes('▼') ? 'descending' : 'none');
                });
            }
            document.addEventListener('keydown', function(ev) {
                if (ev.key !== 'Enter' && ev.key !== ' ') return;
                const th = ev.target.closest && ev.target.closest('th.sortable');
                if (!th) return;
                ev.preventDefault();
                th.click();
                setTimeout(syncAriaSort, 0);
            });
            document.addEventListener('click', function(ev) {
                if (ev.target.closest && ev.target.closest('th.sortable')) {
                    setTimeout(syncAriaSort, 0);
                }
            });
            // Headers can be re-rendered with the table body.
            new MutationObserver(function() { syncAriaSort(); })
                .observe(document.documentElement, {childList: true, subtree: true});
            syncAriaSort();
        })();

        // ── escHtml ────────────────────────────────────────────────────────────
        // The one HTML escaper. Pages used to carry ~40 local copies, several of
        // which crashed on a number (`s.replace` on 0) or printed "null"/"undefined".
        // Text and attribute values both: & < > " ' are escaped.
        // plural(3, 'point') -> "3 points"; plural(1, 'city', 'cities') -> "1 city".
        // Counts are localised (1,204). Replaces the "point(s)" shorthand.
        if (!window.plural) {
            window.plural = function(n, one, many) {
                const num = Number(n) || 0;
                return num.toLocaleString() + ' ' + (num === 1 ? one : (many || one + 's'));
            };
        }
        if (!window.escHtml) {
            window.escHtml = function(s) {
                return String(s ?? '').replace(/[&<>"']/g, function(c) {
                    return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
                });
            };
        }

        // ── RoamlyUnits ────────────────────────────────────────────────────────
        // Distances in the user's unit. The unit preference is the speed one
        // (localStorage roamly_speed_unit: 'kmh' | 'mph', default kmh; see
        // docs/claude/preferences.md) — mph means miles everywhere.
        //   RoamlyUnits.dist(12.34)          -> '12.3 km' | '7.7 mi'
        //   RoamlyUnits.dist(1234, {digits: 0}) -> '1,234 km'
        //   RoamlyUnits.distM(850)           -> '0.9 km'  (metres in)
        //   RoamlyUnits.value(km) / .unit()  -> number / 'km' | 'mi'
        // A null/NaN distance gives '—'. Digits default to 1, or 0 from 100 up.
        if (!window.RoamlyUnits) {
            const KM_PER_MI = 1.609344;
            const imperial = function() {
                try { return localStorage.getItem('roamly_speed_unit') === 'mph'; } catch (e) { return false; }
            };
            const value = function(km) { return imperial() ? km / KM_PER_MI : km; };
            const dist = function(km, opts) {
                const n = Number(km);
                if (km == null || !isFinite(n)) return '—';
                const v = value(n);
                const digits = (opts && opts.digits != null) ? opts.digits : (Math.abs(v) >= 100 ? 0 : 1);
                return v.toLocaleString(undefined, {minimumFractionDigits: digits, maximumFractionDigits: digits})
                    + (imperial() ? ' mi' : ' km');
            };
            window.RoamlyUnits = {
                KM_PER_MI: KM_PER_MI,
                imperial: imperial,
                unit: function() { return imperial() ? 'mi' : 'km'; },
                value: value,
                dist: dist,
                distM: function(m, opts) { return m == null ? '—' : dist(Number(m) / 1000, opts); },
            };
        }

        // ── roamlyRawFetch ─────────────────────────────────────────────────────
        // fetch(), except that a network failure resolves to a 503 JSON Response
        // ({error: 'Could not reach the server.'}) instead of rejecting. For the
        // many call sites that already check r.ok and show d.error next to the
        // control: without it, a dropped connection left their "Saving…" /
        // "Working…" text up forever. New code should prefer roamlyFetch.
        if (!window.roamlyRawFetch) {
            window.roamlyRawFetch = function(url, opts) {
                return fetch(url, opts).catch(function() {
                    const msg = navigator.onLine ? 'Could not reach the server.'
                                                 : "You're offline — this needs a connection.";
                    return new Response(JSON.stringify({error: msg}), {
                        status: 503, headers: {'Content-Type': 'application/json'}});
                });
            };
        }

        // Adventure PIN fields. The API never sends a set PIN back: it sends
        // has_pin and access_pin "••••••", a placeholder it ignores when posted.
        // RoamlyPin.fill(input, data) shows an empty field with "PIN set" as its
        // placeholder; RoamlyPin.value(input) is what to post: the placeholder
        // (keep the PIN) while the field is untouched, else what was typed, where
        // '' removes the PIN. Backspace/Delete in the empty field marks the PIN for
        // removal. RoamlyPin.saved(input, pin) records a successful save.
        if (!window.RoamlyPin) {
            window.RoamlyPin = {
                KEEP: '••••••',
                fill: function(input, data) {
                    if (!input) return;
                    const set = !!(data && (data.has_pin || data.access_pin));
                    if (input.dataset.pinNone === undefined) input.dataset.pinNone = input.placeholder || '';
                    input.value = '';
                    input.dataset.pinDirty = '';
                    input.dataset.pinSet = set ? '1' : '';
                    input.placeholder = set ? 'PIN set' : input.dataset.pinNone;
                    if (input._rlyPinBound) return;
                    input._rlyPinBound = true;
                    input.addEventListener('input', function() { input.dataset.pinDirty = '1'; });
                    input.addEventListener('keydown', function(ev) {
                        if ((ev.key === 'Backspace' || ev.key === 'Delete') && !input.value && input.dataset.pinSet) {
                            input.dataset.pinDirty = '1';
                            input.placeholder = 'PIN removed';
                        }
                    });
                },
                value: function(input) {
                    if (!input) return '';
                    const v = input.value.trim();
                    if (!v && input.dataset.pinSet && !input.dataset.pinDirty) return window.RoamlyPin.KEEP;
                    return v;
                },
                saved: function(input, pin) {
                    if (!input || pin === window.RoamlyPin.KEEP) return;
                    input.dataset.pinSet = pin ? '1' : '';
                    input.dataset.pinDirty = '';
                    if (!pin) input.placeholder = input.dataset.pinNone || '';
                },
            };
        }

        // roamlyToastFailure(response, 'Couldn't save the stop') toasts why a
        // response that wasn't ok failed: the server's {error} when it sent one,
        // else a line for the status. For the `if (r.ok) {…}` sites that had no else.
        if (!window.roamlyToastFailure) {
            window.roamlyToastFailure = async function(r, what) {
                let d = {};
                try { d = await r.clone().json(); } catch (e) { /* HTML error page */ }
                const why = (d && d.error) || (r.status >= 500 ? 'the server had a problem'
                                                               : 'request failed (' + r.status + ')');
                if (window.roamlyToast) window.roamlyToast(what + ': ' + why, {type: 'error'});
            };
        }

        // ── roamlyFetch ────────────────────────────────────────────────────────
        // One wrapper for the ~228 fetch() calls in this app. Roughly half had no
        // .catch() and half never checked response.ok, and because the error pages
        // return HTML a 500 made r.json() throw a parse error that either vanished
        // or reached the unhandledrejection net below — surfacing as the generic
        // "Something went wrong on this page." while the skeleton (still
        // aria-busy="true") stayed up forever.
        //
        //   roamlyFetch(url, {                 // everything fetch() takes, plus:
        //     csrf: true,                      // inject X-CSRFToken (default for
        //                                      // any non-GET)
        //     json: {...},                     // body + Content-Type in one
        //     busy: '#el' | Element,           // clears aria-busy, and on failure
        //                                      // replaces the contents with an
        //                                      // error + Retry
        //     retry: fn,                       // what Retry calls
        //     toast: false,                    // suppress the error toast
        //     errorMessage: 'Custom prefix',
        //   }) -> parsed JSON (or the Response for non-JSON replies)
        //
        // Throws RoamlyHttpError carrying the server's own `error` string, so call
        // sites can say what actually happened instead of guessing.
        (function() {
            if (window.roamlyFetch) return;

            function csrfToken() {
                const m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]*)/);
                if (m) return decodeURIComponent(m[1]);
                const el = document.querySelector('input[name=csrfmiddlewaretoken]');
                return el ? el.value : '';
            }

            class RoamlyHttpError extends Error {
                constructor(message, status, payload) {
                    super(message);
                    this.name = 'RoamlyHttpError';
                    this.status = status;
                    this.payload = payload;
                }
            }
            window.RoamlyHttpError = RoamlyHttpError;

            function resolveEl(x) {
                if (!x) return null;
                return typeof x === 'string' ? document.querySelector(x) : x;
            }

            function showBusyError(el, message, retry) {
                if (!el) return;
                el.removeAttribute('aria-busy');
                const wrap = document.createElement('div');
                wrap.className = 'rly-load-error';
                wrap.setAttribute('role', 'alert');
                const text = document.createElement('span');
                text.textContent = message;
                wrap.appendChild(text);
                if (retry) {
                    const btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'rly-retry-btn';
                    btn.textContent = 'Retry';
                    btn.onclick = function() { wrap.remove(); retry(); };
                    wrap.appendChild(btn);
                }
                el.innerHTML = '';
                el.appendChild(wrap);
            }

            window.roamlyFetch = async function(url, opts) {
                opts = Object.assign({}, opts || {});
                const busyEl = resolveEl(opts.busy);
                const method = (opts.method || 'GET').toUpperCase();
                const headers = Object.assign({}, opts.headers || {});

                if (opts.json !== undefined) {
                    opts.body = JSON.stringify(opts.json);
                    headers['Content-Type'] = headers['Content-Type'] || 'application/json';
                }
                const wantCsrf = opts.csrf !== undefined ? opts.csrf : method !== 'GET';
                if (wantCsrf && !headers['X-CSRFToken']) headers['X-CSRFToken'] = csrfToken();

                delete opts.json; delete opts.busy; delete opts.csrf;
                delete opts.retry; delete opts.toast; delete opts.errorMessage;
                opts.headers = headers;
                opts.method = method;

                const o = arguments[1] || {};
                let response;
                try {
                    response = await fetch(url, opts);
                } catch (e) {
                    const err = new RoamlyHttpError(
                        navigator.onLine ? 'Could not reach the server.'
                                         : "You're offline — this needs a connection.", 0, null);
                    fail(err);
                    throw err;
                }

                if (!response.ok) {
                    let payload = null, detail = '';
                    try {
                        payload = await response.json();
                        detail = (payload && (payload.error || payload.message)) || '';
                    } catch (e) { /* an HTML error page, not JSON */ }
                    if (!detail) {
                        detail = response.status === 403 ? 'You are not allowed to do that.'
                               : response.status === 404 ? 'That was not found.'
                               : response.status === 429 ? 'Too many requests — wait a moment and try again.'
                               : response.status >= 500 ? 'The server had a problem.'
                               : `Request failed (${response.status}).`;
                    }
                    const err = new RoamlyHttpError(detail, response.status, payload);
                    fail(err);
                    throw err;
                }

                if (busyEl) busyEl.removeAttribute('aria-busy');
                const ctype = response.headers.get('Content-Type') || '';
                if (ctype.includes('application/json')) return response.json();
                return response;

                function fail(err) {
                    const msg = o.errorMessage ? `${o.errorMessage}: ${err.message}` : err.message;
                    // A button passed as `busy` just stops working; the error
                    // box would otherwise replace the button's own contents.
                    if (busyEl && busyEl.tagName === 'BUTTON') busyEl.removeAttribute('aria-busy');
                    else if (busyEl) showBusyError(busyEl, msg, o.retry);
                    if (o.toast !== false && window.roamlyToast) {
                        window.roamlyToast(msg, {type: 'error'});
                    }
                }
            };
        })();
