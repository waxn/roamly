/* The owner's activity page: loads one activity into RoamlyActivityView (activity-view.js) and
   adds everything that changes it: the editor with its versions, and delete. Loaded only by
   activity_detail.html; the public link must never include this file. */
(function () {
'use strict';

const ACTIVITY_ID = Number(document.getElementById('av').dataset.activity);
const { LABEL, ICON, esc, toDist, distUnit, fmtDuration } = window.RoamlyActivityView;

let basemaps = [];
try { basemaps = JSON.parse(document.getElementById('roamly-basemaps').textContent) || []; } catch (e) { /* built-ins */ }
// The same basemap choice as the main map.
const view = window.RoamlyActivityView.create({ basemaps, storeKey: 'roamly_map_tile_style' });
let current = null;   // the activity as last loaded, for the editor

// The Activities list keeps a sessionStorage copy of itself (see
// activities.html). Drop it when this page changes what the list would show,
// so going back doesn't flash the old title or a deleted card.
function forgetActivityList() {
    try {
        for (let i = sessionStorage.length - 1; i >= 0; i--) {
            const k = sessionStorage.key(i);
            if (k && k.startsWith('roamly_act_list:')) sessionStorage.removeItem(k);
        }
    } catch (e) { /* storage unavailable — nothing cached either */ }
}

// Back goes *back* when we came from the list, so the browser restores its
// scroll position (and the list paints from its cache); a direct visit or a
// new tab still follows the link.
document.getElementById('av-back').addEventListener('click', e => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    let fromList = false;
    try {
        const ref = new URL(document.referrer);
        fromList = ref.origin === location.origin && ref.pathname === '/activities/';
    } catch (err) { /* no referrer */ }
    if (fromList && history.length > 1) {
        e.preventDefault();
        history.back();
    }
});

// ── Editor ───────────────────────────────────────────────────────────────
// Everything here is an overlay the server applies to data it never rewrites,
// so Save is always undoable from the version list.
const HOUR = 3600e3, MIN_WINDOW = 10e3, MAX_WINDOW = 48 * HOUR;   // the Android editor's limits
const KINDS = ['ride', 'run', 'walk', 'hike', 'row', 'other'];
const ed = {
    open: false, kind: 'other',
    win: [0, 0],     // start and end, exact epoch ms
    saved: [0, 0],   // what they were on open: an end the user did not move is not sent
    span: [0, 0],    // what the slider covers
    cuts: [],
    el: id => document.getElementById(id),
};
const pad2 = n => String(n).padStart(2, '0');
function toLocalInput(ms) {
    const d = new Date(ms);
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}
function fromLocalInput(v) { const t = new Date(v).getTime(); return isNaN(t) ? null : t; }
function fmtClock(ms, seconds) {
    return new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', ...(seconds ? { second: '2-digit' } : {}) });
}

/** A slider with two handles over a bar that shows what is kept. Two native range inputs, so
 *  each end keeps its own label, focus and arrow keys. `get()` returns {min, max, lo, hi} in ms. */
function twoEnded(box, { labels, get, set, bar }) {
    box.innerHTML = '<div class="bar" aria-hidden="true"></div>';
    const inputs = labels.map((label, k) => {
        const r = document.createElement('input');
        r.type = 'range'; r.min = 0; r.step = 1;
        r.setAttribute('aria-label', label);
        r.addEventListener('input', () => {
            const g = get();
            // The handle on top is the one last used, so two at the same spot can always be parted.
            inputs.forEach((x, i) => { x.style.zIndex = i === k ? 3 : 2; });
            const v = g.min + Number(r.value) * 1000;
            set(k === 0 ? v : g.lo, k === 1 ? v : g.hi, k);
            paint();
        });
        box.appendChild(r);
        return r;
    });
    function paint() {
        const g = get();
        [g.lo, g.hi].forEach((v, k) => {
            inputs[k].max = Math.max(1, Math.round((g.max - g.min) / 1000));
            inputs[k].value = Math.round((v - g.min) / 1000);
            inputs[k].setAttribute('aria-valuetext', fmtClock(v, true));
        });
        const pct = t => Math.max(0, Math.min(100, (t - g.min) / Math.max(1, g.max - g.min) * 100));
        box.firstChild.innerHTML = bar(g).map(([cls, a, b]) =>
            `<i class="${cls}" style="left:${pct(a)}%;width:${Math.max(0, pct(b) - pct(a))}%"></i>`).join('');
    }
    paint();
    return paint;
}

function setKind(kind) {
    ed.kind = kind;
    ed.el('ed-kinds').querySelectorAll('button').forEach(b => {
        const on = b.dataset.kind === kind;
        b.setAttribute('aria-checked', on ? 'true' : 'false');
        b.tabIndex = on ? 0 : -1;
    });
}
ed.el('ed-kinds').innerHTML = KINDS.map(k =>
    `<button type="button" class="av-kind" role="radio" data-kind="${k}">${window.RoamlyIcons ? window.RoamlyIcons.svg(ICON[k], 16) : ''}${k === 'other' ? 'Other' : LABEL[k]}</button>`).join('');
ed.el('ed-kinds').addEventListener('click', e => {
    const b = e.target.closest('button');
    if (b) setKind(b.dataset.kind);
});
ed.el('ed-kinds').addEventListener('keydown', e => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!step) return;
    e.preventDefault();
    setKind(KINDS[(KINDS.indexOf(ed.kind) + step + KINDS.length) % KINDS.length]);
    ed.el('ed-kinds').querySelector('[aria-checked="true"]').focus();
});

