/* Chronicle layout behaviour: the sidebar (collapse, rail tooltips, "More"
   group, account menu), the phone "More" sheet, the day jump, the "/" search
   shortcut and the shared date context. Markup: layouts/chronicle/shell.html.

   window.RoamlyChronicle
     .selectedDate          'YYYY-MM-DD' or null (null = the latest day)
     .setDate(iso, source)  set it; listeners get (iso, source). On /timeline/
                            it is mirrored to ?d= (replaceState), elsewhere to
                            sessionStorage so the next timeline visit can use it.
     .jumpTo(iso)           the "Jump to day" action: on /timeline/ it selects the
                            day (listeners always fire, even for the same day);
                            elsewhere it remembers the day and navigates to
                            /timeline/?date=iso. Future days clamp to today.
     .onDate(cb)            subscribe; returns an unsubscribe function
     .today()               the browser's local 'YYYY-MM-DD'
     .parse(iso)            local-noon Date for an ISO day, or null
     .format(iso, opts)     toLocaleDateString of that day
     .isTimeline            true on /timeline/
     .collapse(bool)        rail (true) / full (false) sidebar, remembered
     .isCollapsed()         true while the sidebar is the 64px rail
     .pickDate(anchor, {value, min, max, align, clearable, onPick(iso), onClose})
                            themed month-grid popover (bottom sheet on phones); replaces
                            native date inputs. Calling it again for the same anchor closes it.
     .makeResizable(handle, {target, axis, min, max, invert, storageKey, cssVar, step, initial, onResize})
                            drag / arrow-key / double-click-reset resize of a pane; the handle
                            becomes a role=separator (style: .lx-ch-resizer). Returns {get,set,reset,destroy}.
     .openCalendar() / .closeCalendar()
                            the full-page "Jump to day" calendar (GET /api/layout/calendar/)
   /timeline/ reads the selected day from ?d= or ?date=.

   Overflow menus for pages: any [data-ch-menu] wrapper holding one toggle
   [aria-haspopup][aria-controls] and a [hidden] panel of [role="menuitem"]
   links/buttons works with no setup (delegated, so dynamic markup is fine).

   Loaded with `defer` from the style layer, so it runs after the shell markup
   is parsed and before DOMContentLoaded. Pages that need the API should wait
   for DOMContentLoaded. */
