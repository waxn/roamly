/* The owner's activity page: loads one activity into RoamlyActivityView (activity-view.js) and
   adds everything that changes it: the editor with its versions, and delete. Loaded only by
   activity_detail.html; the public link must never include this file. */
(function () {
'use strict';

const ACTIVITY_ID = Number(document.getElementById('av').dataset.activity);
const { LABEL, esc, toDist, distUnit, fmtDuration } = window.RoamlyActivityView;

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
const ed = {
    open: false, cuts: [], span: [0, 0],
    el: id => document.getElementById(id),
};
const pad2 = n => String(n).padStart(2, '0');
function toLocalInput(ms) {
    const d = new Date(ms);
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}
function fromLocalInput(v) { const t = new Date(v).getTime(); return isNaN(t) ? null : t; }
function fmtClock(ms) { return new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }); }
function edWindow() {
    return [fromLocalInput(ed.el('ed-start').value), fromLocalInput(ed.el('ed-end').value)];
}
function openEditor() {
    if (!current) return;
    const a = current;
    ed.el('ed-title').value = a.title || '';
    ed.el('ed-kind').value = a.kind;
    ed.el('ed-notes').value = a.notes || '';
    const s = Date.parse(a.start), e = Date.parse(a.end);
    const rs = a.recorded_start ? Date.parse(a.recorded_start) : s;
    const re = a.recorded_end ? Date.parse(a.recorded_end) : e;
    // The sliders reach an hour past whichever is wider, the window or the recording.
    ed.span = [Math.min(s, rs) - 3600e3, Math.max(e, re) + 3600e3];
    ['ed-start-r', 'ed-end-r'].forEach(id => {
        const r = ed.el(id);
        r.min = 0; r.max = Math.round((ed.span[1] - ed.span[0]) / 1000); r.step = 1;
    });
    ed.el('ed-start').value = toLocalInput(s);
    ed.el('ed-end').value = toLocalInput(e);
    // What the inputs showed on open: a time the user did not move is not
    // sent, so the whole-second display cannot crop the stored instant.
    ed.shown = [ed.el('ed-start').value, ed.el('ed-end').value];
    ed.cuts = (a.cuts || []).map(c => [Date.parse(c.start), Date.parse(c.end)]);
    syncSliders();
    renderCuts();
    ed.el('av-edit').hidden = false;
    ed.el('av-view').hidden = true;
    ed.open = true;
    previewEdit();
    loadVersions();
    ed.el('ed-title').focus();
}
function closeEditor() {
    ed.el('av-edit').hidden = true;
    ed.el('av-view').hidden = false;
    ed.open = false;
    previewEdit();
}
function syncSliders() {
    const [s, e] = edWindow();
    if (s != null) ed.el('ed-start-r').value = Math.round((s - ed.span[0]) / 1000);
    if (e != null) ed.el('ed-end-r').value = Math.round((e - ed.span[0]) / 1000);
    drawBar();
}
function drawBar() {
    const bar = ed.el('ed-bar');
    const [s, e] = edWindow();
    const a = current || {};
    const total = ed.span[1] - ed.span[0];
    const pct = t => Math.max(0, Math.min(100, (t - ed.span[0]) / total * 100));
    const seg = (cls, x, y) => `<i class="${cls}" style="left:${pct(x)}%;width:${Math.max(0, pct(y) - pct(x))}%"></i>`;
    let html = '';
    if (a.recorded_start) html += seg('rec', Date.parse(a.recorded_start), Date.parse(a.recorded_end));
    if (s != null && e != null && e > s) html += seg('win', s, e);
    ed.cuts.forEach(([x, y]) => { html += seg('cut', x, y); });
    bar.innerHTML = html;
    const summary = ed.el('ed-summary');
    if (s == null || e == null || e <= s) { summary.textContent = 'The end must be after the start'; return; }
    let cut = 0;
    ed.cuts.forEach(([x, y]) => { cut += Math.max(0, Math.min(y, e) - Math.max(x, s)); });
    summary.textContent = `${fmtClock(s)} – ${fmtClock(e)} · ${fmtDuration(Math.round((e - s - cut) / 1000))}`;
}
function renderCuts() {
    const box = ed.el('ed-cuts');
    box.innerHTML = '';
    ed.cuts.forEach((c, i) => {
        const row = document.createElement('div');
        row.className = 'av-cut';
        const mk = (k) => {
            const inp = document.createElement('input');
            inp.type = 'datetime-local'; inp.step = 1; inp.className = 'form-control';
            inp.value = toLocalInput(c[k]);
            inp.setAttribute('aria-label', k ? 'Cut ends' : 'Cut starts');
            inp.addEventListener('change', () => {
                const t = fromLocalInput(inp.value);
                if (t != null) { ed.cuts[i][k] = t; drawBar(); previewEdit(); }
            });
            return inp;
        };
        const del = document.createElement('button');
        del.type = 'button'; del.className = 'av-btn'; del.textContent = 'Remove';
        del.title = 'Put this section back';
        del.addEventListener('click', () => { ed.cuts.splice(i, 1); renderCuts(); drawBar(); previewEdit(); });
        row.append(mk(0), mk(1), del);
        box.appendChild(row);
    });
}
ed.el('ed-add-cut').addEventListener('click', () => {
    const [s, e] = edWindow();
    if (s == null || e == null || e <= s) return;
    const mid = (s + e) / 2, half = Math.max(30e3, (e - s) * 0.05);
    ed.cuts.push([Math.round(mid - half), Math.round(mid + half)]);
    renderCuts(); drawBar(); previewEdit();
});
['start', 'end'].forEach(k => {
    ed.el(`ed-${k}-r`).addEventListener('input', ev => {
        ed.el(`ed-${k}`).value = toLocalInput(ed.span[0] + Number(ev.target.value) * 1000);
        drawBar(); previewEdit();
    });
    ed.el(`ed-${k}`).addEventListener('change', () => { syncSliders(); previewEdit(); });
});
async function saveEdit() {
    const [s, e] = edWindow();
    if (s == null || e == null || e <= s) {
        window.roamlyToast('The end must be after the start', { type: 'error' });
        return;
    }
    const body = {
        title: ed.el('ed-title').value.trim(),
        kind: ed.el('ed-kind').value,
        notes: ed.el('ed-notes').value,
        cuts: ed.cuts.filter(([x, y]) => y > x)
                     .map(([x, y]) => ({ start: new Date(x).toISOString(), end: new Date(y).toISOString() })),
    };
    if (ed.el('ed-start').value !== ed.shown[0]) body.start = new Date(s).toISOString();
    if (ed.el('ed-end').value !== ed.shown[1]) body.end = new Date(e).toISOString();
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
        const [s, e] = edWindow();
        const out = t => (s != null && t * 1000 < s) || (e != null && t * 1000 > e) ||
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

async function loadDetail() {
    try {
        const d = await window.roamlyFetch(`/api/activities/${ACTIVITY_ID}/`,
                                           { errorMessage: "Couldn't load this activity" });
        if (d.activity) { current = d.activity; view.renderActivity(d.activity); }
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