/** Move the window. Refused (and redrawn as it was) when it would be too short or too long. */
function setWindow(s, e) {
    if (e - s >= MIN_WINDOW && e - s <= MAX_WINDOW) {
        ed.win = [s, e];
        ed.span = [Math.min(ed.span[0], s), Math.max(ed.span[1], e)];
    }
    changed();
}
let paintWindow = () => {}, paintCuts = [];
/** Redraw everything that depends on the window or the cuts. */
function changed() {
    const [s, e] = ed.win;
    ed.el('ed-start').value = toLocalInput(s);
    ed.el('ed-end').value = toLocalInput(e);
    let cut = 0;
    ed.cuts.forEach(([x, y]) => { cut += Math.max(0, Math.min(y, e) - Math.max(x, s)); });
    ed.el('ed-summary').textContent = `${fmtClock(s)} – ${fmtClock(e)} · ${fmtDuration(Math.round((e - s - cut) / 1000))}`;
    paintWindow();
    paintCuts.forEach(f => f());
    previewEdit();
}
function openEditor() {
    if (!current) return;
    const a = current;
    ed.el('ed-title').value = a.title || '';
    ed.el('ed-title').placeholder = LABEL[a.kind] || LABEL.other;
    ed.el('ed-notes').value = a.notes || '';
    setKind(KINDS.includes(a.kind) ? a.kind : 'other');
    const s = Date.parse(a.start), e = Date.parse(a.end);
    ed.rec = a.recorded_start ? [Date.parse(a.recorded_start), Date.parse(a.recorded_end)] : [s, e];
    ed.win = [s, e]; ed.saved = [s, e];
    // The slider reaches an hour past whichever is wider, the window or the recording.
    ed.span = [Math.min(s, ed.rec[0]) - HOUR, Math.max(e, ed.rec[1]) + HOUR];
    ed.cuts = (a.cuts || []).map(c => [Date.parse(c.start), Date.parse(c.end)]);
    ed.open = true;
    paintWindow = twoEnded(ed.el('ed-range'), {
        labels: ['Start', 'End'],
        get: () => ({ min: ed.span[0], max: ed.span[1], lo: ed.win[0], hi: ed.win[1] }),
        set: (lo, hi) => setWindow(lo, hi),
        bar: () => [['rec', ...ed.rec], ['win', ...ed.win], ...ed.cuts.map(c => ['cut', ...c])],
    });
    renderCuts();
    ed.el('av-edit').hidden = false;
    ed.el('av-view').hidden = true;
    ed.el('av-scroll').scrollTop = 0;
    loadVersions();
    ed.el('ed-title').focus({ preventScroll: true });
}
function closeEditor() {
    ed.el('av-edit').hidden = true;
    ed.el('av-view').hidden = false;
    ed.open = false;
    previewEdit();
    ed.el('av-edit-btn').focus({ preventScroll: true });
}
['start', 'end'].forEach((name, k) => ed.el('ed-' + name).addEventListener('change', ev => {
    const t = fromLocalInput(ev.target.value);
    if (t == null) { changed(); return; }
    setWindow(k === 0 ? t : ed.win[0], k === 1 ? t : ed.win[1]);
    if (ed.win[k] !== t) window.roamlyToast('The end must be after the start, and at most 48 hours later', { type: 'error' });
}));
ed.el('av-edit').querySelectorAll('[data-nudge]').forEach(b => b.addEventListener('click', () => {
    const k = Number(b.dataset.nudge), by = Number(b.dataset.by);
    setWindow(ed.win[0] + (k === 0 ? by : 0), ed.win[1] + (k === 1 ? by : 0));
}));