(function () {
    'use strict';
    var de = document.documentElement;
    if (de.getAttribute('data-layout') !== 'chronicle') return;

    var ISO = /^\d{4}-\d{2}-\d{2}$/;
    var STORE = 'roamly_ch_date';
    var SIDE_KEY = 'roamly_ch_side';
    var MORE_KEY = 'roamly_ch_more';
    var isTimeline = /^\/timeline\/?$/.test(location.pathname);
    var phoneMq = window.matchMedia('(max-width: 768px)');

    function isPhone() { return phoneMq.matches; }
    function pad(n) { return (n < 10 ? '0' : '') + n; }
    function isoOf(d) { return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }
    function parse(iso) {
        if (typeof iso !== 'string' || !ISO.test(iso)) return null;
        var p = iso.split('-');
        var d = new Date(+p[0], +p[1] - 1, +p[2], 12, 0, 0);
        return isNaN(d.getTime()) || isoOf(d) !== iso ? null : d;
    }
    function today() { return isoOf(new Date()); }
    function format(iso, opts) {
        var d = parse(iso);
        if (!d) return '';
        try { return d.toLocaleDateString(undefined, opts || { day: 'numeric', month: 'short' }); }
        catch (e) { return iso; }
    }
    function storeGet() { try { return sessionStorage.getItem(STORE); } catch (e) { return null; } }
    function storeSet(v) { try { if (v) sessionStorage.setItem(STORE, v); else sessionStorage.removeItem(STORE); } catch (e) {} }
    function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }

    // ── Shared date context ───────────────────────────────────────────
    var listeners = [];
    var selected = null;
    if (isTimeline) {
        var params = new URLSearchParams(location.search);
        var q = params.get('d') || params.get('date');
        selected = parse(q) ? q : null;
        if (selected && params.has('date')) {
            // Normalise ?date= to the ?d= the page mirrors from now on.
            try {
                var nu = new URL(location.href);
                nu.searchParams.delete('date'); nu.searchParams.set('d', selected);
                history.replaceState(history.state, '', nu.pathname + nu.search + nu.hash);
            } catch (e) {}
        }
    } else {
        var s = storeGet();
        selected = parse(s) ? s : null;
    }

    function apply(next, source, force) {
        if (next === selected && !force) return;
        selected = next;
        if (isTimeline) {
            try {
                var u = new URL(location.href);
                u.searchParams.delete('date');
                if (next) u.searchParams.set('d', next); else u.searchParams.delete('d');
                history.replaceState(history.state, '', u.pathname + u.search + u.hash);
            } catch (e) {}
        }
        storeSet(next);
        syncJump();
        listeners.slice().forEach(function (cb) {
            try { cb(next, source || ''); } catch (e) { if (window.console) console.error(e); }
        });
    }
    function setDate(iso, source) { apply(parse(iso) ? iso : null, source, false); }
    function onDate(cb) {
        if (typeof cb !== 'function') return function () {};
        listeners.push(cb);
        return function () { listeners = listeners.filter(function (x) { return x !== cb; }); };
    }
    function jumpTo(iso) {
        if (!parse(iso)) return false;
        if (iso > today()) iso = today();
        if (isTimeline) {
            apply(iso, 'jump', true);
        } else {
            storeSet(iso);
            location.href = '/timeline/?date=' + encodeURIComponent(iso);
        }
        return true;
    }

    // ── Sidebar collapse ──────────────────────────────────────────────
    var side = document.getElementById('lx-ch-side');
    var collapseBtn = document.getElementById('lx-ch-collapse');
    function isCollapsed() { return de.getAttribute('data-ch-side') === 'rail'; }
    function syncCollapseBtn() {
        if (!collapseBtn) return;
        var c = isCollapsed();
        var label = c ? 'Expand sidebar' : 'Collapse sidebar';
        collapseBtn.setAttribute('aria-expanded', c ? 'false' : 'true');
        collapseBtn.setAttribute('aria-label', label);
        collapseBtn.setAttribute('title', label);
        syncMore();
    }
    function collapse(on) {
        on = !!on;
        if (on === isCollapsed()) return;
        if (on) de.setAttribute('data-ch-side', 'rail'); else de.removeAttribute('data-ch-side');
        lsSet(SIDE_KEY, on ? '1' : '0');
        syncCollapseBtn();
        hideTip();
        closeAllMenus(null, false);
        // The content column changed width without a window resize; maps and
        // charts that size themselves on `resize` need to hear about it.
        try { window.dispatchEvent(new Event('resize')); } catch (e) {}
    }
    syncCollapseBtn();
    if (collapseBtn) collapseBtn.addEventListener('click', function () { collapse(!isCollapsed()); });

    // ── Themed date picker ────────────────────────────────────────────
    // pickDate(anchor, {value, min, max, align, onPick(iso), onClose()}) opens a
    // month-grid popover under `anchor` (a bottom sheet on phones). Returns
    // {close()} or null when it toggled an open picker for the same anchor closed.
    var cal = null;
    var CHEV_L = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg>';
    var CHEV_R = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>';
    function weekStart() {
        try {
            var l = new Intl.Locale(navigator.language || 'en-US');
            var wi = typeof l.getWeekInfo === 'function' ? l.getWeekInfo() : l.weekInfo;
            if (wi && wi.firstDay) return wi.firstDay % 7;        // 1 Mon .. 7 Sun -> 0 Sun .. 6 Sat
        } catch (e) {}
        return /^en-(US|CA)\b/i.test(navigator.language || 'en-US') ? 0 : 1;
    }
    function addDays(iso, n) { var d = parse(iso); if (!d) return iso; d.setDate(d.getDate() + n); return isoOf(d); }
    function monthStart(y, m) { return new Date(y, m, 1, 12, 0, 0); }
    function monthLabel(y, m, opts) {
        try { return monthStart(y, m).toLocaleDateString(undefined, opts || { month: 'long', year: 'numeric' }); }
        catch (e) { return y + '-' + pad(m + 1); }
    }
    function mk(tag, cls, text) {
        var el = document.createElement(tag);
        if (cls) el.className = cls;
        if (text != null) el.textContent = text;
        return el;
    }

    function pickDate(anchor, opts) {
        opts = opts || {};
        if (cal) {
            var same = cal.anchor === anchor;
            cal.close(false);
            if (same) return null;
        }
        var min = parse(opts.min) ? opts.min : null;
        var max = parse(opts.max) ? opts.max : null;
        var value = parse(opts.value) ? opts.value : null;
        var tod = today();
        var ws = weekStart();
        var phone = isPhone();
        var focusIso = value || (max && tod > max ? max : (min && tod < min ? min : tod));
        var vd = parse(focusIso);
        var view = { y: vd.getFullYear(), m: vd.getMonth() };
        var mode = 'days';
        var closed = false;

        var scrim = phone ? mk('div', 'lx-ch-cal-scrim') : null;
        var el = mk('div', 'lx-ch-cal' + (phone ? ' is-sheet' : ''));
        el.setAttribute('role', 'dialog');
        el.setAttribute('aria-label', 'Choose a date');
        var head = mk('div', 'lx-ch-cal-head');
        var prev = mk('button', 'lx-ch-cal-nav'); prev.type = 'button'; prev.innerHTML = CHEV_L;
        var next = mk('button', 'lx-ch-cal-nav'); next.type = 'button'; next.innerHTML = CHEV_R;
        var title = mk('button', 'lx-ch-cal-title'); title.type = 'button';
        title.setAttribute('aria-live', 'polite');
        head.appendChild(prev); head.appendChild(title); head.appendChild(next);
        var body = mk('div', 'lx-ch-cal-body');
        var foot = mk('div', 'lx-ch-cal-foot');
        var todayBtn = mk('button', 'lx-ch-cal-today', 'Today'); todayBtn.type = 'button';
        foot.appendChild(todayBtn);
        if (opts.clearable) {
            var clr = mk('button', 'lx-ch-cal-today', 'Clear'); clr.type = 'button';
            clr.addEventListener('click', function () { var cb = opts.onPick; close(true); if (cb) cb(''); });
            foot.appendChild(clr);
        }
        if (phone) el.appendChild(mk('div', 'lx-ch-cal-grab'));
        el.appendChild(head); el.appendChild(body); el.appendChild(foot);

        function inRange(iso) { return (!min || iso >= min) && (!max || iso <= max); }
        function monthInRange(y, m) {
            var a = y + '-' + pad(m + 1) + '-01';
            var b = y + '-' + pad(m + 1) + '-31';
            return (!min || b >= min) && (!max || a <= max);
        }
        function pick(iso) {
            if (!parse(iso) || !inRange(iso)) return;
            var cb = opts.onPick;
            close(true);
            if (cb) { try { cb(iso); } catch (e) { if (window.console) console.error(e); } }
        }
        function render(focus) {
            body.textContent = '';
            if (mode === 'months') {
                title.textContent = String(view.y);
                title.setAttribute('aria-label', 'Choose a month in ' + view.y + '. Back to days');
                prev.setAttribute('aria-label', 'Previous year'); next.setAttribute('aria-label', 'Next year');
                prev.disabled = !!min && view.y <= +min.slice(0, 4);
                next.disabled = !!max && view.y >= +max.slice(0, 4);
                var mg = mk('div', 'lx-ch-cal-months');
                for (var m = 0; m < 12; m++) {
                    (function (mm) {
                        var b = mk('button', 'lx-ch-cal-month', monthLabel(view.y, mm, { month: 'short' }));
                        b.type = 'button';
                        b.disabled = !monthInRange(view.y, mm);
                        if (value && +value.slice(0, 4) === view.y && +value.slice(5, 7) - 1 === mm) b.classList.add('is-selected');
                        b.addEventListener('click', function () { view.m = mm; mode = 'days'; render(true); });
                        mg.appendChild(b);
                    })(m);
                }
                body.appendChild(mg);
                if (focus) { var sel = mg.querySelector('.is-selected') || mg.querySelector('button:not(:disabled)'); if (sel) sel.focus({ preventScroll: true }); }
                return;
            }
            title.textContent = monthLabel(view.y, view.m);
            title.setAttribute('aria-label', title.textContent + '. Choose a month');
            prev.setAttribute('aria-label', 'Previous month'); next.setAttribute('aria-label', 'Next month');
            prev.disabled = !!min && (view.y + '-' + pad(view.m + 1) + '-01') <= min;
            next.disabled = !!max && (isoOf(monthStart(view.y, view.m + 1))) > max;
            var grid = mk('div', 'lx-ch-cal-grid'); grid.setAttribute('role', 'grid');
            grid.setAttribute('aria-label', title.textContent);
            var hr = mk('div', 'lx-ch-cal-row'); hr.setAttribute('role', 'row');
            for (var i = 0; i < 7; i++) {
                var wd = new Date(2026, 0, 4 + ((ws + i) % 7), 12, 0, 0), full = '', nar = '';
                try {
                    full = wd.toLocaleDateString(undefined, { weekday: 'long' });
                    nar = wd.toLocaleDateString(undefined, { weekday: 'short' }).slice(0, 2);
                } catch (e) { nar = 'DMTWTFS'.charAt(wd.getDay()); full = nar; }
                var h = mk('span', 'lx-ch-cal-wd', nar); h.setAttribute('role', 'columnheader'); h.setAttribute('aria-label', full);
                hr.appendChild(h);
            }
            grid.appendChild(hr);
            var first = monthStart(view.y, view.m);
            var lead = (first.getDay() - ws + 7) % 7;
            var cur = new Date(view.y, view.m, 1 - lead, 12, 0, 0);
            for (var r = 0; r < 6; r++) {
                var row = mk('div', 'lx-ch-cal-row'); row.setAttribute('role', 'row');
                for (var c = 0; c < 7; c++) {
                    var iso = isoOf(cur);
                    var b = mk('button', 'lx-ch-cal-day', String(cur.getDate()));
                    b.type = 'button'; b.setAttribute('role', 'gridcell'); b.setAttribute('data-iso', iso);
                    try { b.setAttribute('aria-label', cur.toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })); } catch (e) {}
                    if (cur.getMonth() !== view.m) b.classList.add('is-out');
                    if (iso === tod) { b.classList.add('is-today'); b.setAttribute('aria-current', 'date'); }
                    if (iso === value) { b.classList.add('is-selected'); b.setAttribute('aria-selected', 'true'); }
                    if (!inRange(iso)) b.disabled = true;
                    b.tabIndex = iso === focusIso ? 0 : -1;
                    row.appendChild(b);
                    cur.setDate(cur.getDate() + 1);
                }
                grid.appendChild(row);
            }
            body.appendChild(grid);
            todayBtn.disabled = !inRange(tod);
            if (focus) focusDay();
        }
        function focusDay() {
            var b = body.querySelector('.lx-ch-cal-day[data-iso="' + focusIso + '"]');
            if (b && !b.disabled) { b.tabIndex = 0; try { b.focus({ preventScroll: true }); } catch (e) { b.focus(); } }
        }
        function moveFocus(iso) {
            if (!parse(iso)) return;
            if (min && iso < min) iso = min;
            if (max && iso > max) iso = max;
            focusIso = iso;
            var d = parse(iso);
            if (d.getFullYear() !== view.y || d.getMonth() !== view.m) { view.y = d.getFullYear(); view.m = d.getMonth(); render(true); }
            else {
                Array.prototype.forEach.call(body.querySelectorAll('.lx-ch-cal-day'), function (x) { x.tabIndex = x.getAttribute('data-iso') === iso ? 0 : -1; });
                focusDay();
            }
        }
        function shift(dir) {
            if (mode === 'months') { view.y += dir; render(false); return; }
            var d = monthStart(view.y, view.m + dir);
            view.y = d.getFullYear(); view.m = d.getMonth();
            // Keep the roving stop on the same day-of-month (clamped) so Tab lands somewhere sensible.
            var last = new Date(view.y, view.m + 1, 0).getDate();
            var fd = parse(focusIso);
            focusIso = view.y + '-' + pad(view.m + 1) + '-' + pad(Math.min(fd ? fd.getDate() : 1, last));
            if (min && focusIso < min) focusIso = min;
            if (max && focusIso > max) focusIso = max;
            render(false);
        }
        prev.addEventListener('click', function () { shift(-1); });
        next.addEventListener('click', function () { shift(1); });
        title.addEventListener('click', function () {
            mode = mode === 'days' ? 'months' : 'days';
            render(true);
        });
        todayBtn.addEventListener('click', function () { pick(tod); });
        body.addEventListener('click', function (e) {
            var b = e.target && e.target.closest ? e.target.closest('.lx-ch-cal-day') : null;
            if (b && !b.disabled) pick(b.getAttribute('data-iso'));
        });

        function onKey(e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); return; }
            if (!el.contains(e.target)) return;
            if (e.key === 'Tab') {
                var f = Array.prototype.filter.call(el.querySelectorAll('button:not(:disabled)'), function (x) { return x.tabIndex >= 0; });
                if (!f.length) return;
                var i = f.indexOf(document.activeElement);
                if (e.shiftKey && i <= 0) { e.preventDefault(); f[f.length - 1].focus(); }
                else if (!e.shiftKey && (i === f.length - 1)) { e.preventDefault(); f[0].focus(); }
                return;
            }
            var t = e.target;
            if (mode !== 'days' || !t.classList || !t.classList.contains('lx-ch-cal-day')) return;
            var iso = t.getAttribute('data-iso'), n = null;
            if (e.key === 'ArrowLeft') n = addDays(iso, -1);
            else if (e.key === 'ArrowRight') n = addDays(iso, 1);
            else if (e.key === 'ArrowUp') n = addDays(iso, -7);
            else if (e.key === 'ArrowDown') n = addDays(iso, 7);
            else if (e.key === 'Home') n = addDays(iso, -((parse(iso).getDay() - ws + 7) % 7));
            else if (e.key === 'End') n = addDays(iso, 6 - ((parse(iso).getDay() - ws + 7) % 7));
            else if (e.key === 'PageUp' || e.key === 'PageDown') {
                var d = parse(iso), dir = e.key === 'PageUp' ? -1 : 1;
                if (e.shiftKey) d.setFullYear(d.getFullYear() + dir); else d.setMonth(d.getMonth() + dir);
                n = isoOf(d);
            }
            if (n) { e.preventDefault(); moveFocus(n); }
        }
        function onDown(e) {
            var t = e.target;
            if (el.contains(t) || (anchor && anchor.contains && anchor.contains(t))) return;
            close(false);
        }
        function place() {
            if (phone) return;
            var vw = document.documentElement.clientWidth, vh = window.innerHeight;
            var w = el.offsetWidth, h = el.offsetHeight;
            var r = anchor && anchor.getBoundingClientRect ? anchor.getBoundingClientRect() : { left: 8, right: 8 + w, top: 8, bottom: 8 };
            if (anchor && anchor.isConnected === false) { close(false); return; }
            var left = opts.align === 'end' ? r.right - w : r.left;
            left = Math.max(8, Math.min(left, vw - w - 8));
            var top = r.bottom + 6;
            if (top + h > vh - 8) top = r.top - h - 6 >= 8 ? r.top - h - 6 : Math.max(8, vh - h - 8);
            el.style.left = Math.round(left) + 'px';
            el.style.top = Math.round(top) + 'px';
        }
        function close(refocus) {
            if (closed) return;
            closed = true;
            if (cal && cal.el === el) cal = null;
            document.removeEventListener('pointerdown', onDown, true);
            document.removeEventListener('keydown', onKey, true);
            window.removeEventListener('resize', place);
            window.removeEventListener('scroll', place, true);
            if (phone) de.style.overflow = prevOverflow;
            el.classList.remove('is-open'); if (scrim) scrim.classList.remove('is-open');
            var done = function () { if (el.parentNode) el.parentNode.removeChild(el); if (scrim && scrim.parentNode) scrim.parentNode.removeChild(scrim); };
            if (reduced()) done(); else setTimeout(done, 160);
            if (refocus && anchor && anchor.focus) { try { anchor.focus({ preventScroll: true }); } catch (e) {} }
            if (typeof opts.onClose === 'function') { try { opts.onClose(); } catch (e) {} }
        }
        var prevOverflow = de.style.overflow;
        if (scrim) { document.body.appendChild(scrim); scrim.addEventListener('click', function () { close(true); }); de.style.overflow = 'hidden'; }
        document.body.appendChild(el);
        render(true);
        place();
        requestAnimationFrame(function () { el.classList.add('is-open'); if (scrim) scrim.classList.add('is-open'); });
        document.addEventListener('pointerdown', onDown, true);
        document.addEventListener('keydown', onKey, true);
        window.addEventListener('resize', place);
        window.addEventListener('scroll', place, true);
        cal = { el: el, anchor: anchor, close: close };
        return { close: function () { close(false); }, el: el };
    }

    // ── Resizable panes ───────────────────────────────────────────────
    // makeResizable(handle, {target, axis:'x'|'y', min, max, storageKey, cssVar,
    //   invert, def, step, onResize(px)})
    // The handle becomes a focusable role="separator". Dragging (pointer events),
    // arrow keys (+Shift = bigger steps; Home/End = min/max) and a double-click
    // (reset) change the size of `target` (element or selector): its width for
    // axis 'x', height for 'y', or the CSS variable `cssVar` set on `target`
    // when given. `invert` is for a handle on the target's leading edge (left /
    // top), where dragging toward the start grows it. min/max are px numbers or
    // functions returning one. The size is kept in localStorage[storageKey].
    function makeResizable(handle, o) {
        o = o || {};
        if (typeof handle === 'string') handle = document.querySelector(handle);
        var target = typeof o.target === 'string' ? document.querySelector(o.target) : o.target;
        if (!handle || !target) return null;
        var axis = o.axis === 'y' ? 'y' : 'x';
        var step = o.step || 16;
        function lim(v, fallback) {
            try { v = typeof v === 'function' ? v() : v; } catch (e) { v = fallback; }
            v = parseFloat(v);
            return isFinite(v) ? v : fallback;
        }
        function lo() { return lim(o.min, 120); }
        function hi() { return Math.max(lo(), lim(o.max, Infinity)); }
        function clamp(v) { return Math.round(Math.max(lo(), Math.min(hi(), v))); }
        var defOpt = o.def != null ? o.def : o.initial;
        function measure() {
            var r = target.getBoundingClientRect();
            return axis === 'x' ? r.width : r.height;
        }
        var initial = defOpt != null ? lim(defOpt, measure()) : measure();
        var size = initial;
        function apply(v, persist) {
            size = clamp(v);
            if (o.cssVar) target.style.setProperty(o.cssVar, size + 'px');
            else target.style[axis === 'x' ? 'width' : 'height'] = size + 'px';
            handle.setAttribute('aria-valuenow', String(size));
            handle.setAttribute('aria-valuemin', String(lo()));
            if (isFinite(hi())) handle.setAttribute('aria-valuemax', String(hi()));
            if (persist && o.storageKey) lsSet(o.storageKey, String(size));
            if (typeof o.onResize === 'function') { try { o.onResize(size); } catch (e) {} }
        }
        function notify() { try { window.dispatchEvent(new Event('resize')); } catch (e) {} }
        handle.classList.add('lx-ch-resizer', axis === 'x' ? 'lx-ch-resizer--x' : 'lx-ch-resizer--y');
        handle.setAttribute('role', 'separator');
        handle.setAttribute('aria-orientation', axis === 'x' ? 'vertical' : 'horizontal');
        if (!handle.hasAttribute('tabindex')) handle.tabIndex = 0;
        if (!handle.getAttribute('aria-label')) handle.setAttribute('aria-label', axis === 'x' ? 'Resize panel width' : 'Resize panel height');
        if (!handle.getAttribute('title')) handle.setAttribute('title', 'Drag to resize, double-click to reset');
        var stored = null;
        if (o.storageKey) { try { stored = parseFloat(localStorage.getItem(o.storageKey)); } catch (e) {} }
        if (isFinite(stored) && stored > 0) apply(stored, false); else apply(initial, false);

        var drag = null, raf = 0, pending = 0;
        var sign = o.invert ? -1 : 1;
        handle.addEventListener('pointerdown', function (e) {
            if (e.button != null && e.button !== 0) return;
            e.preventDefault();
            drag = { p: axis === 'x' ? e.clientX : e.clientY, s: size, id: e.pointerId };
            try { handle.setPointerCapture(e.pointerId); } catch (x) {}
            handle.classList.add('is-dragging');
            de.classList.add(axis === 'x' ? 'lx-ch-resizing-x' : 'lx-ch-resizing-y');
        });
        handle.addEventListener('pointermove', function (e) {
            if (!drag) return;
            pending = drag.s + sign * ((axis === 'x' ? e.clientX : e.clientY) - drag.p);
            if (raf) return;
            raf = requestAnimationFrame(function () { raf = 0; apply(pending, false); });
        });
        function end(e) {
            if (!drag) return;
            if (raf) { cancelAnimationFrame(raf); raf = 0; apply(pending, false); }
            drag = null;
            try { handle.releasePointerCapture(e.pointerId); } catch (x) {}
            handle.classList.remove('is-dragging');
            de.classList.remove('lx-ch-resizing-x', 'lx-ch-resizing-y');
            apply(size, true);
            notify();
        }
        handle.addEventListener('pointerup', end);
        handle.addEventListener('pointercancel', end);
        handle.addEventListener('lostpointercapture', end);
        handle.addEventListener('dblclick', function () {
            if (o.storageKey) { try { localStorage.removeItem(o.storageKey); } catch (e) {} }
            apply(initial, false); notify();
        });
        handle.addEventListener('keydown', function (e) {
            var k = e.key, d = 0, big = e.shiftKey ? 4 : 1;
            if (axis === 'x') { if (k === 'ArrowRight') d = 1; else if (k === 'ArrowLeft') d = -1; }
            else { if (k === 'ArrowDown') d = 1; else if (k === 'ArrowUp') d = -1; }
            if (d) { e.preventDefault(); apply(size + d * sign * step * big, true); notify(); }
            else if (k === 'Home') { e.preventDefault(); apply(lo(), true); notify(); }
            else if (k === 'End') { e.preventDefault(); if (isFinite(hi())) { apply(hi(), true); notify(); } }
            else if (k === 'Enter') { e.preventDefault(); handle.dispatchEvent(new MouseEvent('dblclick')); }
        });
        function onWinResize() { if (!drag && clamp(size) !== size) apply(size, false); }
        window.addEventListener('resize', onWinResize);
        return {
            destroy: function () {
                window.removeEventListener('resize', onWinResize);
                handle.classList.remove('lx-ch-resizer', 'lx-ch-resizer--x', 'lx-ch-resizer--y', 'is-dragging');
            },
            get: function () { return size; },
            set: function (v) { apply(v, true); notify(); },
            reset: function () { apply(initial, false); if (o.storageKey) { try { localStorage.removeItem(o.storageKey); } catch (e) {} } notify(); }
        };
    }

    window.RoamlyChronicle = {
        get selectedDate() { return selected; },
        setDate: setDate,
        jumpTo: jumpTo,
        onDate: onDate,
        today: today,
        parse: parse,
        format: format,
        isTimeline: isTimeline,
        collapse: collapse,
        isCollapsed: isCollapsed,
        pickDate: pickDate,
        openCalendar: function () { openCalendar(null); },
        closeCalendar: function () { cvClose(true); },
        makeResizable: makeResizable
    };

    // ── Rail tooltips ─────────────────────────────────────────────────
    // A fixed element on <body>, not a ::after: the nav list scrolls, and a
    // scroll container clips anything that pokes out sideways.
    var tip = null, tipTimer = 0;
    function hideTip() { clearTimeout(tipTimer); if (tip) tip.hidden = true; }
    function tipText(el) {
        if (el.classList && el.classList.contains('yago-chip')) {
            var line = document.getElementById('yago-line');
            return '1 year ago' + (line && line.textContent ? ': ' + line.textContent : '');
        }
        return el.getAttribute('data-tip');
    }
    function showTip(el, delay) {
        clearTimeout(tipTimer);
        if (!isCollapsed() || isPhone() || anyMenuOpen()) { hideTip(); return; }
        tipTimer = setTimeout(function () {
            var text = tipText(el);
            if (!text) return;
            if (!tip) {
                tip = document.createElement('div');
                tip.className = 'lx-ch-tip';
                tip.setAttribute('aria-hidden', 'true');
                document.body.appendChild(tip);
            }
            var r = el.getBoundingClientRect();
            tip.textContent = text;
            tip.style.left = Math.round(r.right + 12) + 'px';
            tip.style.top = Math.round(r.top + r.height / 2 - 14) + 'px';
            tip.hidden = false;
        }, delay);
    }
    function tipTarget(t) {
        if (!t || !t.closest) return null;
        var el = t.closest('[data-tip], .yago-chip');
        return el && side && side.contains(el) ? el : null;
    }
    if (side) {
        side.addEventListener('mouseover', function (e) {
            var el = tipTarget(e.target);
            if (el) showTip(el, 250); else hideTip();
        });
        side.addEventListener('mouseleave', hideTip);
        side.addEventListener('focusin', function (e) {
            var el = tipTarget(e.target);
            if (el && e.target.matches && e.target.matches(':focus-visible')) showTip(el, 0); else hideTip();
        });
        side.addEventListener('focusout', hideTip);
        var navEl = side.querySelector('.lx-ch-nav');
        if (navEl) navEl.addEventListener('scroll', hideTip, { passive: true });
    }

    // ── "More" group (sidebar) ────────────────────────────────────────
    // html[data-ch-more] "1" open / "0" closed / absent = open only while the
    // current page lives inside it (CSS). The toggle always flips what is visible.
    var moreGroup = document.getElementById('lx-ch-more');
    var moreBtn = document.getElementById('lx-ch-more-toggle');
    var moreList = document.getElementById('lx-ch-more-list');
    function moreOpen() { return !!moreList && moreList.offsetParent !== null && !isCollapsed(); }
    function syncMore() { if (moreBtn) moreBtn.setAttribute('aria-expanded', moreOpen() ? 'true' : 'false'); }
    if (moreGroup && moreBtn && moreList) {
        syncMore();
        moreBtn.addEventListener('click', function () {
            var next = moreOpen() ? '0' : '1';
            de.setAttribute('data-ch-more', next);
            lsSet(MORE_KEY, next);
            syncMore();
        });
    }

    // ── Menus (account, page overflow menus) ──────────────────────────
    function menuParts(m) {
        var btn = m.querySelector('[aria-haspopup]');
        var panel = btn ? document.getElementById(btn.getAttribute('aria-controls')) : null;
        return { btn: btn, panel: panel };
    }
    function closeMenu(m, focusBtn) {
        var p = menuParts(m);
        if (!p.btn || !p.panel || p.panel.hidden) return;
        p.panel.hidden = true;
        p.btn.setAttribute('aria-expanded', 'false');
        if (focusBtn) p.btn.focus();
    }
    function allMenus() { return Array.prototype.slice.call(document.querySelectorAll('[data-ch-menu]')); }
    function closeAllMenus(except, focusBtn) {
        allMenus().forEach(function (m) { if (m !== except) closeMenu(m, !!focusBtn && m.contains(document.activeElement)); });
    }
    function anyMenuOpen() {
        return allMenus().some(function (m) { var p = menuParts(m); return p.panel && !p.panel.hidden; });
    }
    function openMenu(m, focus) {
        var p = menuParts(m);
        if (!p.btn || !p.panel) return;
        closeAllMenus(m, false);
        hideTip();
        p.panel.hidden = false;
        p.btn.setAttribute('aria-expanded', 'true');
        if (focus) {
            var list = menuItems(p.panel);
            var t = focus === 'last' ? list[list.length - 1] : list[0];
            if (t) t.focus();
        }
    }
    function menuItems(panel) {
        return Array.prototype.slice.call(panel.querySelectorAll('[role="menuitem"]'))
            .filter(function (a) { return a.offsetParent !== null && !a.disabled; });
    }
    document.addEventListener('click', function (e) {
        var t = e.target;
        if (!t || !t.closest) return;
        var toggle = t.closest('[data-ch-menu] [aria-haspopup]');
        if (toggle) {
            var m = toggle.closest('[data-ch-menu]');
            var p = menuParts(m);
            if (p.btn === toggle && p.panel) {
                e.stopPropagation();
                if (p.panel.hidden) openMenu(m, false); else closeMenu(m, false);
                return;
            }
        }
        if (!t.closest('[data-ch-menu]')) closeAllMenus(null, false);
        else if (t.closest('[role="menuitem"]')) closeAllMenus(null, false);
    });
    document.addEventListener('keydown', function (e) {
        var t = e.target;
        if (!t || !t.closest) return;
        var m = t.closest('[data-ch-menu]');
        if (!m) return;
        var p = menuParts(m);
        if (!p.btn || !p.panel) return;
        if (t === p.btn) {
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                openMenu(m, e.key === 'ArrowUp' ? 'last' : 'first');
            }
            return;
        }
        if (!p.panel.contains(t)) return;
        var list = menuItems(p.panel);
        var i = list.indexOf(document.activeElement);
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            if (!list.length) return;
            var n = e.key === 'ArrowDown' ? (i + 1) % list.length : (i <= 0 ? list.length - 1 : i - 1);
            list[n].focus();
        } else if (e.key === 'Home' && list[0]) {
            e.preventDefault(); list[0].focus();
        } else if (e.key === 'End' && list.length) {
            e.preventDefault(); list[list.length - 1].focus();
        } else if (e.key === 'Escape') {
            e.preventDefault(); closeMenu(m, true);
        } else if (e.key === 'Tab') {
            closeMenu(m, false);
        }
    });

    // ── Day jump: the full-page calendar ──────────────────────────────
    var jumpVals = Array.prototype.slice.call(document.querySelectorAll('[data-ch-jump-val]'));
    function syncJump() {
        var txt = format(selected || today(), { day: 'numeric', month: 'short' });
        jumpVals.forEach(function (v) { v.textContent = txt; });
        if (cv) cvMarkSelected();
    }

    // Months stacked newest first inside an overlay that fills the content area
    // (right of the sidebar; the whole screen on a phone). A month is only drawn
    // when it nears the viewport, and its numbers come from
    // GET /api/layout/calendar/?from=YYYY-MM&months=N (up to 3 months a request).
    var CV_API = '/api/layout/calendar/';
    var CV_ICONS = {
        j: '<path d="M6 4h10a2 2 0 0 1 2 2v14H8a2 2 0 0 1-2-2V4z"/><path d="M9 9h6M9 13h6"/>',
        n: '<path d="M4 20l4-1 11-11-3-3L5 16l-1 4z"/>',
        ph: '<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="9" cy="11" r="1.6"/><path d="M21 16l-5-5-8 8"/>',
        f: '<path d="M3 14l18-8-6 14-3-6-9 0z"/>',
        a: '<path d="M13 4a1.6 1.6 0 1 1 0 .01M7 21l3-6 3 2 2-5-3-2-3 1-2 3"/>'
    };
    var CV_LABELS = { j: 'Journal entry', n: 'Quick note', ph: 'photo', f: 'flight', a: 'activity' };
    var cv = null;
    function cvIcon(k) {
        return '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + CV_ICONS[k] + '</svg>';
    }
    function mkey(y, m) { return y + '-' + pad(m + 1); }
    function keyParts(k) { return [+k.slice(0, 4), +k.slice(5, 7) - 1]; }
    function olderKey(k, n) { var p = keyParts(k), d = new Date(p[0], p[1] - (n || 1), 1, 12); return mkey(d.getFullYear(), d.getMonth()); }
    function fmtDist(km) {
        var mi = false;
        try { mi = localStorage.getItem('roamly_speed_unit') === 'mph'; } catch (e) {}
        var v = mi ? km * 0.621371 : km;
        return (v < 10 ? v.toFixed(1) : Math.round(v).toLocaleString()) + (mi ? ' mi' : ' km');
    }
    function plural(n, w) { return n + ' ' + w + (n === 1 ? '' : 's'); }

    function openCalendar(opener) {
        if (cv) { cvClose(true); return; }
        var wasSheet = sheet && !sheet.hidden;
        if (wasSheet && closeSheet) closeSheet();
        var ws = weekStart();
        var todayIso = today();
        var s = { selected: selected || todayIso, focusIso: selected || todayIso, data: {}, pending: {}, secs: {}, earliest: null,
                  newest: todayIso.slice(0, 7), oldest: null, limit: null, opener: opener || document.activeElement, prevOverflow: de.style.overflow };
        var root = mk('div', 'lx-ch-cv');
        root.id = 'lx-ch-cv';
        root.setAttribute('role', 'dialog'); root.setAttribute('aria-modal', 'true'); root.setAttribute('aria-label', 'Calendar');
        var bar = mk('div', 'lx-ch-cv-bar');
        bar.appendChild(mk('h2', 'lx-ch-cv-title', 'Calendar'));
        var acts = mk('div', 'lx-ch-cv-actions');
        var todayBtn = mk('button', 'lx-ch-btn', 'Today'); todayBtn.type = 'button';
        var closeBtn = mk('button', 'lx-ch-cv-close'); closeBtn.type = 'button'; closeBtn.setAttribute('aria-label', 'Close calendar');
        closeBtn.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
        acts.appendChild(todayBtn); acts.appendChild(closeBtn); bar.appendChild(acts);
        var wds = mk('div', 'lx-ch-cv-wds'); wds.setAttribute('aria-hidden', 'true');
        for (var i = 0; i < 7; i++) {
            var wd = new Date(2026, 0, 4 + ((ws + i) % 7), 12, 0, 0), t = '';
            try { t = wd.toLocaleDateString(undefined, { weekday: 'short' }); } catch (e) { t = 'DMTWTFS'.charAt(wd.getDay()); }
            wds.appendChild(mk('span', '', t));
        }
        var scroller = mk('div', 'lx-ch-cv-scroll');
        var list = mk('div', 'lx-ch-cv-list');
        var tail = mk('div', 'lx-ch-cv-tail'); tail.setAttribute('aria-hidden', 'true');
        scroller.appendChild(list); scroller.appendChild(tail);
        root.appendChild(bar); root.appendChild(wds); root.appendChild(scroller);
        document.body.appendChild(root);
        s.root = root; s.scroller = scroller; s.list = list; s.tail = tail; s.ws = ws; s.todayIso = todayIso;
        cv = s;
        de.style.overflow = 'hidden';
        requestAnimationFrame(function () { root.classList.add('is-open'); });

        // Month sections are created (cheap, exact height) before they are drawn.
        function limitKey() {
            var sk = s.selected.slice(0, 7);
            var lim = s.earliest && s.earliest < sk ? s.earliest : sk;
            return lim;
        }
        function addMonth(key) {
            var p = keyParts(key), first = new Date(p[0], p[1], 1, 12);
            var n = new Date(p[0], p[1] + 1, 0).getDate();
            var lead = (first.getDay() - ws + 7) % 7;
            var rows = Math.ceil((lead + n) / 7);
            var sec = mk('section', 'lx-ch-cv-month');
            sec.setAttribute('data-month', key);
            var h = mk('h3', 'lx-ch-cv-mh');
            h.appendChild(mk('span', '', monthLabel(p[0], p[1])));
            var retry = mk('button', 'lx-ch-cv-retry', 'Could not load. Retry'); retry.type = 'button';
            retry.addEventListener('click', function () { delete s.pending[key]; sec.classList.remove('is-error'); request(key); });
            h.appendChild(retry);
            var grid = mk('div', 'lx-ch-cv-grid');
            grid.style.height = 'calc(' + rows + ' * var(--cv-row) + ' + (rows - 1) + 'px)';
            sec.appendChild(h); sec.appendChild(grid);
            sec._meta = { y: p[0], m: p[1], n: n, lead: lead, filled: false, grid: grid };
            s.secs[key] = sec;
            list.appendChild(sec);
            s.oldest = key;
            io.observe(sec);
        }
        function addMonths(count) {
            var k = s.oldest ? olderKey(s.oldest) : s.newest;
            for (var c = 0; c < count; c++) {
                if (s.limit && k < s.limit) break;
                addMonth(k);
                k = olderKey(k);
            }
        }
        function fill(sec) {
            var meta = sec._meta;
            if (meta.filled) return;
            meta.filled = true;
            var g = meta.grid, frag = document.createDocumentFragment();
            g.style.height = '';
            for (var p = 0; p < meta.lead; p++) frag.appendChild(mk('span', 'lx-ch-cv-pad'));
            for (var d = 1; d <= meta.n; d++) {
                var iso = mkey(meta.y, meta.m) + '-' + pad(d);
                var b = mk('button', 'lx-ch-cv-day is-loading');
                b.type = 'button'; b.setAttribute('data-iso', iso);
                b.tabIndex = iso === s.focusIso ? 0 : -1;
                b.appendChild(mk('span', 'lx-ch-cv-num', String(d)));
                b.appendChild(mk('span', 'lx-ch-cv-info'));
                var full = '';
                try { full = parse(iso).toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' }); } catch (e) { full = iso; }
                b.setAttribute('data-full', full); b.setAttribute('aria-label', full);
                if (iso > s.todayIso) { b.disabled = true; b.classList.remove('is-loading'); b.classList.add('is-future'); }
                if (iso === s.todayIso) b.classList.add('is-today');
                if (iso === s.selected) { b.classList.add('is-selected'); b.setAttribute('aria-current', 'date'); }
                frag.appendChild(b);
            }
            g.appendChild(frag);
            if (s.data[sec.getAttribute('data-month')]) paint(sec); else request(sec.getAttribute('data-month'));
        }
        function paint(sec) {
            var key = sec.getAttribute('data-month'), days = s.data[key], meta = sec._meta;
            if (!days || !meta.filled) return;
            var max = 0, byKm = false, k, v;
            for (k in days) { v = days[k]; if (v.km > 0) byKm = true; }
            for (k in days) { v = days[k]; max = Math.max(max, byKm ? (v.km || 0) : (v.p || 0)); }
            Array.prototype.forEach.call(meta.grid.querySelectorAll('.lx-ch-cv-day'), function (b) {
                b.classList.remove('is-loading');
                var iso = b.getAttribute('data-iso'), info = days[iso], box = b.querySelector('.lx-ch-cv-info');
                box.textContent = '';
                b.classList.toggle('has-data', !!info);
                if (!info) { b.style.removeProperty('--h'); b.setAttribute('aria-label', b.getAttribute('data-full')); return; }
                var sayings = [];
                // One unit per month: in a month measured in km, a day with points
                // but no distance shows none, rather than "1,234 pts" among km.
                var dist = info.km > 0 ? fmtDist(info.km) : (!byKm && info.p ? plural(info.p, 'point') : '');
                if (dist) { box.appendChild(mk('span', 'lx-ch-cv-km', info.km > 0 ? dist : info.p.toLocaleString() + ' pts')); sayings.push(dist); }
                if (info.v) { box.appendChild(mk('span', 'lx-ch-cv-sub', plural(info.v, 'visit'))); sayings.push(plural(info.v, 'visit')); }
                var ind = mk('span', 'lx-ch-cv-ind');
                ['j', 'n', 'ph', 'f', 'a'].forEach(function (key2) {
                    var val = info[key2];
                    if (!val) return;
                    var chip = mk('span', 'lx-ch-cv-chip'); chip.innerHTML = cvIcon(key2);
                    if (val > 1) chip.appendChild(document.createTextNode(String(val)));
                    ind.appendChild(chip);
                    sayings.push(key2 === 'j' || key2 === 'n' ? CV_LABELS[key2] : (val > 1 ? plural(val, CV_LABELS[key2]) : '1 ' + CV_LABELS[key2]));
                });
                if (ind.firstChild) box.appendChild(ind);
                var w = max > 0 ? (byKm ? (info.km || 0) : (info.p || 0)) / max : 0;
                b.style.setProperty('--h', (0.25 + 0.75 * w).toFixed(2));
                b.setAttribute('aria-label', b.getAttribute('data-full') + (sayings.length ? ': ' + sayings.join(', ') : ''));
            });
        }
        function request(key) {
            if (s.data[key] || s.pending[key]) return;
            var keys = [key], k = key;
            for (var c = 0; c < 2; c++) {
                k = olderKey(k);
                if (s.data[k] || s.pending[k] || (s.earliest && k < s.earliest)) break;
                keys.push(k);
            }
            keys.forEach(function (x) { s.pending[x] = true; });
            var url = CV_API + '?from=' + encodeURIComponent(key) + '&months=' + keys.length;
            fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
                .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
                .then(function (j) {
                    if (cv !== s) return;
                    if (j && j.today && j.today !== s.todayIso) s.todayIso = j.today;
                    if (j && 'earliest' in j && !s.limit) {
                        s.earliest = j.earliest || '';
                        s.limit = limitKey();
                        trimTo(s.limit);
                    }
                    var ms = (j && j.months) || {};
                    keys.forEach(function (x) {
                        delete s.pending[x];
                        s.data[x] = ms[x] || {};
                        if (s.secs[x]) paint(s.secs[x]);
                    });
                })
                .catch(function () {
                    if (cv !== s) return;
                    keys.forEach(function (x) { delete s.pending[x]; if (s.secs[x]) s.secs[x].classList.add('is-error'); });
                });
        }
        function trimTo(limit) {
            // The first answer says where the data starts: older months are just empty.
            Object.keys(s.secs).forEach(function (k) {
                if (k < limit) { io.unobserve(s.secs[k]); s.secs[k].remove(); delete s.secs[k]; }
            });
            var keys = Object.keys(s.secs).sort();
            s.oldest = keys.length ? keys[0] : s.oldest;
            if (s.oldest <= limit) tail.hidden = true;
        }
        var io = new IntersectionObserver(function (entries) {
            entries.forEach(function (en) { if (en.isIntersecting) fill(en.target); });
        }, { root: scroller, rootMargin: '700px 0px' });
        var tailIo = new IntersectionObserver(function (entries) {
            if (!entries[0] || !entries[0].isIntersecting) return;
            if (s.limit && s.oldest <= s.limit) { tail.hidden = true; return; }
            addMonths(4);
        }, { root: scroller, rootMargin: '700px 0px' });
        s.io = io; s.tailIo = tailIo;

        // Open at the selected day: build every month down to it (cheap), draw
        // only what is near, and scroll there. Anything older is added on scroll.
        var selKey = s.selected.slice(0, 7);
        var guard = 0;
        addMonths(6);
        while (s.oldest > selKey && guard++ < 600) { addMonth(olderKey(s.oldest)); }
        tailIo.observe(tail);
        function scrollToMonth(key, smooth) {
            var sec = s.secs[key];
            if (!sec) return;
            var head = sec.querySelector('.lx-ch-cv-mh');
            scroller.scrollTo({ top: Math.max(0, sec.offsetTop - 2), behavior: smooth && !reduced() ? 'smooth' : 'auto' });
            if (head) fill(sec);
        }
        s.scrollToMonth = scrollToMonth; s.fill = fill; s.addMonths = addMonths;
        requestAnimationFrame(function () {
            scrollToMonth(selKey, false);
            fill(s.secs[selKey] || s.secs[s.newest]);
            var b = list.querySelector('.lx-ch-cv-day[data-iso="' + s.selected + '"]') || list.querySelector('.lx-ch-cv-day:not(:disabled)');
            if (b) { b.tabIndex = 0; try { b.focus({ preventScroll: true }); } catch (e) { b.focus(); } }
            else closeBtn.focus();
        });

        todayBtn.addEventListener('click', function () {
            s.focusIso = s.todayIso;
            // Jump, not smooth: cvRove measures the day straight after, and its
            // correction cut a running smooth scroll short, leaving today under
            // the sticky month header.
            scrollToMonth(s.todayIso.slice(0, 7), false);
            var b = cvButton(s.todayIso);
            if (b) cvRove(b, true);
        });
        closeBtn.addEventListener('click', function () { cvClose(true); });
        list.addEventListener('click', function (e) {
            var b = e.target && e.target.closest ? e.target.closest('.lx-ch-cv-day') : null;
            if (!b || b.disabled) return;
            var iso = b.getAttribute('data-iso');
            cvClose(false);
            jumpTo(iso);
        });
        root.addEventListener('keydown', cvKey);
        document.addEventListener('click', cvOutside, true);
    }
    function cvButton(iso) {
        if (!cv) return null;
        var sec = cv.secs[iso.slice(0, 7)];
        if (!sec) return null;
        var b = sec.querySelector('.lx-ch-cv-day[data-iso="' + iso + '"]');
        return b;
    }
    function cvRove(b, focus) {
        var old = cv.list.querySelector('.lx-ch-cv-day[tabindex="0"]');
        if (old && old !== b) old.tabIndex = -1;
        b.tabIndex = 0;
        cv.focusIso = b.getAttribute('data-iso');
        if (focus) {
            try { b.focus({ preventScroll: true }); } catch (e) { b.focus(); }
            var r = b.getBoundingClientRect(), sr = cv.scroller.getBoundingClientRect();
            var head = 44;
            if (r.top < sr.top + head) cv.scroller.scrollTop -= (sr.top + head - r.top) + 8;
            else if (r.bottom > sr.bottom) cv.scroller.scrollTop += (r.bottom - sr.bottom) + 8;
        }
    }
    function cvMarkSelected() {
        if (!cv) return;
        var iso = selected || today();
        cv.selected = iso;
        Array.prototype.forEach.call(cv.list.querySelectorAll('.lx-ch-cv-day.is-selected'), function (x) { x.classList.remove('is-selected'); x.removeAttribute('aria-current'); });
        var b = cvButton(iso);
        if (b) { b.classList.add('is-selected'); b.setAttribute('aria-current', 'date'); }
    }
    function cvKey(e) {
        if (!cv) return;
        if (e.key === 'Escape') {
            if (document.querySelector('.lx-ch-cal')) return;      // the date picker closes first
            var np = document.getElementById('notif-panel');
            if (np && !np.hidden) return;
            e.preventDefault(); e.stopPropagation(); cvClose(true); return;
        }
        if (e.key === 'Tab') {
            var f = Array.prototype.filter.call(cv.root.querySelectorAll('button:not(:disabled)'), function (x) { return x.tabIndex >= 0 && x.offsetParent !== null; });
            if (!f.length) return;
            var first = f[0], last = f[f.length - 1];
            if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
            return;
        }
        var t = e.target;
        if (!t || !t.classList || !t.classList.contains('lx-ch-cv-day')) return;
        var iso = t.getAttribute('data-iso'), n = null;
        if (e.key === 'ArrowLeft') n = addDays(iso, -1);
        else if (e.key === 'ArrowRight') n = addDays(iso, 1);
        else if (e.key === 'ArrowUp') n = addDays(iso, -7);
        else if (e.key === 'ArrowDown') n = addDays(iso, 7);
        else if (e.key === 'PageUp' || e.key === 'PageDown') {
            var d = parse(iso); d.setMonth(d.getMonth() + (e.key === 'PageUp' ? -1 : 1)); n = isoOf(d);
        }
        if (!n) return;
        e.preventDefault();
        if (n > cv.todayIso) n = cv.todayIso;
        var key = n.slice(0, 7);
        var guard = 0;
        while (!cv.secs[key] && cv.oldest > key && !(cv.limit && cv.oldest <= cv.limit) && guard++ < 600) cv.addMonths(1);
        var sec = cv.secs[key];
        if (!sec) return;
        cv.fill(sec);
        var b = cvButton(n);
        if (b && !b.disabled) cvRove(b, true);
    }
    function cvOutside(e) {
        if (!cv) return;
        var t = e.target;
        if (!t || !t.closest) return;
        if (cv.root.contains(t) || t.closest('.lx-ch-cal')) return;
        // A click on the sidebar chrome (menus, bell) must not open under the overlay.
        if (t.closest('[data-ch-jump-open], #lx-ch-collapse')) return;
        if (t.closest('#lx-ch-side, #notif, .notif-panel')) cvClose(false);
    }
    function cvClose(refocus) {
        if (!cv) return;
        var s = cv; cv = null;
        document.removeEventListener('click', cvOutside, true);
        try { s.io.disconnect(); s.tailIo.disconnect(); } catch (e) {}
        de.style.overflow = s.prevOverflow;
        s.root.classList.remove('is-open');
        var done = function () { if (s.root.parentNode) s.root.parentNode.removeChild(s.root); };
        if (reduced()) done(); else setTimeout(done, 160);
        if (refocus) {
            var o = s.opener && s.opener.offsetParent !== null ? s.opener : document.querySelector('[data-ch-jump-open]:not([hidden])');
            if (!o || o.offsetParent === null) o = document.querySelector('[data-ch-sheet-open]');
            if (o && o.focus) { try { o.focus({ preventScroll: true }); } catch (e) {} }
        }
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-ch-jump-open]'), function (btn) {
        btn.addEventListener('click', function () { if (cv) cvClose(true); else openCalendar(btn); });
    });
    syncJump();

    // ── "/" opens search ──────────────────────────────────────────────
    document.addEventListener('keydown', function (e) {
        if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey || e.defaultPrevented) return;
        var t = e.target;
        var tag = t && t.tagName ? t.tagName.toLowerCase() : '';
        if (tag === 'input' || tag === 'textarea' || tag === 'select' || (t && t.isContentEditable)) return;
        if (document.querySelector('.rly-dialog-overlay.open, .ask-app')) return;  // Ask has its own "/"
        var own = document.getElementById('search-input');
        if (own) { e.preventDefault(); try { own.focus(); if (own.select) own.select(); } catch (x) {} return; }
        var link = document.getElementById('lx-ch-search');
        if (link && link.href) { e.preventDefault(); location.href = link.href; }
    });

    // ── Phone "More" sheet ────────────────────────────────────────────
    var sheet = document.getElementById('lx-ch-sheet');
    var scrim = document.getElementById('lx-ch-sheet-scrim');
    var opener = document.querySelector('[data-ch-sheet-open]');
    var lastFocus = null;
    var hideTimer = 0;
    var closeSheet = null;
    function reduced() {
        try { return !!(window.RoamlyStyle && window.RoamlyStyle.reducedMotion && window.RoamlyStyle.reducedMotion()); }
        catch (e) { return false; }
    }
    if (sheet && scrim && opener) {
        var sheetFocusables = function () {
            return Array.prototype.slice.call(sheet.querySelectorAll('a[href], button:not([disabled]), input:not([disabled])'))
                .filter(function (el) { return el.offsetParent !== null || el === document.activeElement; });
        };
        var openSheet = function () {
            clearTimeout(hideTimer);
            lastFocus = document.activeElement;
            sheet.hidden = false; scrim.hidden = false;
            // Next frame, so the transform transition runs from its closed state.
            requestAnimationFrame(function () {
                requestAnimationFrame(function () { sheet.classList.add('is-open'); scrim.classList.add('is-open'); });
            });
            opener.setAttribute('aria-expanded', 'true');
            de.style.overflow = 'hidden';
            var first = sheet.querySelector('.lx-ch-sheet-search') || sheetFocusables()[0];
            if (first) setTimeout(function () { try { first.focus({ preventScroll: true }); } catch (e) { first.focus(); } }, 30);
        };
        closeSheet = function () {
            if (sheet.hidden) return;
            sheet.classList.remove('is-open'); scrim.classList.remove('is-open');
            opener.setAttribute('aria-expanded', 'false');
            de.style.overflow = '';
            clearTimeout(hideTimer);
            hideTimer = setTimeout(function () { sheet.hidden = true; scrim.hidden = true; }, reduced() ? 0 : 220);
            if (lastFocus && lastFocus.focus) { try { lastFocus.focus({ preventScroll: true }); } catch (e) {} }
        };
        opener.addEventListener('click', function () { if (sheet.hidden) openSheet(); else closeSheet(); });
        scrim.addEventListener('click', closeSheet);
        Array.prototype.forEach.call(sheet.querySelectorAll('[data-ch-sheet-close]'), function (b) {
            b.addEventListener('click', closeSheet);
        });
        sheet.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') {
                var np = document.getElementById('notif-panel');
                if (np && !np.hidden) return;   // base.html closes the bell first
                e.preventDefault(); closeSheet(); return;
            }
            if (e.key !== 'Tab') return;
            var f = sheetFocusables();
            if (!f.length) return;
            var first = f[0], last = f[f.length - 1];
            if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        });
    }

    // ── Bell: sidebar foot on desktop, sheet header on phones ─────────
    function placeBell() {
        var bell = document.getElementById('notif');
        var slot = document.getElementById(isPhone() ? 'lx-ch-bell-sheet' : 'lx-ch-bell-side');
        if (bell && slot && bell.parentNode !== slot) slot.appendChild(bell);
    }
    placeBell();
    function onBreakpoint() {
        if (!isPhone() && closeSheet) closeSheet();
        placeBell();
        hideTip();
    }
    if (phoneMq.addEventListener) phoneMq.addEventListener('change', onBreakpoint);
    else if (phoneMq.addListener) phoneMq.addListener(onBreakpoint);

    // The bell is inside the closed sheet on a phone: mirror its unread dot on
    // the dock's More item so a pending notification is still visible.
    var dot = document.getElementById('notif-dot');
    var dockDot = document.getElementById('lx-ch-dock-dot');
    if (dot && dockDot && window.MutationObserver) {
        var syncDot = function () { dockDot.hidden = !!dot.hidden; };
        syncDot();
        new MutationObserver(syncDot).observe(dot, { attributes: true, attributeFilter: ['hidden'] });
    }

    // Escape: innermost first. A sidebar menu closes before anything else; the
    // bell and dialogs handle their own.
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') hideTip();
    });
})();
