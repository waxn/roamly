// Journal lock: the unlock overlay shared by Journals and the Ask chat.
// (tracker/journal_lock.py has the rules; this only asks the user.)
//
// Loaded by tracker/_journal_lock.html with data-page="journals" or "ask".
//   window.RoamlyJournalLock.open({cancellable}) → Promise<boolean>
// On Journals the page's own fetches answer 423 while locked: the first one
// opens the overlay. A page that loaded locked reloads after the unlock; one
// that locked while open just closes it, so text being typed survives and the
// user saves again.
//
// Like the app, Journals locks again when you leave: the tab hidden for
// AWAY_MS, or the page closed or left (the server also forgets an unlock after
// 15 idle minutes).
(function () {
    'use strict';
    const script = document.currentScript;
    const PAGE = (script && script.dataset.page) || '';
    const LOADED_LOCKED = !!(script && script.dataset.locked);
    const API = '/api/journals/lock/';
    const AWAY_MS = 30000;

    function csrf() {
        const m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]*)/);
        return m ? decodeURIComponent(m[1]) : '';
    }

    const nativeFetch = window.fetch.bind(window);

    async function post(url, body) {
        const r = await nativeFetch(url, {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
            body: JSON.stringify(body || {}),
        });
        let data = {};
        try { data = await r.json(); } catch (e) {}
        return { ok: r.ok, status: r.status, data };
    }

    async function getJSON(url) {
        const r = await nativeFetch(url, { credentials: 'same-origin' });
        let data = {};
        try { data = await r.json(); } catch (e) {}
        return { ok: r.ok, status: r.status, data };
    }

    const CSS = `
.rjl-overlay{position:fixed;inset:0;z-index:8500;display:flex;align-items:center;justify-content:center;
  padding:16px;background:color-mix(in srgb,var(--bg,#14160f) 88%,transparent);backdrop-filter:blur(6px);}
.rjl-overlay[hidden]{display:none;}
.rjl-card{width:100%;max-width:380px;background:var(--bg-card,#1b1e15);color:var(--text,#e9e5d8);
  border:1px solid var(--border,#30352a);border-radius:var(--r-card,0);padding:28px 24px;
  box-shadow:0 8px 30px rgba(0,0,0,.35);text-align:center;}
.rjl-icon{width:40px;height:40px;margin:0 auto 10px;color:var(--primary,#e8763d);}
.rjl-title{font-family:var(--font-display,inherit);font-size:1.3rem;font-weight:600;margin:0 0 6px;}
.rjl-sub{color:var(--text-muted,#a9a794);font-size:.88rem;line-height:1.5;margin:0 0 18px;}
.rjl-form{display:flex;flex-direction:column;gap:10px;text-align:left;}
.rjl-form label{font-size:.78rem;font-weight:700;color:var(--text-muted,#a9a794);}
.rjl-input{width:100%;box-sizing:border-box;padding:.65rem .9rem;background:var(--bg-input,var(--bg,#1e2118));
  border:1px solid var(--border,#30352a);border-radius:var(--r-control,0);color:var(--text,#e9e5d8);
  font:inherit;font-size:1rem;}
.rjl-input.rjl-pin{text-align:center;letter-spacing:.5em;font-size:1.3rem;}
.rjl-input:focus{outline:none;border-color:var(--primary,#e8763d);}
.rjl-btn{width:100%;padding:.75rem;border:none;border-radius:var(--r-control,0);cursor:pointer;
  background:var(--primary,#e8763d);color:var(--on-primary,#14160f);font:inherit;font-weight:600;}
.rjl-btn[disabled]{opacity:.6;cursor:default;}
.rjl-btn.rjl-ghost{background:transparent;color:var(--text,#e9e5d8);border:1px solid var(--border,#30352a);}
.rjl-err{color:var(--danger,#d4553f);font-size:.85rem;min-height:1.2em;margin:4px 0 0;}
.rjl-ok{color:var(--text-muted,#a9a794);font-size:.85rem;}
.rjl-links{display:flex;flex-wrap:wrap;justify-content:center;gap:4px 16px;margin-top:16px;}
.rjl-link{background:none;border:none;padding:0;color:var(--primary,#e8763d);font:inherit;font-size:.85rem;
  font-weight:600;cursor:pointer;}
.rjl-link:hover{text-decoration:underline;}
.rjl-or{display:flex;align-items:center;gap:10px;color:var(--text-dim,#706e5d);font-size:.75rem;margin:14px 0;}
.rjl-or::before,.rjl-or::after{content:"";flex:1;height:1px;background:var(--border,#30352a);}
.rjl-wait{display:flex;flex-direction:column;gap:14px;align-items:center;}
.rjl-phone{position:relative;width:96px;height:96px;display:flex;align-items:center;justify-content:center;
  color:var(--primary,#e8763d);}
.rjl-phone svg{position:relative;width:40px;height:40px;}
.rjl-phone::before,.rjl-phone::after{content:"";position:absolute;inset:18px;border-radius:50%;
  border:1.5px solid currentColor;opacity:0;animation:rjl-ping 2.4s cubic-bezier(.2,.6,.3,1) infinite;}
.rjl-phone::after{animation-delay:1.2s;}
.rjl-phone.rjl-done::before,.rjl-phone.rjl-done::after{animation:none;opacity:0;}
@keyframes rjl-ping{0%{transform:scale(.7);opacity:.55;}100%{transform:scale(1.35);opacity:0;}}
.rjl-timer{width:100%;display:flex;flex-direction:column;gap:6px;}
.rjl-bar{height:3px;border-radius:2px;background:var(--border,#30352a);overflow:hidden;}
.rjl-bar>i{display:block;height:100%;width:100%;background:var(--primary,#e8763d);transform-origin:left;}
.rjl-left{font-family:var(--font-mono,ui-monospace,monospace);font-size:.75rem;color:var(--text-dim,#706e5d);}
@media (prefers-reduced-motion:reduce){.rjl-phone::before,.rjl-phone::after{animation:none;opacity:0;}}
`;

    const LOCK_SVG = '<svg class="rjl-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/>'
        + '<path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';

    let el = null, state = null, pending = null, pollTimer = null, cancellable = false;

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function build() {
        if (el) return;
        const style = document.createElement('style');
        style.textContent = CSS;
        document.head.appendChild(style);
        el = document.createElement('div');
        el.className = 'rjl-overlay';
        el.hidden = true;
        el.setAttribute('role', 'dialog');
        el.setAttribute('aria-modal', 'true');
        el.setAttribute('aria-label', 'Unlock journals');
        el.innerHTML = '<div class="rjl-card"></div>';
        document.body.appendChild(el);
        el.addEventListener('keydown', e => {
            if (e.key === 'Escape' && cancellable) { e.preventDefault(); finish(false); }
        });
    }

    function card() { return el.querySelector('.rjl-card'); }

    function stopPoll() {
        if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    }

    function finish(ok) {
        stopPoll();
        dropRequest();   // closes the dialog on the phone too
        el.hidden = true;
        const p = pending;
        pending = null;
        if (p) p(ok);
    }

    function renderMain(msg) {
        const hasPin = state && state.has_pin;
        const phones = state && state.devices && state.devices.length;
        const lockedOut = state && state.pin_locked_out;
        let html = LOCK_SVG + '<h2 class="rjl-title">Journals are locked</h2>';
        if (hasPin && !lockedOut) {
            html += '<p class="rjl-sub">Enter your journal PIN.</p>'
                + '<form class="rjl-form" data-f="pin" autocomplete="off">'
                + '<input class="rjl-input rjl-pin" type="password" inputmode="numeric" pattern="[0-9]*" maxlength="8" '
                + 'aria-label="Journal PIN" autocomplete="off" required>'
                + '<button class="rjl-btn" type="submit">Unlock</button>'
                + '<p class="rjl-err" role="alert">' + esc(msg || '') + '</p></form>';
        } else if (lockedOut) {
            html += '<p class="rjl-sub">Too many wrong PINs. Unlock with your password instead.</p>';
        } else {
            html += '<p class="rjl-sub">Unlock from your phone, or with your password.</p>'
                + '<p class="rjl-err" role="alert">' + esc(msg || '') + '</p>';
        }
        if (phones) {
            if (hasPin && !lockedOut) html += '<div class="rjl-or">or</div>';
            html += '<button class="rjl-btn rjl-ghost" type="button" data-a="phone">Approve in the Roamly app</button>';
        }
        html += '<div class="rjl-links">'
            + '<button class="rjl-link" type="button" data-a="password">Use my password</button>'
            + (hasPin && state.email_available ? '<button class="rjl-link" type="button" data-a="email">Forgot PIN?</button>' : '')
            + (cancellable ? '<button class="rjl-link" type="button" data-a="cancel">Not now</button>' : '')
            + '</div>';
        card().innerHTML = html;
        const f = card().querySelector('form[data-f="pin"]');
        if (f) {
            const input = f.querySelector('input');
            setTimeout(() => input.focus(), 30);
            f.addEventListener('submit', async e => {
                e.preventDefault();
                const btn = f.querySelector('button');
                btn.disabled = true;
                const r = await post(API + 'unlock/', { pin: input.value.trim() });
                btn.disabled = false;
                if (r.ok) return finish(true);
                if (r.data.need === 'password') { state.pin_locked_out = true; return renderPassword(r.data.error); }
                input.value = '';
                f.querySelector('.rjl-err').textContent = r.data.error || 'That did not work.';
                input.focus();
            });
        } else {
            const first = card().querySelector('button');
            if (first) setTimeout(() => first.focus(), 30);
        }
        wireActions();
    }

    function renderPassword(msg) {
        const totp = state && state.totp_enabled;
        card().innerHTML = LOCK_SVG + '<h2 class="rjl-title">Unlock with your password</h2>'
            + '<p class="rjl-sub">' + (totp ? 'Your account password and a code from your authenticator app.' : 'Your account password.') + '</p>'
            + '<form class="rjl-form" data-f="pw">'
            + '<label for="rjl-pw">Password</label><input class="rjl-input" id="rjl-pw" type="password" autocomplete="current-password" required>'
            + (totp ? '<label for="rjl-totp">Authenticator or backup code</label><input class="rjl-input" id="rjl-totp" inputmode="numeric" autocomplete="one-time-code" required>' : '')
            + '<button class="rjl-btn" type="submit">Unlock</button>'
            + '<p class="rjl-err" role="alert">' + esc(msg || '') + '</p></form>'
            + '<div class="rjl-links"><button class="rjl-link" type="button" data-a="back">Back</button></div>';
        const f = card().querySelector('form');
        setTimeout(() => f.querySelector('input').focus(), 30);
        f.addEventListener('submit', async e => {
            e.preventDefault();
            const btn = f.querySelector('button');
            btn.disabled = true;
            const body = { password: f.querySelector('#rjl-pw').value };
            const t = f.querySelector('#rjl-totp');
            if (t) body.totp_code = t.value.trim();
            const r = await post(API + 'unlock/', body);
            btn.disabled = false;
            if (r.ok) { state.pin_locked_out = false; return finish(true); }
            f.querySelector('.rjl-err').textContent = r.data.error || 'That did not work.';
        });
        wireActions();
    }

    const PHONE_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
        + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="2.5" width="12" height="19" rx="2.5"/>'
        + '<path d="M10.5 18.5h3"/></svg>';

    let openRequest = null;   // this browser's request, denied when the user gives up on it

    function dropRequest() {
        if (openRequest) post(API + 'request/' + openRequest + '/deny/').catch(() => {});
        openRequest = null;
    }

    async function renderPhone() {
        card().innerHTML = '<h2 class="rjl-title">Open Roamly on your phone</h2>'
            + '<div class="rjl-wait"><div class="rjl-phone">' + PHONE_SVG + '</div>'
            + '<p class="rjl-sub">The request pops up in the app as soon as it\'s open. '
            + 'Confirm it\'s you there. There\'s no notification, so open the app yourself.</p>'
            + '<div class="rjl-timer" hidden><div class="rjl-bar"><i></i></div><span class="rjl-left"></span></div>'
            + '<p class="rjl-err" role="alert"></p></div>'
            + '<div class="rjl-links"><button class="rjl-link" type="button" data-a="back">Use another way</button></div>';
        wireActions();
        const err = card().querySelector('.rjl-err');
        const ring = card().querySelector('.rjl-phone');
        const timer = card().querySelector('.rjl-timer');
        const bar = timer.querySelector('i');
        const left = timer.querySelector('.rjl-left');
        const stop = msg => {
            ring.classList.add('rjl-done');
            timer.hidden = true;
            openRequest = null;
            err.innerHTML = esc(msg) + ' <button class="rjl-link" type="button" data-a="phone">Send again</button>';
            wireActions();
        };
        const r = await post(API + 'request/');
        if (!r.ok) return stop(r.data.error || 'Could not reach your phone.');
        const id = openRequest = r.data.id;
        const total = (r.data.expires_in || 120) * 1000;
        const until = Date.now() + total;
        timer.hidden = false;
        const draw = () => {
            const ms = Math.max(0, until - Date.now());
            bar.style.transform = 'scaleX(' + (ms / total) + ')';
            const s = Math.ceil(ms / 1000);
            left.textContent = 'Expires in ' + Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
        };
        draw();
        const tick = async () => {
            if (el.hidden || openRequest !== id) return;
            draw();
            const s = await getJSON(API + 'request/' + id + '/');
            if (openRequest !== id) return;
            if (s.data.status === 'approved') { openRequest = null; return finish(true); }
            if (s.data.status === 'denied') return stop('It was declined on your phone.');
            if (s.data.status === 'expired' || Date.now() > until) return stop('The request expired.');
            pollTimer = setTimeout(tick, 1000);
        };
        pollTimer = setTimeout(tick, 1000);
    }

    async function sendEmail() {
        const r = await post('/api/journals/pin-reset/');
        if (r.ok) {
            renderMain();
            if (window.roamlyToast) window.roamlyToast('Check your email for a link to set a new PIN.');
        } else if (r.data.need === 'password') {
            renderPassword(r.data.error);
        } else {
            renderMain(r.data.error || 'Could not send the email.');
        }
    }

    function wireActions() {
        card().querySelectorAll('[data-a]').forEach(b => b.addEventListener('click', () => {
            stopPoll();
            const a = b.dataset.a;
            if (a !== 'phone') dropRequest();
            if (a === 'phone') renderPhone();
            else if (a === 'password') renderPassword();
            else if (a === 'email') sendEmail();
            else if (a === 'back') renderMain();
            else if (a === 'cancel') finish(false);
        }));
    }

    async function open(opts) {
        opts = opts || {};
        build();
        if (pending) return new Promise(res => { const prev = pending; pending = ok => { prev(ok); res(ok); }; });
        cancellable = !!opts.cancellable;
        const s = await getJSON(API);
        state = s.data || {};
        if (s.ok && state.unlocked) return true;
        el.hidden = false;
        renderMain();
        return new Promise(res => { pending = res; });
    }

    window.RoamlyJournalLock = { open, post, getJSON };

    if (PAGE !== 'journals') return;

    // Journals: any journal API answering 423 means this session is locked.
    let prompting = false;
    let reloading = false;      // our own reload after an unlock: not "leaving"

    function relockNow() {
        // keepalive, so it still goes out while the page is being torn down.
        try {
            nativeFetch(API + 'relock/', {
                method: 'POST', credentials: 'same-origin', keepalive: true,
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() }, body: '{}',
            }).catch(() => {});
        } catch (e) {}
    }

    function prompt() {
        if (prompting) return;
        prompting = true;
        open().then(ok => {
            prompting = false;
            if (ok && LOADED_LOCKED) { reloading = true; location.reload(); }
        });
    }

    let hiddenAt = 0;
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') { hiddenAt = Date.now(); return; }
        // Away to approve on the phone (same device): the overlay is still up.
        if (hiddenAt && Date.now() - hiddenAt >= AWAY_MS && !pending) {
            hiddenAt = 0;
            // Lock first, then ask: the overlay reads the state the relock left.
            nativeFetch(API + 'relock/', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() }, body: '{}',
            }).catch(() => {}).then(prompt);
        }
        hiddenAt = 0;
    });
    // Leaving the page (closing the tab, going elsewhere) locks too.
    window.addEventListener('pagehide', () => { if (!reloading) relockNow(); });
    // Back/forward cache: the page comes back as it was left, journal text and
    // all, though the server locked it on the way out.
    window.addEventListener('pageshow', e => { if (e.persisted) prompt(); });
    window.fetch = async function (input, init) {
        const resp = await nativeFetch(input, init);
        if (resp.status === 423) {
            const url = typeof input === 'string' ? input : (input && input.url) || '';
            if (url.indexOf('/api/journals/') !== -1 && !prompting) {
                prompting = true;
                open().then(ok => {
                    prompting = false;
                    if (!ok) return;
                    if (LOADED_LOCKED) { reloading = true; location.reload(); }
                    else if (window.roamlyToast) window.roamlyToast('Unlocked. Try that again.');
                });
            }
        }
        return resp;
    };

    function start() {
        if (LOADED_LOCKED) prompt();
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