function renderCuts() {
    const box = ed.el('ed-cuts');
    box.innerHTML = '';
    paintCuts = [];
    ed.cuts.forEach((c, i) => {
        const row = document.createElement('div');
        row.className = 'av-cut';
        row.innerHTML = `<div class="av-cut-head"><span></span><button type="button" class="av-btn" title="Put this section back">Put back</button></div>
            <div class="av-range av-range--cut"></div>
            <details><summary>Exact times</summary>
            <input type="datetime-local" step="1" class="form-control" aria-label="Cut starts">
            <input type="datetime-local" step="1" class="form-control" aria-label="Cut ends"></details>`;
        row.querySelector('button').addEventListener('click', () => { ed.cuts.splice(i, 1); renderCuts(); });
        const exact = row.querySelectorAll('details input');
        exact.forEach((inp, k) => inp.addEventListener('change', () => {
            const t = fromLocalInput(inp.value), next = [...ed.cuts[i]];
            if (t != null) next[k] = t;
            if (next[1] > next[0]) ed.cuts[i] = next;
            else window.roamlyToast('The section must end after it starts', { type: 'error' });
            changed();
        }));
        const paint = twoEnded(row.querySelector('.av-range'), {
            labels: ['Cut starts', 'Cut ends'],
            get: () => ({ min: ed.win[0], max: ed.win[1], lo: ed.cuts[i][0], hi: ed.cuts[i][1] }),
            set: (lo, hi) => { if (hi - lo >= 1000) ed.cuts[i] = [lo, hi]; changed(); },
            bar: () => [['win', ...ed.win], ['cut', ...ed.cuts[i]]],
        });
        paintCuts.push(() => {
            const cut = ed.cuts[i];
            paint();
            row.querySelector('.av-cut-head span').textContent = `${fmtClock(cut[0], true)} – ${fmtClock(cut[1], true)}`;
            exact.forEach((inp, k) => { inp.value = toLocalInput(cut[k]); });
        });
        box.appendChild(row);
    });
    changed();
}
ed.el('ed-add-cut').addEventListener('click', () => {
    const [s, e] = ed.win, mid = (s + e) / 2, half = Math.max(30e3, (e - s) / 20);
    ed.cuts.push([Math.round(mid - half), Math.round(mid + half)]);
    renderCuts();
});
async function saveEdit() {
    const [s, e] = ed.win;
    const body = {
        title: ed.el('ed-title').value.trim(),
        kind: ed.kind,
        notes: ed.el('ed-notes').value,
        cuts: ed.cuts.map(([x, y]) => ({ start: new Date(x).toISOString(), end: new Date(y).toISOString() })),
    };
    if (s !== ed.saved[0]) body.start = new Date(s).toISOString();
    if (e !== ed.saved[1]) body.end = new Date(e).toISOString();
    try {
        const d = await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/update/`, {
            method: 'POST', json: body, toast: false, busy: ed.el('ed-save'),
        });
        forgetActivityList();
        closeEditor();
        window.roamlyToast(d.changed ? 'Saved, figures recomputed' : 'Nothing changed', { type: 'success' });
        if (d.changed) reloadAll();
    } catch (err) {
        window.roamlyToast(err.message || 'Could not save', { type: 'error' });
    }
}
async function loadVersions() {
    const wrap = ed.el('ed-versions-wrap'), list = ed.el('ed-versions');
    try {
        const d = await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/versions/`, { toast: false });
        list.innerHTML = '';
        (d.versions || []).forEach(v => {
            const li = document.createElement('li');
            const when = new Date(v.created_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
            const what = [v.title || LABEL[v.kind] || 'Activity',
                          v.distance_km != null ? toDist(v.distance_km).toFixed(2) + ' ' + distUnit() : null,
                          v.elapsed_seconds ? fmtDuration(v.elapsed_seconds) : null].filter(Boolean).join(' · ');
            li.innerHTML = `<div><div>${esc(what)}</div><div class="meta">v${esc(String(v.number))} · saved ${esc(when)}` +
                `${v.reason === 'restore' ? ' before a restore' : ''}</div></div>`;
            const btn = document.createElement('button');
            btn.type = 'button'; btn.className = 'av-btn'; btn.textContent = 'Restore';
            btn.addEventListener('click', () => restoreVersion(v));
            li.appendChild(btn);
            list.appendChild(li);
        });
        wrap.hidden = !(d.versions || []).length;
    } catch (e) { wrap.hidden = true; }
}
async function restoreVersion(v) {
    const ok = await window.roamlyConfirm(
        `Put version ${v.number} back? What you have now is kept as a version too.`,
        { title: 'Restore version', confirmText: 'Restore' });
    if (!ok) return;
    try {
        await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/versions/${v.id}/restore/`, {
            method: 'POST', json: {}, toast: false,
        });
        forgetActivityList();
        closeEditor();
        window.roamlyToast('Version restored', { type: 'success' });
        reloadAll();
    } catch (err) {
        window.roamlyToast(err.message || 'Could not restore', { type: 'error' });
    }
}
/** While editing, grey out the parts of the drawn line the edit would drop. */
function previewEdit() {
    const lastTrack = view.track;
    if (!lastTrack) return;
    const feats = [];
    if (ed.open) {
        const [s, e] = ed.win;
        const out = t => t * 1000 < s || t * 1000 > e ||
                         ed.cuts.some(([x, y]) => t * 1000 >= x && t * 1000 <= y);
        (lastTrack.segments || []).forEach((seg, si) => {
            const ts = (lastTrack.times || [])[si] || [];
            let from = null;   // whole stretches, for the same reason as the route itself
            for (let i = 1; i < seg.length; i++) {
                const gone = ts[i] != null && (out(ts[i - 1]) || out(ts[i]));
                if (gone && from === null) from = i - 1;
                if (!gone && from !== null) { feats.push(view.lineFeature(seg.slice(from, i))); from = null; }
            }
            if (from !== null) feats.push(view.lineFeature(seg.slice(from)));
        });
    }
    view.setOverlay(feats);
}
ed.el('ed-save').addEventListener('click', saveEdit);
ed.el('ed-cancel').addEventListener('click', closeEditor);
async function remove() {
    const ok = await window.roamlyConfirm(
        'Delete this activity? Its recorded track is removed; the copy in your location ' +
        'history stays.',
        { title: 'Delete activity', danger: true, confirmText: 'Delete' });
    if (!ok) return;
    try {
        await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/delete/`, {
            method: 'POST', toast: false,
        });
        forgetActivityList();
        window.location.href = '/activities/';
    } catch (e) {
        window.roamlyToast(e.message || 'Could not delete', { type: 'error' });
    }
}

