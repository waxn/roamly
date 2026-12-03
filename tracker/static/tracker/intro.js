/* RoamlyIntro: the welcome tour (docs/claude/web-ui.md).

   The tour spans real page loads, so progress lives in localStorage
   (roamly_intro_active, roamly_intro_step = page index, roamly_intro_spot =
   highlight index on that page). Each page step has `spots`: CSS selectors
   (a comma list; the first one present and visible wins) with a title and a
   line of copy. A floating card glides from spot to spot, and a spotlight
   ring cuts each target out of a dimmed page. When nothing on a page matches,
   the card sits in the middle. The card's last position is kept in
   sessionStorage so it flies in from where it was on the previous page.

   Keys: Right/Enter next, Left back, Esc skip. Reduced motion (the OS setting
   or html[data-motion="calm"]) swaps the glides for fades.

   window.__RLY_INTRO__ = {pending, steps: [{url, title, body, spots: [{sel, title, body}]}]}
   is rendered by base.html; window.RoamlyIntro.start() replays the tour. */
(function () {
    'use strict';
    if (window.RoamlyIntro) return;
    const K_ACTIVE = 'roamly_intro_active', K_STEP = 'roamly_intro_step', K_SPOT = 'roamly_intro_spot', K_FROM = 'roamly_intro_from';

    function ls(k, v) {
        try {
            if (v === undefined) return localStorage.getItem(k);
            if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v);
        } catch (e) { return null; }
        return null;
    }
    function ss(k, v) {
        try {
            if (v === undefined) return sessionStorage.getItem(k);
            if (v === null) sessionStorage.removeItem(k); else sessionStorage.setItem(k, v);
        } catch (e) { return null; }
        return null;
    }
    function cfg() { return window.__RLY_INTRO__ || null; }
    function steps() { const c = cfg(); return (c && c.steps) || []; }
    function calm() {
        try {
            if (document.documentElement.getAttribute('data-motion') === 'calm') return true;
            return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        } catch (e) { return false; }
    }
    function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
    // The page's token (base.html puts it in the config), else the cookie.
    function csrf() {
        const c = cfg();
        if (c && c.csrf) return c.csrf;
        const m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return m ? decodeURIComponent(m[1]) : '';
    }

    const CSS = `
.rly-tour-veil { position: fixed; inset: 0; z-index: 9970; pointer-events: none; }
.rly-tour-ring {
    position: fixed; z-index: 9975; pointer-events: none; border-radius: 12px;
    box-shadow: 0 0 0 2px var(--primary), 0 0 0 6px color-mix(in srgb, var(--primary) 30%, transparent), 0 0 0 200vmax rgba(5, 6, 4, 0.58);
    transition: top 520ms cubic-bezier(.2,.9,.25,1.12), left 520ms cubic-bezier(.2,.9,.25,1.12), width 520ms cubic-bezier(.2,.9,.25,1.12), height 520ms cubic-bezier(.2,.9,.25,1.12), opacity 260ms ease-out;
    opacity: 0;
}
.rly-tour-ring.is-on { opacity: 1; }
.rly-tour-ring.is-center { box-shadow: 0 0 0 200vmax rgba(5, 6, 4, 0.58); width: 0 !important; height: 0 !important; }
.rly-tour-ring::after {
    content: ''; position: absolute; inset: -6px; border-radius: 16px; border: 2px solid var(--primary);
    animation: rly-tour-pulse 1.8s ease-out infinite; opacity: 0;
}
.rly-tour-ring.is-center::after { display: none; }
@keyframes rly-tour-pulse { 0% { opacity: 0.7; transform: scale(1); } 100% { opacity: 0; transform: scale(1.12); } }
.rly-tour-card {
    position: fixed; z-index: 9990; width: min(360px, calc(100vw - 24px)); top: 0; left: 0;
    background: var(--bg-elevated, #1c1f17); color: var(--text); border: 1px solid var(--border-strong, rgba(255,255,255,.18));
    border-radius: 16px; padding: 18px 18px 14px; box-shadow: 0 24px 60px rgba(0,0,0,.45), 0 2px 0 rgba(255,255,255,.04) inset;
    transition: transform 560ms cubic-bezier(.2,.9,.25,1.12), opacity 240ms ease-out; opacity: 0; will-change: transform;
    font-family: var(--font-body);
}
.rly-tour-card.is-on { opacity: 1; }
.rly-tour-card::before {
    content: ''; position: absolute; inset: 0 0 auto 0; height: 3px; border-radius: 16px 16px 0 0;
    background: linear-gradient(90deg, var(--primary), color-mix(in srgb, var(--primary) 30%, var(--clay-sky, #6aa6d8)), var(--clay-mint, #6fbf9a));
    background-size: 200% 100%; animation: rly-tour-sheen 4s linear infinite;
}
@keyframes rly-tour-sheen { to { background-position: -200% 0; } }
.rly-tour-kicker { display: flex; align-items: center; gap: 8px; margin: 0 0 8px; font-family: var(--font-mono); font-size: 11px; letter-spacing: .06em; text-transform: uppercase; color: var(--text-muted); }
.rly-tour-kicker b { color: var(--primary); font-weight: 600; }
.rly-tour-title { margin: 0 0 6px; font-family: var(--font-display); font-size: 21px; line-height: 1.2; font-weight: 600; letter-spacing: -.01em; }
.rly-tour-body { margin: 0; font-size: 14px; line-height: 1.55; color: var(--text-muted); }
.rly-tour-title, .rly-tour-body { animation: rly-tour-in 420ms cubic-bezier(.2,.8,.2,1) both; }
.rly-tour-body { animation-delay: 60ms; }
@keyframes rly-tour-in { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }
.rly-tour-track { display: flex; gap: 4px; margin: 14px 0 12px; }
.rly-tour-track i { flex: 1 1 0; height: 4px; border-radius: 4px; background: var(--border, rgba(255,255,255,.12)); overflow: hidden; position: relative; }
.rly-tour-track i.done { background: var(--primary); }
.rly-tour-track i.now::after { content: ''; position: absolute; inset: 0; width: var(--p, 0%); background: var(--primary); transition: width 400ms ease-out; }
.rly-tour-foot { display: flex; align-items: center; gap: 8px; }
.rly-tour-skip { margin-right: auto; padding: 6px 4px; font: inherit; font-size: 13px; color: var(--text-muted); background: none; border: 0; cursor: pointer; }
.rly-tour-skip:hover { color: var(--text); }
.rly-tour-btn { min-height: 36px; padding: 0 14px; font: inherit; font-size: 14px; font-weight: 600; border-radius: 10px; cursor: pointer; border: 1px solid var(--border-strong, rgba(255,255,255,.2)); background: transparent; color: var(--text); }
.rly-tour-btn.is-primary { background: var(--primary); border-color: var(--primary); color: var(--on-primary, #fff); }
.rly-tour-btn.is-primary:hover { filter: brightness(1.08); }
.rly-tour-btn:disabled { opacity: .35; cursor: default; }
.rly-tour-btn:focus-visible, .rly-tour-skip:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }
.rly-tour-hint { margin-top: 10px; font-family: var(--font-mono); font-size: 11px; color: var(--text-dim, var(--text-muted)); }
.rly-tour-calm .rly-tour-card, .rly-tour-calm .rly-tour-ring { transition: opacity 200ms ease-out !important; }
.rly-tour-calm .rly-tour-ring::after, .rly-tour-calm .rly-tour-card::before, .rly-tour-calm .rly-tour-title, .rly-tour-calm .rly-tour-body { animation: none !important; }
@media (max-width: 640px) { .rly-tour-hint { display: none; } }
`;

    let card = null, ring = null, styleEl = null, page = -1, spot = 0, list = [], targets = [], raf = 0, lastRect = null;

    function mount() {
        if (card) return;
        styleEl = document.createElement('style');
        styleEl.textContent = CSS;
        document.head.appendChild(styleEl);
        ring = document.createElement('div');
        ring.className = 'rly-tour-ring';
        ring.setAttribute('aria-hidden', 'true');
        card = document.createElement('div');
        card.className = 'rly-tour-card';
        card.setAttribute('role', 'dialog');
        card.setAttribute('aria-live', 'polite');
        card.setAttribute('aria-label', 'Welcome tour');
        document.body.appendChild(ring);
        document.body.appendChild(card);
        if (calm()) document.documentElement.classList.add('rly-tour-calm');
        card.addEventListener('click', e => {
            const b = e.target.closest ? e.target.closest('[data-tour]') : null;
            if (!b) return;
            const a = b.getAttribute('data-tour');
            if (a === 'next') next(); else if (a === 'back') back(); else if (a === 'skip') stop(true);
        });
        document.addEventListener('keydown', onKey, true);
        window.addEventListener('resize', reflow);
        window.addEventListener('scroll', reflow, true);
    }
    function unmount() {
        document.removeEventListener('keydown', onKey, true);
        window.removeEventListener('resize', reflow);
        window.removeEventListener('scroll', reflow, true);
        if (card) {
            card.classList.remove('is-on'); ring.classList.remove('is-on');
            const c = card, r = ring, st = styleEl;
            setTimeout(() => { c.remove(); r.remove(); if (st) st.remove(); }, 300);
        }
        card = ring = styleEl = null;
        document.documentElement.classList.remove('rly-tour-calm');
    }
    function onKey(e) {
        if (!card) return;
        const tag = (e.target && e.target.tagName) || '';
        if (/INPUT|TEXTAREA|SELECT/.test(tag) && e.key !== 'Escape') return;
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); stop(true); }
        else if (e.key === 'ArrowRight' || (e.key === 'Enter' && !/BUTTON|A/.test(tag))) { e.preventDefault(); next(); }
        else if (e.key === 'ArrowLeft') { e.preventDefault(); back(); }
    }

    function visibleEl(sel) {
        if (!sel) return null;
        const parts = String(sel).split(',').map(s => s.trim()).filter(Boolean);
        for (let i = 0; i < parts.length; i++) {
            let el = null;
            try { el = document.querySelector(parts[i]); } catch (e) { el = null; }
            if (!el) continue;
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            if (r.width > 4 && r.height > 4 && cs.visibility !== 'hidden' && cs.display !== 'none') return el;
        }
        return null;
    }
    // The spots that exist on this page, or one centred card with the page's own copy.
    function resolve(step) {
        const out = [];
        (step.spots || []).forEach(s => { const el = visibleEl(s.sel); if (el) out.push({ el: el, title: s.title, body: s.body }); });
        if (!out.length) out.push({ el: null, title: step.title, body: step.body });
        else if (step.body) out.unshift({ el: null, title: step.title, body: step.body });
        return out;
    }

    function place() {
        const t = targets[spot];
        if (!card || !t) return;
        const vw = window.innerWidth, vh = window.innerHeight, pad = 8, gap = 16;
        const cw = card.offsetWidth || 340, ch = card.offsetHeight || 200;
        let x, y;
        if (!t.el) {
            ring.classList.add('is-center');
            ring.style.top = (vh / 2) + 'px'; ring.style.left = (vw / 2) + 'px';
            x = (vw - cw) / 2; y = Math.max(12, (vh - ch) / 2);
        } else {
            const r = t.el.getBoundingClientRect();
            const top = Math.max(4, r.top - pad), left = Math.max(4, r.left - pad);
            const w = Math.min(vw - left - 4, r.width + pad * 2), h = Math.min(vh - top - 4, r.height + pad * 2);
            ring.classList.remove('is-center');
            ring.style.top = top + 'px'; ring.style.left = left + 'px'; ring.style.width = w + 'px'; ring.style.height = h + 'px';
            // Beside the target where there is room (right, left, below, above), else over its middle.
            const spaces = [
                { side: 'right', room: vw - (left + w) - gap, x: left + w + gap, y: top + h / 2 - ch / 2, fits: vw - (left + w) - gap >= cw },
                { side: 'left', room: left - gap, x: left - gap - cw, y: top + h / 2 - ch / 2, fits: left - gap >= cw },
                { side: 'below', room: vh - (top + h) - gap, x: left + w / 2 - cw / 2, y: top + h + gap, fits: vh - (top + h) - gap >= ch },
                { side: 'above', room: top - gap, x: left + w / 2 - cw / 2, y: top - gap - ch, fits: top - gap >= ch },
            ];
            const pick = spaces.find(s => s.fits) || { x: (vw - cw) / 2, y: Math.min(vh - ch - 12, top + h / 2) };
            x = pick.x; y = pick.y;
        }
        x = Math.max(12, Math.min(vw - cw - 12, x));
        y = Math.max(12, Math.min(vh - ch - 12, y));
        card.style.transform = 'translate3d(' + Math.round(x) + 'px,' + Math.round(y) + 'px,0)';
        lastRect = { x: x, y: y };
        ss(K_FROM, JSON.stringify(lastRect));
    }
    function reflow() { cancelAnimationFrame(raf); raf = requestAnimationFrame(place); }

    function paint() {
        const t = targets[spot];
        const total = list.length;
        let track = '';
        for (let i = 0; i < total; i++) {
            const cls = i < page ? 'done' : i === page ? 'now' : '';
            const p = i === page ? Math.round(((spot + 1) / targets.length) * 100) : 0;
            track += '<i class="' + cls + '"' + (i === page ? ' style="--p:' + p + '%"' : '') + '></i>';
        }
        const last = page === total - 1 && spot === targets.length - 1;
        const first = page === 0 && spot === 0;
        card.innerHTML =
            '<div class="rly-tour-kicker"><b>' + esc(list[page].title) + '</b><span>' + (page + 1) + ' / ' + total + '</span></div>'
            + '<h3 class="rly-tour-title">' + esc(t.title) + '</h3>'
            + '<p class="rly-tour-body">' + esc(t.body) + '</p>'
            + '<div class="rly-tour-track" aria-hidden="true">' + track + '</div>'
            + '<div class="rly-tour-foot">'
            + '<button type="button" class="rly-tour-skip" data-tour="skip">Skip tour</button>'
            + '<button type="button" class="rly-tour-btn" data-tour="back"' + (first ? ' disabled' : '') + '>Back</button>'
            + '<button type="button" class="rly-tour-btn is-primary" data-tour="next">' + (last ? 'Finish' : (spot === targets.length - 1 ? 'Next page →' : 'Next')) + '</button>'
            + '</div>'
            + '<div class="rly-tour-hint">← → to move · Esc to skip</div>';
        if (t.el && t.el.scrollIntoView) {
            const r = t.el.getBoundingClientRect();
            if (r.top < 0 || r.bottom > window.innerHeight) {
                try { t.el.scrollIntoView({ block: 'center', behavior: calm() ? 'auto' : 'smooth' }); } catch (e) {}
                setTimeout(reflow, calm() ? 0 : 380);
            }
        }
        requestAnimationFrame(() => {
            place();
            card.classList.add('is-on'); ring.classList.add('is-on');
            const nb = card.querySelector('[data-tour="next"]');
            if (nb) try { nb.focus({ preventScroll: true }); } catch (e) {}
        });
        ls(K_SPOT, String(spot));
    }

    function goPage(idx, spotIdx) {
        ls(K_STEP, String(idx));
        ls(K_SPOT, String(spotIdx || 0));
        if (card) { card.classList.remove('is-on'); }
        window.location.href = list[idx].url;
    }
    function next() {
        if (spot < targets.length - 1) { spot++; paint(); return; }
        if (page >= list.length - 1) {
            stop(false);
            if (window.roamlyToast) window.roamlyToast('That’s the tour! Replay it anytime from Settings.', { type: 'success' });
            return;
        }
        goPage(page + 1, 0);
    }
    function back() {
        if (spot > 0) { spot--; paint(); return; }
        if (page > 0) goPage(page - 1, -1);   // -1: land on that page's last spot
    }
    function stop(skipped) {
        ls(K_ACTIVE, null); ls(K_STEP, null); ls(K_SPOT, null); ss(K_FROM, null);
        unmount();
        if (skipped && window.roamlyToast) window.roamlyToast('Tour skipped. Replay it anytime from Settings.', { type: 'success' });
    }
    function start() {
        list = steps();
        if (!list.length) return;
        ls(K_ACTIVE, '1'); ls(K_STEP, '0'); ls(K_SPOT, '0'); ss(K_FROM, null);
        window.location.href = list[0].url;
    }
    function markSeen() {
        fetch('/api/profile/intro-seen/', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'X-CSRFToken': csrf(), 'Content-Type': 'application/json' }, body: '{}',
        }).catch(() => {});
    }

    function show(idx) {
        list = steps();
        page = idx;
        mount();
        // Pages draw late (feeds, maps, tiles): give them a moment before measuring.
        const begin = () => {
            targets = resolve(list[page]);
            const want = parseInt(ls(K_SPOT) || '0', 10);
            spot = want < 0 ? targets.length - 1 : Math.max(0, Math.min(targets.length - 1, want || 0));
            // Fly in from where the card was on the previous page.
            let from = null;
            try { from = JSON.parse(ss(K_FROM) || 'null'); } catch (e) {}
            if (from && !calm()) {
                card.style.transition = 'none';
                card.style.transform = 'translate3d(' + Math.round(from.x) + 'px,' + Math.round(from.y) + 'px,0)';
                card.getBoundingClientRect();
                card.style.transition = '';
            }
            paint();
        };
        if (document.readyState === 'complete') setTimeout(begin, 350);
        else window.addEventListener('load', () => setTimeout(begin, 350), { once: true });
    }

    function init() {
        const c = cfg();
        if (!c) return;
        let active = ls(K_ACTIVE) === '1';
        if (!active && c.pending) {
            active = true;
            ls(K_ACTIVE, '1'); ls(K_STEP, '0'); ls(K_SPOT, '0');
            markSeen();   // once: never auto-starts again, even if this tour is abandoned
            // A new account lands on /map/ (or its ?next=): begin at the welcome page instead.
            const first = steps()[0];
            if (first && first.url !== window.location.pathname) { window.location.href = first.url; return; }
        }
        if (!active) return;
        const all = steps();
        const path = window.location.pathname;
        const idx = all.findIndex(s => s.url === path);
        if (idx === -1) return;   // paused until a tour page is open again
        if (String(idx) !== ls(K_STEP)) ls(K_SPOT, '0');
        ls(K_STEP, String(idx));
        show(idx);
    }

    window.RoamlyIntro = { start: start, stop: function () { stop(false); } };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
