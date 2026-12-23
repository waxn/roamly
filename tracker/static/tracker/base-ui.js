// RoamlyForms, RoamlyDialog and RoamlyToast (extracted from base.html). Loads after
// each page's own scripts, as the inline blocks did.

        // ══════════════════════════════════════════════════════════════
        // RoamlyForms — custom <select> + <input type="date"> widgets.
        // Progressive enhancement: the native control stays in the DOM as
        // the data model (hidden) and remains the source of truth. The
        // custom UI writes the native .value and dispatches real input/
        // change events, so all existing page JS keeps working untouched.
        // Programmatic `el.value = x` is intercepted so the visible label
        // stays in sync even when set from code (it doesn't fire change).
        // ══════════════════════════════════════════════════════════════
        (function() {
            if (window.RoamlyForms) return;
            const MONTHS = ['January','February','March','April','May','June','July',
                'August','September','October','November','December'];
            const DOW = ['Mo','Tu','We','Th','Fr','Sa','Su'];
            const CHEVRON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';
            const CAL_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4.5" width="18" height="17" rx="2.5"/><path d="M3 9.5h18M8 2.5v4M16 2.5v4"/></svg>';

            const pad = n => String(n).padStart(2, '0');
            const fire = (el, type) => el.dispatchEvent(new Event(type, { bubbles: true }));
            const parseISO = v => { if (!v) return null; const [y,m,d] = v.split('-').map(Number); return y ? new Date(y, m-1, d) : null; };
            const toISO = dt => `${dt.getFullYear()}-${pad(dt.getMonth()+1)}-${pad(dt.getDate())}`;

            // Copy box metrics from the native control so the trigger blends
            // into whatever context it sits in (small sidebar vs .form-control).
            function copyMetrics(src, dst) {
                const cs = getComputedStyle(src);
                ['fontSize','fontFamily','fontWeight','fontStyle','textTransform','letterSpacing',
                 'lineHeight','paddingTop','paddingBottom','paddingLeft','borderRadius'].forEach(p => { dst.style[p] = cs[p]; });
                dst.style.paddingRight = `calc(${cs.paddingRight} + 0.6em)`;
            }
            function sizeWrap(el, wrap) {
                const fw = el.offsetWidth;
                const pw = el.parentElement ? el.parentElement.clientWidth : fw;
                if (pw > 0 && fw / pw < 0.8) { wrap.style.display = 'inline-block'; wrap.style.minWidth = fw + 'px'; }
            }

            // Intercept `el.value = x` (and selectedIndex) so the visible UI
            // refreshes on programmatic sets, which don't fire change.
            function intercept(el, proto, onSet) {
                const d = Object.getOwnPropertyDescriptor(proto, 'value');
                if (d && d.configurable) Object.defineProperty(el, 'value', {
                    configurable: true, get() { return d.get.call(this); },
                    set(v) { d.set.call(this, v); try { onSet(); } catch (e) {} },
                });
                if (el instanceof HTMLSelectElement) {
                    const si = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'selectedIndex');
                    if (si && si.configurable) Object.defineProperty(el, 'selectedIndex', {
                        configurable: true, get() { return si.get.call(this); },
                        set(v) { si.set.call(this, v); try { onSet(); } catch (e) {} },
                    });
                }
            }
            function placePopup(trigger, pop) {
                const r = trigger.getBoundingClientRect();
                const pw = pop.offsetWidth, ph = pop.offsetHeight;
                let left = r.left;
                if (left + pw > innerWidth - 8) left = innerWidth - pw - 8;
                if (left < 8) left = 8;
                pop.style.left = left + 'px';
                const below = innerHeight - r.bottom;
                const above = below < ph + 8 && r.top > ph + 8;
                pop.style.top = (above ? r.top - ph - 4 : r.bottom + 4) + 'px';
                // Origin-aware entrance: scale out from the point under the
                // trigger's centre, on whichever edge faces it.
                const ox = Math.max(0, Math.min(pw, r.left + r.width / 2 - left));
                pop.style.setProperty('--rly-origin', ox + 'px ' + (above ? '100%' : '0'));
            }

            // A modal <dialog> sits in the top layer and makes the rest of the
            // page inert, so a popup opened from one has to live inside it.
            const popupHost = trigger => trigger.closest('dialog[open]') || document.body;

            // ── <select> ──
            // Carry the native control's accessible name onto the generated
            // trigger.
            //
            // Both enhancers copied only .title, then hid the native element with
            // display:none — which removes it, and any <label for> pointing at it,
            // from the accessibility tree. Since enhance(document) runs globally
            // plus a MutationObserver, that silently stripped the name from EVERY
            // select and date input in the app: a screen reader announced "button,
            // Dark" with no indication of what it controlled.
            let rlyAutoId = 0;
            function carryLabel(native, trigger) {
                if (!native.id) native.id = 'rly-native-' + (++rlyAutoId);
                if (!trigger.id) trigger.id = native.id + '-trigger';

                // Repoint any real <label for> at the thing now doing the work.
                const label = document.querySelector(`label[for="${CSS.escape(native.id)}"]`);
                if (label) {
                    label.htmlFor = trigger.id;
                    return;
                }
                // Otherwise fall back through the other ways a name can be given.
                const explicit = native.getAttribute('aria-label');
                const labelledby = native.getAttribute('aria-labelledby');
                if (explicit) trigger.setAttribute('aria-label', explicit);
                else if (labelledby) trigger.setAttribute('aria-labelledby', labelledby);
                else if (native.title) trigger.setAttribute('aria-label', native.title);
                else {
                    // Last resort: a wrapping <label>, or a preceding label-ish
                    // sibling. settings.html uses <label class="pref-label">Theme
                    // </label> with the control as a SIBLING and no for=, which is
                    // how 22 settings controls ended up with no name at all.
                    const wrapping = native.closest('label');
                    const prev = native.previousElementSibling;
                    const src = wrapping || (prev && /^(LABEL|SPAN|H\d)$/.test(prev.tagName) ? prev : null);
                    const text = src && src.textContent ? src.textContent.trim() : '';
                    if (text) trigger.setAttribute('aria-label', text.replace(/\s+/g, ' ').slice(0, 120));
                }
            }

            function enhanceSelect(sel) {
                if (sel.dataset.rlyEnhanced || sel.multiple || sel.size > 1 || sel.classList.contains('rly-native')) return;
                sel.dataset.rlyEnhanced = '1';
                const wrap = document.createElement('div');
                wrap.className = 'rly-select';
                sizeWrap(sel, wrap);
                const trigger = document.createElement('button');
                trigger.type = 'button';
                trigger.className = 'rly-select-trigger';
                trigger.setAttribute('aria-haspopup', 'listbox');
                trigger.setAttribute('aria-expanded', 'false');
                if (sel.title) trigger.title = sel.title;
                carryLabel(sel, trigger);
                if (sel.disabled) trigger.disabled = true;
                // Follow later changes too. Setting `sel.disabled` reflects to the
                // attribute, so this sees code that enables a select once its data
                // has loaded (Settings' snapping provider); copying the state only
                // once left such a select greyed out for good.
                new MutationObserver(() => {
                    trigger.disabled = sel.disabled;
                    if (sel.disabled) close();
                }).observe(sel, { attributes: true, attributeFilter: ['disabled'] });
                copyMetrics(sel, trigger);
                const label = document.createElement('span');
                label.className = 'rly-select-label';
                const arrow = document.createElement('span');
                arrow.className = 'rly-select-arrow';
                arrow.innerHTML = CHEVRON;
                trigger.append(label, arrow);
                sel.parentNode.insertBefore(wrap, sel);
                wrap.append(sel, trigger);
                sel.classList.add('rly-hidden-native');

                const syncLabel = () => {
                    const opt = sel.options[sel.selectedIndex];
                    label.textContent = opt ? opt.textContent : '';
                };
                syncLabel();
                intercept(sel, HTMLSelectElement.prototype, syncLabel);
                // Options filled in after load (innerHTML of <option selected>,
                // as Settings' Zepp API host does) change the selection without
                // touching .value, so the trigger stayed blank. Watch the list.
                new MutationObserver(syncLabel).observe(sel, { childList: true, subtree: true, characterData: true });

                let menu = null, active = -1;
                const highlight = () => menu && Array.from(menu.children).forEach((c, i) => c.classList.toggle('active', i === active));
                function close() {
                    if (!menu) return;
                    menu.remove(); menu = null;
                    trigger.setAttribute('aria-expanded', 'false');
                    wrap.classList.remove('open');
                    document.removeEventListener('click', onDoc, true);
                    document.removeEventListener('keydown', onKey, true);
                    removeEventListener('resize', reposition);
                    removeEventListener('scroll', onScroll, true);
                }
                const reposition = () => menu && placePopup(trigger, menu);
                const onScroll = e => menu && !menu.contains(e.target) && close();
                const onDoc = e => menu && !menu.contains(e.target) && !trigger.contains(e.target) && close();
                function move(d) {
                    const n = sel.options.length; if (!n) return;
                    let i = active < 0 ? sel.selectedIndex : active;
                    for (let k = 0; k < n; k++) { i = (i + d + n) % n; if (!sel.options[i].disabled) break; }
                    active = i; highlight();
                    const el = menu.children[i]; if (el) el.scrollIntoView({ block: 'nearest' });
                }
                function commit(i) {
                    if (i < 0 || sel.options[i].disabled) return;
                    if (sel.selectedIndex !== i) { sel.selectedIndex = i; fire(sel, 'input'); fire(sel, 'change'); }
                    close(); trigger.focus();
                }
                function onKey(e) {
                    if (!menu) return;
                    if (e.key === 'Escape') { e.preventDefault(); close(); trigger.focus(); }
                    else if (e.key === 'ArrowDown') { e.preventDefault(); move(1); }
                    else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
                    else if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); commit(active); }
                }
                function open() {
                    if (menu || sel.disabled) return;
                    menu = document.createElement('div');
                    menu.className = 'rly-select-menu';
                    menu.setAttribute('role', 'listbox');
                    copyMetrics(trigger, menu);
                    menu.style.padding = '5px';
                    Array.from(sel.options).forEach((opt, i) => {
                        const item = document.createElement('div');
                        item.className = 'rly-select-option';
                        item.setAttribute('role', 'option');
                        item.textContent = opt.textContent;
                        if (opt.disabled) item.classList.add('disabled');
                        if (i === sel.selectedIndex) { item.classList.add('selected'); item.setAttribute('aria-selected', 'true'); }
                        item.addEventListener('click', () => commit(i));
                        menu.appendChild(item);
                    });
                    popupHost(trigger).appendChild(menu);
                    trigger.setAttribute('aria-expanded', 'true');
                    wrap.classList.add('open');
                    placePopup(trigger, menu);
                    const s = menu.querySelector('.selected'); if (s) s.scrollIntoView({ block: 'nearest' });
                    active = sel.selectedIndex; highlight();
                    document.addEventListener('click', onDoc, true);
                    document.addEventListener('keydown', onKey, true);
                    addEventListener('resize', reposition);
                    addEventListener('scroll', onScroll, true);
                }
                trigger.addEventListener('click', e => { e.preventDefault(); e.stopPropagation(); menu ? close() : open(); });
                trigger.addEventListener('keydown', e => {
                    if (!menu && (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); open(); }
                });
            }

            // ── <input type="date"> ──
            function enhanceDate(inp) {
                if (inp.dataset.rlyEnhanced || inp.classList.contains('rly-native')) return;
                inp.dataset.rlyEnhanced = '1';
                const wrap = document.createElement('div');
                wrap.className = 'rly-date';
                sizeWrap(inp, wrap);
                const trigger = document.createElement('button');
                trigger.type = 'button';
                trigger.className = 'rly-date-trigger';
                trigger.setAttribute('aria-haspopup', 'dialog');
                trigger.setAttribute('aria-expanded', 'false');
                if (inp.title) trigger.title = inp.title;
                carryLabel(inp, trigger);
                if (inp.disabled) trigger.disabled = true;
                // Follow later changes, as the select widget does.
                new MutationObserver(() => {
                    trigger.disabled = inp.disabled;
                    if (inp.disabled) close();
                }).observe(inp, { attributes: true, attributeFilter: ['disabled'] });
                copyMetrics(inp, trigger);
                const icon = document.createElement('span');
                icon.className = 'rly-date-icon';
                icon.innerHTML = CAL_ICON;
                const label = document.createElement('span');
                label.className = 'rly-date-label';
                trigger.append(icon, label);
                inp.parentNode.insertBefore(wrap, inp);
                wrap.append(inp, trigger);
                inp.classList.add('rly-hidden-native');

                const ph = inp.getAttribute('placeholder') || 'Select date';
                const syncLabel = () => {
                    const dt = parseISO(inp.value);
                    label.textContent = dt ? dt.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) : ph;
                    wrap.classList.toggle('is-empty', !inp.value);
                };
                syncLabel();
                intercept(inp, HTMLInputElement.prototype, syncLabel);

                let pop = null, vy, vm, mode = 'days';
                const bounds = () => ({ min: parseISO(inp.min), max: parseISO(inp.max) });
                function close() {
                    if (!pop) return;
                    pop.remove(); pop = null;
                    trigger.setAttribute('aria-expanded', 'false');
                    wrap.classList.remove('open');
                    document.removeEventListener('click', onDoc, true);
                    document.removeEventListener('keydown', onKey, true);
                    removeEventListener('resize', reposition);
                    removeEventListener('scroll', onScroll, true);
                }
                const reposition = () => pop && placePopup(trigger, pop);
                const onScroll = e => pop && !pop.contains(e.target) && close();
                const onDoc = e => pop && !pop.contains(e.target) && !trigger.contains(e.target) && close();
                const onKey = e => { if (pop && e.key === 'Escape') { e.preventDefault(); close(); trigger.focus(); } };
                function setVal(v) { const changed = inp.value !== v; inp.value = v; if (changed) { fire(inp, 'input'); fire(inp, 'change'); } }
                function pick(dt) { setVal(toISO(dt)); close(); trigger.focus(); }
                function render() {
                    const { min, max } = bounds();
                    const sel = parseISO(inp.value);
                    const today = new Date(); today.setHours(0, 0, 0, 0);
                    let h;
                    if (mode === 'months') {
                        // Fast month/year jump: ‹ year › nav + a 12-month grid.
                        h = '<div class="rly-cal-head">'
                            + '<button type="button" class="rly-cal-nav" data-nav="-1" aria-label="Previous year">‹</button>'
                            + `<button type="button" class="rly-cal-title" data-back>${vy}</button>`
                            + '<button type="button" class="rly-cal-nav" data-nav="1" aria-label="Next year">›</button></div>'
                            + '<div class="rly-cal-months">';
                        for (let m = 0; m < 12; m++) {
                            const dis = (max && new Date(vy, m, 1) > max) || (min && new Date(vy, m + 1, 0) < min);
                            let c = 'rly-cal-month';
                            if (dis) c += ' disabled';
                            if (sel && sel.getFullYear() === vy && sel.getMonth() === m) c += ' selected';
                            if (today.getFullYear() === vy && today.getMonth() === m) c += ' current';
                            h += `<button type="button" class="${c}" data-month="${m}"${dis ? ' disabled' : ''}>${MONTHS[m].slice(0, 3)}</button>`;
                        }
                        h += '</div>';
                    } else {
                        const startDow = (new Date(vy, vm, 1).getDay() + 6) % 7;
                        const days = new Date(vy, vm + 1, 0).getDate();
                        h = '<div class="rly-cal-head">'
                            + '<button type="button" class="rly-cal-nav" data-nav="-1" aria-label="Previous month">‹</button>'
                            + `<button type="button" class="rly-cal-title" data-pick title="Pick month / year">${MONTHS[vm]} ${vy}</button>`
                            + '<button type="button" class="rly-cal-nav" data-nav="1" aria-label="Next month">›</button></div>'
                            + '<div class="rly-cal-grid">' + DOW.map(d => `<span class="rly-cal-dow">${d}</span>`).join('');
                        for (let i = 0; i < startDow; i++) h += '<span class="rly-cal-empty"></span>';
                        for (let d = 1; d <= days; d++) {
                            const dt = new Date(vy, vm, d);
                            const dis = (min && dt < min) || (max && dt > max);
                            let c = 'rly-cal-day';
                            if (dis) c += ' disabled';
                            if (sel && dt.getTime() === sel.getTime()) c += ' selected';
                            if (dt.getTime() === today.getTime()) c += ' today';
                            h += `<button type="button" class="${c}" data-day="${d}"${dis ? ' disabled' : ''}>${d}</button>`;
                        }
                        h += '</div>';
                    }
                    h += '<div class="rly-cal-foot">'
                        + '<button type="button" class="rly-cal-foot-btn" data-today>today</button>'
                        + '<button type="button" class="rly-cal-foot-btn" data-clear>clear</button></div>';
                    pop.innerHTML = h;
                    const reflow = () => { render(); placePopup(trigger, pop); };
                    pop.querySelectorAll('[data-nav]').forEach(b => b.addEventListener('click', e => {
                        e.stopPropagation();
                        const d = +b.dataset.nav;
                        if (mode === 'months') vy += d;
                        else { vm += d; if (vm < 0) { vm = 11; vy--; } if (vm > 11) { vm = 0; vy++; } }
                        reflow();
                    }));
                    const pickBtn = pop.querySelector('[data-pick]');
                    if (pickBtn) pickBtn.addEventListener('click', e => { e.stopPropagation(); mode = 'months'; reflow(); });
                    const backBtn = pop.querySelector('[data-back]');
                    if (backBtn) backBtn.addEventListener('click', e => { e.stopPropagation(); mode = 'days'; reflow(); });
                    pop.querySelectorAll('.rly-cal-month:not(.disabled)').forEach(b =>
                        b.addEventListener('click', e => { e.stopPropagation(); vm = +b.dataset.month; mode = 'days'; reflow(); }));
                    pop.querySelectorAll('.rly-cal-day:not(.disabled)').forEach(b =>
                        b.addEventListener('click', e => { e.stopPropagation(); pick(new Date(vy, vm, +b.dataset.day)); }));
                    pop.querySelector('[data-today]').addEventListener('click', e => {
                        e.stopPropagation();
                        const t = new Date(); t.setHours(0, 0, 0, 0);
                        const { min, max } = bounds();
                        if ((min && t < min) || (max && t > max)) return;
                        pick(t);
                    });
                    pop.querySelector('[data-clear]').addEventListener('click', e => { e.stopPropagation(); setVal(''); close(); trigger.focus(); });
                }
                function open() {
                    if (pop || inp.disabled) return;
                    const cur = parseISO(inp.value) || new Date();
                    vy = cur.getFullYear(); vm = cur.getMonth(); mode = 'days';
                    pop = document.createElement('div');
                    pop.className = 'rly-cal';
                    pop.setAttribute('role', 'dialog');
                    popupHost(trigger).appendChild(pop);
                    render();
                    trigger.setAttribute('aria-expanded', 'true');
                    wrap.classList.add('open');
                    placePopup(trigger, pop);
                    document.addEventListener('click', onDoc, true);
                    document.addEventListener('keydown', onKey, true);
                    addEventListener('resize', reposition);
                    addEventListener('scroll', onScroll, true);
                }
                trigger.addEventListener('click', e => { e.preventDefault(); e.stopPropagation(); pop ? close() : open(); });
            }

            function enhance(root) {
                (root || document).querySelectorAll('select:not([data-rly-enhanced])').forEach(enhanceSelect);
                (root || document).querySelectorAll('input[type="date"]:not([data-rly-enhanced])').forEach(enhanceDate);
            }
            window.RoamlyForms = { enhance };
            enhance(document);

            // Catch controls injected later (modals, dynamic editors).
            let pending = false;
            new MutationObserver(muts => {
                if (pending) return;
                for (const m of muts) {
                    for (const n of m.addedNodes) {
                        if (n.nodeType !== 1) continue;
                        if (n.matches && (n.matches('select') || n.matches('input[type="date"]')) ||
                            (n.querySelector && n.querySelector('select, input[type="date"]'))) {
                            pending = true;
                            requestAnimationFrame(() => { pending = false; enhance(document); });
                            return;
                        }
                    }
                }
            }).observe(document.body, { childList: true, subtree: true });
        })();

        // RoamlyDialog — alert()/confirm() replacement, styled to match the app.
        // window.roamlyAlert(message, {title}) -> Promise<void>
        // window.roamlyConfirm(message, {title, danger, confirmText, cancelText}) -> Promise<boolean>
        // window.roamlyPrompt(message, {fields:[{name,label,type,...}], ...}) -> Promise<values|null>
        (function() {
            if (window.RoamlyDialog) return;
            let overlay, titleEl, msgEl, fieldsEl, actionsEl;

            function ensureDom() {
                if (overlay) return;
                overlay = document.createElement('div');
                overlay.className = 'rly-dialog-overlay';
                overlay.innerHTML =
                    '<div class="rly-dialog" role="alertdialog" aria-modal="true" aria-labelledby="rlyDialogTitle" aria-describedby="rlyDialogMsg">' +
                        '<h3 class="rly-dialog-title" id="rlyDialogTitle"></h3>' +
                        '<p class="rly-dialog-msg" id="rlyDialogMsg"></p>' +
                        '<div class="rly-dialog-fields"></div>' +
                        '<div class="rly-dialog-actions"></div>' +
                    '</div>';
                document.body.appendChild(overlay);
                titleEl = overlay.querySelector('.rly-dialog-title');
                msgEl = overlay.querySelector('.rly-dialog-msg');
                fieldsEl = overlay.querySelector('.rly-dialog-fields');
                actionsEl = overlay.querySelector('.rly-dialog-actions');
            }

            let active = null; // { close(result) }

            function show(isConfirm, message, opts) {
                opts = opts || {};
                ensureDom();
                if (active) active.close(isConfirm ? false : undefined);
                const fields = opts.fields || [];
                return new Promise(function(resolve) {
                    titleEl.textContent = opts.title || '';
                    titleEl.style.display = opts.title ? '' : 'none';
                    msgEl.textContent = message == null ? '' : String(message);
                    actionsEl.innerHTML = '';
                    fieldsEl.innerHTML = '';

                    // Restore focus to whatever opened the dialog. Without this,
                    // dismissing it dropped focus onto <body> and a keyboard user
                    // had to tab from the top of the page again.
                    const opener = document.activeElement;

                    const inputs = {};
                    fields.forEach(function(f, i) {
                        const wrap = document.createElement('label');
                        wrap.className = 'rly-dialog-field';
                        const id = 'rly-dlg-f-' + i;
                        wrap.htmlFor = id;
                        const span = document.createElement('span');
                        span.textContent = f.label || f.name;
                        const input = document.createElement('input');
                        input.id = id;
                        input.type = f.type || 'text';
                        input.name = f.name;
                        if (f.placeholder) input.placeholder = f.placeholder;
                        if (f.value != null) input.value = f.value;
                        if (f.readOnly) { input.readOnly = true; input.addEventListener('focus', function() { input.select(); }); }
                        if (f.autocomplete) input.autocomplete = f.autocomplete;
                        if (f.inputmode) input.inputMode = f.inputmode;
                        wrap.appendChild(span);
                        wrap.appendChild(input);
                        fieldsEl.appendChild(wrap);
                        inputs[f.name] = input;
                    });

                    function values() {
                        const out = {};
                        Object.keys(inputs).forEach(function(k) { out[k] = inputs[k].value; });
                        return out;
                    }

                    function close(result) {
                        overlay.classList.remove('open');
                        document.removeEventListener('keydown', onKey);
                        active = null;
                        if (opener && opener.focus) { try { opener.focus(); } catch (e) {} }
                        resolve(result);
                    }
                    active = { close };

                    function onKey(ev) {
                        if (ev.key === 'Escape') {
                            ev.preventDefault();
                            close(isConfirm ? (fields.length ? null : false) : undefined);
                            return;
                        }
                        if (ev.key === 'Tab') {
                            // Trap focus inside the dialog. Without this, Tab walked
                            // out into the page behind the scrim, where a keyboard
                            // user could operate controls the overlay was covering.
                            const f = overlay.querySelectorAll('input, button, [href], select, textarea');
                            if (!f.length) return;
                            const first = f[0], last = f[f.length - 1];
                            if (ev.shiftKey && document.activeElement === first) {
                                ev.preventDefault(); last.focus();
                            } else if (!ev.shiftKey && document.activeElement === last) {
                                ev.preventDefault(); first.focus();
                            }
                            return;
                        }
                        // Enter is deliberately NOT handled globally. It used to
                        // resolve true from anywhere in the dialog, so tabbing to
                        // Cancel on a destructive confirm and pressing Enter
                        // performed the deletion. A focused button handles Enter
                        // natively, which is the correct behaviour.
                    }

                    if (isConfirm) {
                        const cancelBtn = document.createElement('button');
                        cancelBtn.type = 'button';
                        cancelBtn.className = 'rly-dialog-btn rly-dialog-btn-secondary';
                        cancelBtn.textContent = opts.cancelText || 'Cancel';
                        cancelBtn.onclick = function() { close(false); };
                        const okBtn = document.createElement('button');
                        okBtn.type = 'button';
                        okBtn.className = 'rly-dialog-btn ' + (opts.danger ? 'rly-dialog-btn-danger' : 'rly-dialog-btn-primary');
                        okBtn.textContent = opts.confirmText || (opts.danger && dangerVerb(message)) || 'OK';
                        okBtn.onclick = function() { close(fields.length ? values() : true); };
                        // A destructive confirm with nothing to type is held,
                        // not clicked (RoamlyMotion.hold): an accidental tap
                        // can't delete. Keyboard activation still confirms.
                        if (opts.danger && !fields.length && opts.hold !== false && window.RoamlyMotion) {
                            okBtn.onclick = null;
                            // A message with no known leading verb leaves the
                            // label as "OK", which can't take "Hold to …".
                            const verb = okBtn.textContent;
                            window.RoamlyMotion.hold(okBtn, function() { close(true); }, {
                                hint: verb === 'OK' ? 'Hold to confirm' : 'Hold to ' + verb.charAt(0).toLowerCase() + verb.slice(1),
                            });
                        }
                        actionsEl.appendChild(cancelBtn);
                        actionsEl.appendChild(okBtn);
                        cancelBtn.onclick = function() { close(fields.length ? null : false); };
                        overlay.onclick = function(ev) {
                            if (ev.target === overlay) close(fields.length ? null : false);
                        };
                        // With fields, focus the first input rather than the button —
                        // and on a destructive confirm the safe default is Cancel.
                        setTimeout(function() {
                            const firstInput = fieldsEl.querySelector('input');
                            if (firstInput) firstInput.focus();
                            else if (opts.danger) cancelBtn.focus();
                            else okBtn.focus();
                        }, 30);
                    } else {
                        const okBtn = document.createElement('button');
                        okBtn.type = 'button';
                        okBtn.className = 'rly-dialog-btn rly-dialog-btn-primary';
                        okBtn.textContent = opts.confirmText || 'OK';
                        okBtn.onclick = function() { close(undefined); };
                        actionsEl.appendChild(okBtn);
                        overlay.onclick = function(ev) { if (ev.target === overlay) close(undefined); };
                        setTimeout(function() { okBtn.focus(); }, 30);
                    }
                    document.addEventListener('keydown', onKey);
                    overlay.classList.add('open');
                });
            }

            // A destructive confirm says what it does on its button: "Delete
            // this place?" gets Delete, not OK. Callers that pass confirmText
            // keep it; a message without a known leading verb keeps OK.
            function dangerVerb(message) {
                const m = /^\s*(permanently delete|delete|remove|revoke|discard|clear|empty|sign out|leave|reset|move)\b/i.exec(String(message || ''));
                if (!m) return '';
                const v = m[1].toLowerCase();
                return v === 'permanently delete' ? 'Delete' : v.charAt(0).toUpperCase() + v.slice(1);
            }

            window.RoamlyDialog = {
                alert: function(message, opts) { return show(false, message, opts); },
                confirm: function(message, opts) { return show(true, message, opts); }
            };
            window.RoamlyDialog.prompt = function(message, opts) {
                return show(true, message, opts || {});
            };
            window.roamlyAlert = window.RoamlyDialog.alert;
            window.roamlyConfirm = window.RoamlyDialog.confirm;
            window.roamlyPrompt = window.RoamlyDialog.prompt;
        })();

        // Clickable rows and cards that aren't <button>s carry role="button"
        // tabindex="0"; this makes Enter and Space activate them like a button.
        document.addEventListener('keydown', function(ev) {
            if (ev.key !== 'Enter' && ev.key !== ' ') return;
            const el = ev.target;
            if (!el || !el.matches || !el.matches('[role="button"]:not(button):not(a):not(input)')) return;
            if (ev.defaultPrevented || ev.repeat) return;
            ev.preventDefault();   // Space would scroll the page
            el.click();
        });

        // RoamlyModal — gives a page's own modal RoamlyDialog's keyboard behaviour.
        // Declarative: put data-rly-modal on the overlay and every time the page
        // shows it, it is opened as below. The attribute's value says what Escape
        // does: the name of a global close function ("closeSettings"), a selector
        // for a button inside to click (".bm-cancel-btn"), or empty when the page
        // already handles Escape itself.
        // Or call RoamlyModal.open(overlayEl, {onClose, focus}) right after the page
        // shows its modal. It marks the overlay role="dialog" aria-modal (named by
        // its first heading), moves focus inside, keeps Tab inside, and makes Escape
        // call onClose — the page's own close function, so its clean-up still runs.
        // When the overlay is hidden again, by whatever code path, the trap is
        // released and focus returns to the control that opened it. A RoamlyDialog
        // opened on top (a confirm inside the modal) keeps the keyboard to itself.
        (function() {
            if (window.RoamlyModal) return;
            const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
                              'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
            const stack = [];

            function shown(el) {
                if (!el.isConnected || el.hidden) return false;
                if (!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) return false;
                const cs = getComputedStyle(el);
                return cs.visibility !== 'hidden' && cs.pointerEvents !== 'none';
            }
            function focusables(el) {
                return Array.prototype.filter.call(el.querySelectorAll(FOCUSABLE), function(f) {
                    return f.offsetWidth || f.offsetHeight || f.getClientRects().length;
                });
            }
            function release(entry, restoreFocus) {
                const i = stack.indexOf(entry);
                if (i < 0) return;
                stack.splice(i, 1);
                entry.observer.disconnect();
                if (restoreFocus && entry.opener && entry.opener.isConnected && entry.opener.focus) {
                    try { entry.opener.focus(); } catch (e) { /* opener can't take focus */ }
                }
            }
            function sweep() {
                stack.slice().forEach(function(e) { if (!shown(e.el)) release(e, true); });
            }

            document.addEventListener('keydown', function(ev) {
                sweep();
                const top = stack[stack.length - 1];
                if (!top || ev.defaultPrevented) return;
                if (document.querySelector('.rly-dialog-overlay.open')) return;
                if (ev.key === 'Escape' && top.onClose) {
                    ev.preventDefault();
                    top.onClose();
                    return;
                }
                if (ev.key !== 'Tab') return;
                const f = focusables(top.el);
                if (!f.length) { ev.preventDefault(); return; }
                const first = f[0], last = f[f.length - 1];
                if (!top.el.contains(document.activeElement)) { ev.preventDefault(); first.focus(); }
                else if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
                else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
            });

            let seq = 0;
            window.RoamlyModal = {
                open: function(el, opts) {
                    if (!el) return;
                    opts = opts || {};
                    const old = stack.find(function(e) { return e.el === el; });
                    if (old) release(old, false);
                    if (!el.querySelector('[role="dialog"],[role="alertdialog"]') && !el.getAttribute('role')) {
                        el.setAttribute('role', 'dialog');
                    }
                    const box = el.getAttribute('role') ? el : el.querySelector('[role="dialog"],[role="alertdialog"]');
                    if (box) {
                        box.setAttribute('aria-modal', 'true');
                        if (!box.hasAttribute('aria-label') && !box.hasAttribute('aria-labelledby')) {
                            const h = box.querySelector('h1, h2, h3, h4');
                            if (h) {
                                if (!h.id) h.id = 'rly-modal-h-' + (++seq);
                                box.setAttribute('aria-labelledby', h.id);
                            }
                        }
                    }
                    const entry = {
                        el: el, onClose: opts.onClose || null,
                        opener: document.activeElement && document.activeElement !== document.body ? document.activeElement : null,
                        observer: new MutationObserver(function() {
                            if (!shown(el)) release(entry, true);
                        }),
                    };
                    entry.observer.observe(el, { attributes: true, attributeFilter: ['class', 'style', 'hidden'] });
                    stack.push(entry);
                    setTimeout(function() {
                        if (el.contains(document.activeElement)) return; // the page focused something itself
                        const target = opts.focus || focusables(el)[0];
                        if (target) { try { target.focus({ preventScroll: true }); } catch (e) { target.focus(); } }
                    }, 60);
                },
                close: function(el) {
                    const entry = stack.find(function(e) { return e.el === el; });
                    if (entry) release(entry, true);
                },
            };

            function escapeAction(el) {
                const v = (el.getAttribute('data-rly-modal') || '').trim();
                if (!v) return null;
                if (/^[A-Za-z_$][\w$]*$/.test(v)) {
                    return function() { if (typeof window[v] === 'function') window[v](); };
                }
                return function() { const b = el.querySelector(v); if (b) b.click(); };
            }
            function bind(el) {
                if (el._rlyModalBound) return;
                el._rlyModalBound = true;
                let was = shown(el);
                new MutationObserver(function() {
                    const now = shown(el);
                    if (now && !was) window.RoamlyModal.open(el, { onClose: escapeAction(el) });
                    was = now;
                }).observe(el, { attributes: true, attributeFilter: ['class', 'style', 'hidden'] });
            }
            document.querySelectorAll('[data-rly-modal]').forEach(bind);
        })();

        // RoamlyToast — non-blocking success/error confirmation, styled to match RoamlyDialog.
        // window.roamlyToast(message, {type: 'success'|'error', duration}) -> dismiss()
        // duration: 0 disables auto-dismiss (caller must call the returned dismiss()).
        (function() {
            if (window.roamlyToast) return;
            let region;
            function ensureRegion() {
                if (region) return region;
                region = document.createElement('div');
                region.className = 'rly-toast-region';
                document.body.appendChild(region);
                return region;
            }
            window.roamlyToast = function(message, opts) {
                opts = opts || {};
                const el = document.createElement('div');
                el.className = 'rly-toast' + (opts.type === 'error' ? ' rly-toast-error' : '');
                el.setAttribute('role', 'status');
                el.setAttribute('aria-live', 'polite');
                const msg = document.createElement('div');
                msg.className = 'rly-toast-msg';
                msg.textContent = message == null ? '' : String(message);
                const close = document.createElement('button');
                close.type = 'button';
                close.className = 'rly-toast-close';
                close.setAttribute('aria-label', 'Dismiss');
                close.textContent = '×';
                el.appendChild(msg);
                el.appendChild(close);
                ensureRegion().appendChild(el);
                requestAnimationFrame(function() { el.classList.add('show'); });

                let dismissed = false;
                function dismiss() {
                    if (dismissed) return;
                    dismissed = true;
                    el.classList.remove('show');
                    setTimeout(function() { el.remove(); }, 200);
                }
                close.onclick = dismiss;
                const duration = opts.duration == null ? (opts.type === 'error' ? 5000 : 3200) : opts.duration;
                if (duration > 0) setTimeout(dismiss, duration);
                return dismiss;
            };
        })();

        // Flash-on-load convention: ?flash=<key> shows a canned toast once, then
        // strips itself from the URL so a refresh doesn't re-show it.
        (function() {
            const params = new URLSearchParams(window.location.search);
            const key = params.get('flash');
            if (!key) return;
            const FLASH_MESSAGES = {
                joined: 'You joined the adventure.',
                welcome: 'Welcome to Roamly! Your account is ready.',
                unsubscribed: 'Email preferences updated.'
            };
            const message = FLASH_MESSAGES[key];
            params.delete('flash');
            const rest = params.toString();
            const cleanUrl = window.location.pathname + (rest ? '?' + rest : '') + window.location.hash;
            history.replaceState(null, '', cleanUrl);
            if (message && window.roamlyToast) window.roamlyToast(message, { type: 'success' });
        })();

        // Global JS safety net — a page failure should never be silently invisible.
        // Doesn't fix root causes; just makes sure the user sees *something* broke,
        // capped to one toast per page load so a repeating error doesn't spam.
        (function() {
            let shown = false;
            function notify(err) {
                console.error('Unhandled error:', err);
                if (shown) return;
                shown = true;
                if (window.roamlyToast) window.roamlyToast('Something went wrong on this page.', { type: 'error' });
            }
            window.addEventListener('error', function(e) { notify(e.error || e.message); });
            window.addEventListener('unhandledrejection', function(e) { notify(e.reason); });
        })();

        // Offline banner — the service worker already falls back to cached
        // responses while offline; this just tells the user why the data
        // might be stale, so it isn't a silent mystery.
        (function() {
            let banner;
            function ensureBanner() {
                if (banner) return banner;
                banner = document.createElement('div');
                banner.className = 'rly-banner';
                // Say what is actually true. API responses are deliberately not
                // cached by the service worker (a stale answer here is someone's
                // location history), so the old "showing cached data where
                // available" promised something that never happened.
                banner.textContent = "You're offline — anything already on screen stays, but nothing new will load.";
                document.body.appendChild(banner);
                return banner;
            }
            function update() {
                ensureBanner().classList.toggle('show', !navigator.onLine);
            }
            window.addEventListener('online', update);
            window.addEventListener('offline', update);
            if (!navigator.onLine) update();
        })();

        // ══════════════════════════════════════════════════════════════
        // RoamlyMotion — micro-interactions on the shared components.
        // CSS half is the "Micro-interactions" block at the end of base.css.
        // Each piece hooks a signal pages already give (a class flip, a
        // removed skeleton, a disabled button) so page scripts don't change.
        // ══════════════════════════════════════════════════════════════
        (function() {
            if (window.RoamlyMotion) return;
            const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
            const SPRING = 'cubic-bezier(0.34, 1.56, 0.64, 1)';
            const box = el => ({ l: el.offsetLeft, t: el.offsetTop, w: el.offsetWidth, h: el.offsetHeight });

            // ── Selection glide and toggle sweep ──
            // Any button whose "on" state changes when clicked animates it,
            // whatever page or layout it lives on:
            //  · one-of-many groups (pill tabs, the map's basemap buttons, a
            //    layout's segmented control): a copy of the new button's
            //    active fill slides from the old one to it;
            //  · on/off toggles (map layer buttons, chips): the active fill
            //    sweeps in from where you clicked, or drains back into it.
            // The capture phase runs before the page's own handler, so the
            // "before" state is read first; a frame later the page has moved
            // its classes and the "after" state is read. The copy takes the
            // button's own computed fill, so every components set animates
            // in its own look. Anchors navigate away and are skipped.
            const ON_CLASSES = ['active', 'is-active', 'selected', 'on'];
            function isOn(el) {
                for (const c of ON_CLASSES) if (el.classList.contains(c)) return true;
                return el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-selected') === 'true';
            }
            // The settled look of el's current state: its own background
            // transition would otherwise hand back a mid-fade colour.
            function fillOf(el) {
                const prev = el.style.transition;
                el.style.transition = 'none';
                const cs = getComputedStyle(el);
                const f = { background: cs.background, bg: cs.backgroundColor, img: cs.backgroundImage,
                            shadow: cs.boxShadow, radius: cs.borderRadius };
                el.style.transition = prev;
                return f;
            }
            const visible = f => (f.bg !== 'rgba(0, 0, 0, 0)' && f.bg !== 'transparent') || f.img !== 'none' || f.shadow !== 'none';
            function rectIn(el, host) {
                const r = el.getBoundingClientRect(), h = host.getBoundingClientRect();
                return { l: r.left - h.left - host.clientLeft + host.scrollLeft, t: r.top - h.top - host.clientTop + host.scrollTop,
                         w: r.width, h: r.height };
            }
            // One animation per host at a time. A second click while one runs
            // ends the first at once (restoring everything it changed) before
            // anything is measured, so "original" styles are never read from a
            // half-finished animation and nothing is left stuck on.
            const inflight = new WeakMap();
            function endRun(host) { const end = inflight.get(host); if (end) end(); }
            function track(host, anim, cleanup) {
                let ran = false;
                const end = function() {
                    if (ran) return;
                    ran = true;
                    anim.onfinish = anim.oncancel = null;
                    anim.cancel();
                    cleanup();
                    if (inflight.get(host) === end) inflight.delete(host);
                };
                anim.onfinish = anim.oncancel = end;
                inflight.set(host, end);
            }
            // Make host a positioned stacking context for the copy, only for
            // the length of the animation, and hand back how to undo it.
            function hostFor(host, clip) {
                const keep = { position: host.style.position, isolation: host.style.isolation, overflow: host.style.overflow };
                if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
                host.style.isolation = 'isolate';
                if (clip) host.style.overflow = 'hidden';
                return function() { Object.assign(host.style, keep); };
            }
            function ghostOf(f, host) {
                host.querySelectorAll(':scope > .rly-pill-ghost').forEach(g => g.remove());
                const g = document.createElement('span');
                g.className = 'rly-pill-ghost';
                g.setAttribute('aria-hidden', 'true');
                g.style.background = f.background;
                g.style.boxShadow = f.shadow;
                g.style.borderRadius = f.radius;
                host.appendChild(g);
                return g;
            }
            // Drop the stand-in without the button's own fade, or its fill
            // would blink out for a moment after the copy is gone.
            function handBack(el) {
                const keep = el.style.transition;
                el.style.transition = 'none';
                el.classList.remove('rly-glide-to');
                void el.offsetWidth;
                el.style.transition = keep;
            }
            function glide(group, a, to) {
                const f = fillOf(to);
                if (!visible(f)) return;
                const undo = hostFor(group, false);
                const b = rectIn(to, group);
                const ghost = ghostOf(f, group);
                to.classList.add('rly-glide-to');
                const anim = ghost.animate([
                    { left: a.l + 'px', top: a.t + 'px', width: a.w + 'px', height: a.h + 'px' },
                    { left: b.l + 'px', top: b.t + 'px', width: b.w + 'px', height: b.h + 'px' },
                ], { duration: 320, easing: 'cubic-bezier(0.3, 1.3, 0.5, 1)', fill: 'forwards' });
                track(group, anim, function() { handBack(to); ghost.remove(); undo(); });
            }
            function sweep(btn, on, x, before) {
                const f = on ? fillOf(btn) : before;
                if (!visible(f)) return;
                const w = btn.offsetWidth;
                x = Math.max(0, Math.min(w, x));
                const undo = hostFor(btn, true);
                const ghost = ghostOf(f, btn);
                ghost.style.inset = '0';
                // Sweeping on: the button keeps its old (off) fill underneath
                // while the copy of the new one spreads over it.
                const keepBg = btn.style.getPropertyValue('background'), keepBgP = btn.style.getPropertyPriority('background');
                const keepSh = btn.style.getPropertyValue('box-shadow'), keepShP = btn.style.getPropertyPriority('box-shadow');
                if (on) {
                    btn.style.setProperty('background', before.background, 'important');
                    btn.style.setProperty('box-shadow', before.shadow, 'important');
                }
                const shut = 'inset(0 ' + (w - x) + 'px 0 ' + x + 'px)', open = 'inset(0 0 0 0)';
                const anim = ghost.animate([{ clipPath: on ? shut : open }, { clipPath: on ? open : shut }],
                    { duration: on ? 300 : 240, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'forwards' });
                track(btn, anim, function() {
                    if (on) {
                        const keep = btn.style.transition;
                        btn.style.transition = 'none';
                        btn.style.setProperty('background', keepBg, keepBgP);
                        btn.style.setProperty('box-shadow', keepSh, keepShP);
                        if (!keepBg) btn.style.removeProperty('background');
                        if (!keepSh) btn.style.removeProperty('box-shadow');
                        void btn.offsetWidth;
                        btn.style.transition = keep;
                    }
                    ghost.remove(); undo();
                });
            }
            document.addEventListener('click', function(e) {
                const btn = e.target.closest && e.target.closest('button, [role="tab"], [role="button"]');
                if (!btn || btn.tagName === 'A' || btn.disabled || reduced()) return;
                // Menu and popup triggers open something rather than pick it.
                if (btn.hasAttribute('aria-expanded') || btn.hasAttribute('aria-haspopup')) return;
                if (btn.closest('[data-no-glide], .rly-dialog, .rly-select-menu, .rly-cal')) return;
                const group = btn.parentElement;
                if (!group) return;
                endRun(group);
                Array.from(group.children).forEach(endRun);
                const wasOn = isOn(btn);
                const others = Array.from(group.children).filter(c => c !== btn && isOn(c));
                const from = !wasOn && others.length === 1 ? others[0] : null;
                const a = from ? rectIn(from, group) : null;
                const r = btn.getBoundingClientRect();
                const x = e.detail === 0 ? r.width / 2 : e.clientX - r.left;
                const before = fillOf(btn);
                requestAnimationFrame(function() {
                    if (!btn.isConnected) return;
                    const nowOn = isOn(btn);
                    // A lone other "on" sibling that stayed on was an
                    // independent toggle, not the old pick: sweep instead.
                    if (from && nowOn && from.isConnected && !isOn(from)) glide(group, a, btn);
                    else if (nowOn !== wasOn) sweep(btn, nowOn, x, before);
                });
            }, true);

            // ── Skeleton handoff ──
            // When a page swaps its .skeleton placeholders for real content,
            // the new content fades in and settles a few pixels, staggered,
            // instead of popping. Pages either replace the skeletons in one
            // go (innerHTML) or clear then append: a container that just lost
            // its skeletons stays "handing off" for a second, so appends
            // that follow are caught too. Cards only fade (no translate on a
            // .card, which would trap fixed-position popups inside it).
            const hasSkel = n => n.nodeType === 1 &&
                (n.classList.contains('skeleton') || !!n.querySelector('.skeleton'));
            const handing = new WeakMap();
            function settle(nodes, host, state) {
                const quiet = reduced();
                nodes.forEach(function(n) {
                    const el = n.nodeType === 1 ? n : (n.nodeType === 3 && n.textContent.trim() ? host : null);
                    if (!el || el.__rlyHandoff || hasSkel(el)) return;
                    el.__rlyHandoff = true;
                    const card = el.matches('.card, .card *') || !!el.querySelector('.card');
                    const frames = quiet || card
                        ? [{ opacity: 0 }, { opacity: 1 }]
                        : [{ opacity: 0, translate: '0 6px' }, { opacity: 1, translate: '0 0' }];
                    const a = el.animate(frames, {
                        duration: quiet ? 160 : 340, delay: quiet ? 0 : Math.min(state.n++, 8) * 35,
                        easing: 'cubic-bezier(0.22, 1, 0.36, 1)', fill: 'backwards',
                    });
                    a.onfinish = a.oncancel = function() { el.__rlyHandoff = false; };
                });
            }
            new MutationObserver(function(records) {
                const now = performance.now();
                records.forEach(function(r) {
                    let lost = false;
                    for (const n of r.removedNodes) if (hasSkel(n)) { lost = true; break; }
                    if (lost) handing.set(r.target, { until: now + 1200, n: 0 });
                    if (!r.addedNodes.length) return;
                    const state = handing.get(r.target);
                    if (state && state.until > now) settle(Array.from(r.addedNodes), r.target, state);
                });
            }).observe(document.documentElement, { childList: true, subtree: true });

            // ── Toggle squash ──
            // Switches are told apart from plain checkboxes by how they are
            // drawn: appearance:none with a ::after knob. Marked on first
            // touch so the press stretch applies from pointerdown.
            const SWITCHY = '.settings-toggle, [role="switch"]';
            function markSwitch(el) {
                if (!el || el.__rlySw !== undefined) return;
                let sw = el.matches(SWITCHY);
                if (!sw && el.matches('input[type="checkbox"]')) {
                    sw = getComputedStyle(el).appearance === 'none' &&
                         getComputedStyle(el, '::after').content !== 'none';
                }
                el.__rlySw = sw;
                if (sw) el.classList.add('rly-switch');
            }
            function toggleOf(t) {
                if (!t || !t.closest) return null;
                const direct = t.closest('input[type="checkbox"], input[type="radio"], ' + SWITCHY);
                if (direct) return direct;
                const label = t.closest('label');
                return label && label.control && label.control.matches('input[type="checkbox"], input[type="radio"]') ? label.control : null;
            }
            document.addEventListener('pointerdown', e => markSwitch(toggleOf(e.target)), true);
            document.addEventListener('change', function(e) {
                const el = e.target;
                if (!el.matches || !el.matches('input[type="checkbox"], input[type="radio"]')) return;
                markSwitch(el);
                if (el.__rlySw || reduced()) return;
                el.classList.remove('rly-squash');
                void el.offsetWidth;
                el.classList.add('rly-squash');
                el.addEventListener('animationend', () => el.classList.remove('rly-squash'), { once: true });
            }, true);

            // ── Hold to confirm ──
            // hold(btn, onConfirm, {ms, hint}): a pointer press has to stay
            // down for `ms` while the fill runs. Releasing early drains it; a
            // short click shakes the button and swaps its label for the hint.
            // Keyboard clicks (detail 0: Enter, Space, .click()) confirm at
            // once, so the dialog stays usable without a pointer.
            function hold(btn, onConfirm, opts) {
                opts = opts || {};
                const ms = opts.ms || 800;
                const label = btn.textContent;
                let timer = null, done = false, hintTimer = null;
                btn.classList.add('rly-hold');
                btn.style.setProperty('--rly-hold-ms', ms + 'ms');
                btn.setAttribute('aria-description', 'Press and hold to confirm');
                function fire() {
                    if (done) return;
                    done = true; timer = null;
                    btn.classList.remove('rly-holding');
                    btn.classList.add('rly-held');
                    try { if (navigator.vibrate) navigator.vibrate(12); } catch (e) {}
                    onConfirm();
                }
                function stop() {
                    if (!timer) return;
                    clearTimeout(timer); timer = null;
                    btn.classList.remove('rly-holding');
                }
                function nudge() {
                    btn.textContent = opts.hint || 'Hold to confirm';
                    btn.classList.remove('rly-hold-nudge');
                    void btn.offsetWidth;
                    btn.classList.add('rly-hold-nudge');
                    clearTimeout(hintTimer);
                    hintTimer = setTimeout(function() { if (!done) btn.textContent = label; }, 1800);
                }
                btn.addEventListener('pointerdown', function(e) {
                    if (done || (e.pointerType === 'mouse' && e.button !== 0)) return;
                    stop();
                    btn.classList.add('rly-holding');
                    timer = setTimeout(fire, ms);
                });
                ['pointerup', 'pointerleave', 'pointercancel'].forEach(t => btn.addEventListener(t, stop));
                btn.addEventListener('contextmenu', e => e.preventDefault());
                btn.addEventListener('click', function(e) {
                    if (done) return;
                    if (e.detail === 0) fire();
                    else nudge();
                });
                return { cancel: function() { stop(); done = true; } };
            }

            // ── Button to progress ──
            // Pages already say a button is working: they disable it and set
            // a "Saving…" label, or set aria-busy. Either one turns it into a
            // progress bar until it is re-enabled. progress(btn, f) drives it
            // by hand: null = unknown length, 0..1 = fill, false = finished.
            const WORKING = /(\u2026|\.\.\.)\s*$/;
            function working(el) {
                return el.getAttribute('aria-busy') === 'true' ||
                       (el.disabled && WORKING.test(el.textContent));
            }
            function progress(btn, f) {
                if (!btn || btn.tagName !== 'BUTTON') return;
                let bar = btn.querySelector(':scope > .rly-btn-bar');
                if (f === false) {
                    if (!btn.classList.contains('rly-progress') || btn.classList.contains('rly-progress-done')) return;
                    btn.classList.add('rly-progress-done');
                    setTimeout(function() {
                        if (btn.__rlyAuto && working(btn)) return;  // picked up again meanwhile
                        btn.classList.remove('rly-progress', 'rly-progress-done');
                        btn.removeAttribute('data-rly-p');
                        btn.style.removeProperty('--rly-p');
                        btn.style.minWidth = btn.__rlyMinW || '';
                        const b = btn.querySelector(':scope > .rly-btn-bar');
                        if (b) b.remove();
                    }, 480);
                    return;
                }
                if (!btn.classList.contains('rly-progress')) {
                    btn.__rlyMinW = btn.style.minWidth;
                    btn.style.minWidth = btn.offsetWidth + 'px';
                    btn.classList.add('rly-progress');
                }
                btn.classList.remove('rly-progress-done');
                if (!bar) {
                    bar = document.createElement('span');
                    bar.className = 'rly-btn-bar';
                    bar.setAttribute('aria-hidden', 'true');
                    btn.appendChild(bar);
                }
                if (typeof f === 'number') {
                    btn.setAttribute('data-rly-p', '');
                    btn.style.setProperty('--rly-p', Math.max(0, Math.min(1, f)));
                } else {
                    btn.removeAttribute('data-rly-p');
                }
            }
            function syncBtn(el) {
                if (!el || el.tagName !== 'BUTTON') return;
                const on = working(el);
                if (on && !el.classList.contains('rly-progress')) { el.__rlyAuto = true; progress(el, null); }
                else if (on && !el.querySelector(':scope > .rly-btn-bar')) progress(el, null);  // label rewrite dropped the bar
                else if (!on && el.__rlyAuto) { el.__rlyAuto = false; progress(el, false); }
            }
            new MutationObserver(function(records) {
                records.forEach(function(r) {
                    if (r.type === 'attributes') syncBtn(r.target);
                    else if (r.target.tagName === 'BUTTON') syncBtn(r.target);
                });
            }).observe(document.documentElement, {
                subtree: true, childList: true, attributes: true, attributeFilter: ['disabled', 'aria-busy'],
            });
            // A form that really posts (nobody prevented it) shows its
            // submit button working until the next page arrives.
            document.addEventListener('submit', function(e) {
                const b = e.submitter;
                if (e.defaultPrevented || !b || b.tagName !== 'BUTTON' || e.target.target === '_blank') return;
                b.__rlyAuto = false;
                progress(b, null);
                // A post that answers with a download, or a navigation the
                // user stops, never leaves the page: don't sweep forever.
                setTimeout(function() { if (document.contains(b)) progress(b, false); }, 20000);
            });
            addEventListener('pageshow', function(e) {
                if (e.persisted) document.querySelectorAll('button.rly-progress').forEach(b => progress(b, false));
            });

            // ── Magnetic buttons ──
            // A page's main action (the primary button in its header or
            // toolbar, or anything with data-magnetic="0.35") leans toward
            // the cursor while it is over it, up to 6px, and springs back on
            // leave. Mouse and trackpad only; `translate` stacks with the
            // .btn:active press.
            const MAGNET = '[data-magnetic], .page-toolbar .btn-primary, .page-header .btn-primary';
            const fine = matchMedia('(hover: hover) and (pointer: fine)');
            let mag = null;  // { el, pull, tx, ty, cx, cy, raf }
            function magTick() {
                const m = mag;
                if (!m) return;
                m.cx += (m.tx - m.cx) * 0.28; m.cy += (m.ty - m.cy) * 0.28;
                m.el.style.translate = m.cx.toFixed(2) + 'px ' + m.cy.toFixed(2) + 'px';
                m.raf = Math.abs(m.tx - m.cx) > 0.05 || Math.abs(m.ty - m.cy) > 0.05 ? requestAnimationFrame(magTick) : 0;
            }
            function magRelease() {
                const m = mag;
                if (!m) return;
                mag = null;
                cancelAnimationFrame(m.raf);
                m.el.style.translate = '';
                m.el.animate([{ translate: m.cx + 'px ' + m.cy + 'px' }, { translate: '0 0' }],
                             { duration: 450, easing: SPRING });
            }
            // One document listener: it sees entering, moving and leaving
            // alike, with nothing to attach or clean up per button.
            document.addEventListener('pointermove', function(e) {
                if (e.pointerType !== 'mouse' || !fine.matches) return;
                const el = e.target.closest && e.target.closest(MAGNET);
                if (mag && mag.el !== el) magRelease();
                if (!el || el.disabled || reduced()) return;
                if (!mag) mag = { el: el, pull: parseFloat(el.getAttribute('data-magnetic')) || 0.3, tx: 0, ty: 0, cx: 0, cy: 0, raf: 0 };
                const r = el.getBoundingClientRect(), MAX = 6;
                const clamp = v => Math.max(-MAX, Math.min(MAX, v));
                mag.tx = clamp((e.clientX - r.left - r.width / 2 + mag.cx) * mag.pull);
                mag.ty = clamp((e.clientY - r.top - r.height / 2 + mag.cy) * mag.pull);
                if (!mag.raf) mag.raf = requestAnimationFrame(magTick);
            }, { passive: true });
            document.documentElement.addEventListener('pointerleave', magRelease);

            window.RoamlyMotion = { reduced: reduced, hold: hold, progress: progress };
        })();