document.getElementById('av-edit-btn').addEventListener('click', () => ed.open ? closeEditor() : openEditor());
document.getElementById('av-delete').addEventListener('click', remove);

// ── Photos ──
const photoInput = document.getElementById('av-photo-input'), photoAdd = document.getElementById('av-photo-add');
photoAdd.addEventListener('click', () => photoInput.click());
photoInput.addEventListener('change', async () => {
    const files = [...photoInput.files];
    photoInput.value = '';
    if (!files.length) return;
    // One request each: a proxy's body limit then applies to a photo, not to the batch.
    let added = 0, problem = '';
    photoAdd.disabled = true;
    for (const f of files) {
        photoAdd.textContent = files.length > 1 ? `Adding ${added + 1} of ${files.length}…` : 'Adding…';
        const body = new FormData();
        body.append('photos', f);
        try {
            await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/photos/`, { method: 'POST', body, toast: false });
            added++;
        } catch (e) { problem = problem || `${f.name}: ${e.message || 'could not be added'}`; }
    }
    photoAdd.disabled = false;
    photoAdd.textContent = 'Add photos';
    if (problem) window.roamlyToast(problem, { type: 'error' });
    else window.roamlyToast(added === 1 ? 'Photo added' : `${added} photos added`, { type: 'success' });
    if (added) loadDetail();
});
document.getElementById('av-light-remove').addEventListener('click', async () => {
    const p = view.photo;
    // The browser's top layer would cover the confirm dialog.
    view.closePhoto();
    if (!await window.roamlyConfirm('Remove this photo from the activity? It is deleted.',
        { title: 'Remove photo', danger: true, confirmText: 'Remove' })) return;
    try {
        await window.roamlyFetch(`/api/activities/photos/${p.id}/delete/`, { method: 'POST', toast: false });
        loadDetail();
    } catch (e) { window.roamlyToast(e.message || 'Could not remove the photo', { type: 'error' }); }
});
const capText = document.getElementById('av-light-cap'), capBtn = document.getElementById('av-light-edit');
capBtn.addEventListener('click', () => {
    if (capText.querySelector('input')) { capText.querySelector('form').requestSubmit(); return; }
    const p = view.photo, form = document.createElement('form'), input = document.createElement('input');
    input.className = 'form-control'; input.maxLength = 300; input.value = p.caption || '';
    input.setAttribute('aria-label', 'Caption');
    form.appendChild(input);
    capText.textContent = ''; capText.appendChild(form); capBtn.textContent = 'Save'; input.focus();
    input.addEventListener('keydown', e => e.stopPropagation());   // arrow keys move in the text, not between photos
    form.addEventListener('submit', async e => {
        e.preventDefault();
        try {
            await window.roamlyFetch(`/api/activities/photos/${p.id}/update/`, { method: 'POST', json: { caption: input.value }, toast: false });
            await loadDetail();
        } catch (err) { view.closePhoto(); window.roamlyToast(err.message || 'Could not save the caption', { type: 'error' }); }
    });
});
// Any redraw of the caption (saved, next photo, closed) ends the edit.
new MutationObserver(() => { if (!capText.querySelector('input')) capBtn.textContent = 'Caption'; }).observe(capText, { childList: true });

// ── Public link ──
const $id = id => document.getElementById(id), shareDlg = $id('av-share');
function showShare(s) {
    $id('av-share-link').hidden = $id('av-share-off').hidden = !s;
    $id('av-share-make').hidden = !!s;
    $id('av-share-url').value = s ? s.url : '';
    $id('av-share-btn').textContent = s ? 'Shared' : 'Share';
    $id('av-share-state').textContent = !s ? ''
        : s.expires_at ? `Works until ${new Date(s.expires_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}.`
        : 'Works until you turn it off.';
    // A menu can't say "7 days" of a link made some days ago: show the date it has.
    const sel = $id('av-share-days'), old = sel.querySelector('[data-now]');
    if (old) old.remove();
    if (s && s.expires_at) {
        const o = new Option(`until ${new Date(s.expires_at).toLocaleDateString([], { dateStyle: 'medium' })}`, 'now', true, true);
        o.dataset.now = '1'; o.disabled = true;
        sel.prepend(o);
    } else sel.value = '';
}
async function shareCall(path, json) {
    try {
        const d = await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/share/${path}`,
            json === undefined ? { toast: false } : { method: 'POST', json, toast: false });
        showShare(d.share);
        return true;
    } catch (e) { $id('av-share-state').textContent = e.message || 'That did not work. Try again.'; return false; }
}
const shareDays = () => ({ expires_in_days: Number($id('av-share-days').value) || null });
$id('av-share-btn').addEventListener('click', () => shareDlg.showModal());
$id('av-share-close').addEventListener('click', () => shareDlg.close());
$id('av-share-make').addEventListener('click', () => shareCall('', shareDays()));
$id('av-share-days').addEventListener('change', () => { if (!$id('av-share-link').hidden) shareCall('', shareDays()); });
$id('av-share-off').addEventListener('click', async () => {
    if (await shareCall('revoke/', {})) $id('av-share-state').textContent = 'The link no longer works. A new one will be different.';
});
$id('av-share-copy').addEventListener('click', async () => {
    const input = $id('av-share-url');
    try { await navigator.clipboard.writeText(input.value); } catch (e) { input.select(); document.execCommand('copy'); }
    $id('av-share-copy').textContent = 'Copied';
    setTimeout(() => { $id('av-share-copy').textContent = 'Copy'; }, 1500);
});
shareCall('');

async function loadDetail() {
    try {
        const d = await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/`,
                                           { errorMessage: "Couldn't load this activity" });
        if (d.activity) { current = d.activity; view.renderActivity(d.activity); view.renderPhotos(d.activity.photos); }
    } catch (e) { /* roamlyFetch has already toasted */ }
}
async function loadTrack() {
    try {
        view.renderTrack(await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/track/`,
                                                  { errorMessage: "Couldn't load the track" }));
    } catch (e) { /* roamlyFetch has already toasted */ }
}
function reloadAll() { loadDetail(); loadTrack(); }
reloadAll();
})();
