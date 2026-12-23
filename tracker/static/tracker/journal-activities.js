/* The day's recorded activities on Journals, in every layout. Markup:
   _journal_activities.html. window.RoamlyJournalActivities = { render(list), line(list) } */
window.RoamlyJournalActivities = (function () {
    'use strict';
    const LABEL = { ride: 'Ride', run: 'Run', walk: 'Walk', hike: 'Hike', row: 'Row', other: 'Activity' };
    const ICON = { ride: 'bike', run: 'run', walk: 'walk', hike: 'hike', row: 'row', other: 'pin' };
    const NS = 'http://www.w3.org/2000/svg';

    function distance(km) {
        let mph = false;
        try { mph = localStorage.getItem('roamly_speed_unit') === 'mph'; } catch (e) { /* km */ }
        return `${(mph ? km * 0.621371 : km).toFixed(1)} ${mph ? 'mi' : 'km'}`;
    }
    function duration(s) {
        const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
        return h ? `${h}h ${m}m` : m ? `${m}m` : `${Math.max(1, Math.round(s))}s`;
    }
    function decode(str) {
        const out = [];
        let i = 0, la = 0, lo = 0;
        const next = () => {
            let shift = 0, v = 0, b;
            do { b = str.charCodeAt(i++) - 63; v |= (b & 31) << shift; shift += 5; } while (b >= 32);
            return v & 1 ? ~(v >> 1) : v >> 1;
        };
        while (i < str.length) { la += next(); lo += next(); out.push([la / 1e5, lo / 1e5]); }
        return out;
    }
    /** The route alone, fitted into a square: no tiles, so a day costs no requests. */
    function sketch(thumb) {
        const segs = (thumb || []).map(decode).filter(s => s.length > 1), all = segs.flat();
        if (!all.length) return null;
        const las = all.map(p => p[0]), los = all.map(p => p[1]);
        const top = Math.max(...las), left = Math.min(...los), k = Math.cos((top + Math.min(...las)) / 2 * Math.PI / 180);
        const w = Math.max((Math.max(...los) - left) * k, 1e-5), h = Math.max(top - Math.min(...las), 1e-5), z = 80 / Math.max(w, h);
        const svg = document.createElementNS(NS, 'svg');
        svg.setAttribute('viewBox', '0 0 100 100');
        svg.setAttribute('aria-hidden', 'true');
        segs.forEach(s => {
            const l = document.createElementNS(NS, 'polyline');
            l.setAttribute('points', s.map(([la, lo]) =>
                `${(50 + ((lo - left) * k - w / 2) * z).toFixed(1)},${(50 + (top - la - h / 2) * z).toFixed(1)}`).join(' '));
            svg.appendChild(l);
        });
        return svg;
    }
    function el(tag, cls, text) {
        const n = document.createElement(tag);
        n.className = cls;
        if (text != null) n.textContent = text;
        return n;
    }

    /** Show a day's activities; an empty or missing list hides the block. */
    function render(list) {
        const box = document.getElementById('j-acts'), row = document.getElementById('j-acts-list');
        if (!box) return;
        row.textContent = '';
        (list || []).forEach(a => {
            const card = el('a', 'j-act');
            card.href = `/activities/${a.id}/`;
            const pic = el('span', 'j-act-pic'), route = sketch(a.thumb);
            if (route) pic.appendChild(route);
            else if (window.RoamlyIcons) pic.innerHTML = window.RoamlyIcons.svg(ICON[a.kind] || ICON.other, 22);
            const body = el('span', 'j-act-body');
            const at = new Date(a.start).toLocaleTimeString([], { timeStyle: 'short' });
            body.appendChild(el('span', 'j-act-name', a.title || LABEL[a.kind] || LABEL.other));
            body.appendChild(el('span', 'j-act-when', a.title ? `${LABEL[a.kind] || LABEL.other} at ${at}` : at));
            body.appendChild(el('span', 'j-act-fig', a.computed_at == null ? 'Waiting for points'
                : `${distance(a.distance_km || 0)} · ${duration(a.moving_seconds || 0)}`));
            card.append(pic, body);
            row.appendChild(card);
        });
        box.hidden = !row.children.length;
    }
    /** One short line for an entry in the feed: "Ride 24.1 km, Walk 2.0 km". */
    function line(list) {
        return (list || []).map(a => (LABEL[a.kind] || LABEL.other) + (a.distance_km ? ' ' + distance(a.distance_km) : '')).join(', ');
    }
    return { render, line };
})();
