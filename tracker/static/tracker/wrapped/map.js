/* Roamly Wrapped: the travel map.

   Flies along the year's trips (payload `journey`, tracker/wrapped_journey.py):
   a vehicle follows each leg, the line grows behind it, towns and photos pop up
   where they happened, and it ends on the whole year at once.

   Everything on screen is a function of one clock, `now` (ms into the
   timeline), so pausing, skipping and replaying need no state of their own.
   Only the camera is smoothed over time.

   const m = WrappedMap(el, {journey, photos, basemap, unit, calm, world});
   m.load(src) -> Promise   loads MapLibre and the style; rejects without WebGL
   m.start(); m.step(dt) -> progress 0..1; m.next()/m.prev() -> false at the ends */
window.WrappedMap = function (root, opts) {
    'use strict';
    const J = opts.journey, calm = opts.calm;
    const R = Math.PI / 180;
    const LINE = '#ff6a2b', HOT = '#fff3dc', PAST = '#ffc52e';

    const el = (tag, cls, html) => { const n = document.createElement(tag); if (cls) n.className = cls; if (html != null) n.innerHTML = html; return n; };
    const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
    const ease = (t) => (t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2);
    const num = (n) => Math.round(n).toLocaleString();

    /* ── Geometry (longitudes kept continuous, x/y in web mercator 0..1) ─── */
    const mx = (lon) => (lon + 180) / 360;
    const my = (lat) => 0.5 - Math.log(Math.tan(Math.PI / 4 + clamp(lat, -84, 84) * R / 2)) / (2 * Math.PI);
    const near = (lon, ref) => { while (lon - ref > 180) lon -= 360; while (lon - ref < -180) lon += 360; return lon; };
    function arc(a, b, n) {
        const p1 = [a[1] * R, a[0] * R], p2 = [b[1] * R, b[0] * R];
        const d = 2 * Math.asin(Math.sqrt(Math.sin((p2[0] - p1[0]) / 2) ** 2 + Math.cos(p1[0]) * Math.cos(p2[0]) * Math.sin((p2[1] - p1[1]) / 2) ** 2));
        if (d < 1e-6) return [a, b];
        const out = [];
        for (let i = 0; i <= n; i++) {
            const t = i / n, A = Math.sin((1 - t) * d) / Math.sin(d), B = Math.sin(t * d) / Math.sin(d);
            const x = A * Math.cos(p1[0]) * Math.cos(p1[1]) + B * Math.cos(p2[0]) * Math.cos(p2[1]);
            const y = A * Math.cos(p1[0]) * Math.sin(p1[1]) + B * Math.cos(p2[0]) * Math.sin(p2[1]);
            const z = A * Math.sin(p1[0]) + B * Math.sin(p2[0]);
            out.push([Math.atan2(y, x) / R, Math.atan2(z, Math.hypot(x, y)) / R]);
        }
        return out;
    }
    function measure(coords) {
        const at = [0];
        for (let i = 1; i < coords.length; i++) {
            at.push(at[i - 1] + Math.hypot(mx(coords[i][0]) - mx(coords[i - 1][0]), my(coords[i][1]) - my(coords[i - 1][1])));
        }
        return at;
    }
    function along(leg, f) {
        const want = clamp(f, 0, 1) * leg.len;
        let lo = 0, hi = leg.at.length - 1;
        while (hi - lo > 1) { const m = (lo + hi) >> 1; if (leg.at[m] <= want) lo = m; else hi = m; }
        const a = leg.coords[lo], b = leg.coords[hi], s = (leg.at[hi] - leg.at[lo]) || 1, t = (want - leg.at[lo]) / s;
        return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
    }
    function bearing(leg, f) {
        // Over a short stretch, not one vertex: a recorded track wiggles.
        const a = along(leg, f - 0.02), b = along(leg, f + 0.03);
        return Math.atan2(mx(b[0]) - mx(a[0]), my(a[1]) - my(b[1])) / R;
    }

    /* ── The timeline ─────────────────────────────────────────────────────── */
    // Segments: {kind: 'cut'|'go'|'stop'|'end', t0, dur, trip, leg?, from?}
    const legs = [], segs = [], chapters = [];
    let total = 0;
    const share = clamp(56000 / J.trips.length, 7500, 13000);   // ms of travel per trip
    const photosOf = J.trips.map((_, i) => (opts.photos || []).filter((p) => p.trip === i && p.lat != null));

    J.trips.forEach((trip, ti) => {
        const mine = [];
        let ref = J.home.lon;
        trip.legs.forEach((l) => {
            let c = l.c.map((p) => p.slice());
            if (l.m === 'plane' && c.length === 2) c = arc(c[0], c[1], 90);
            c = c.map((p) => { ref = near(p[0], ref); return [ref, p[1]]; });
            const at = measure(c), len = at[at.length - 1];
            if (len <= 0) return;
            const xs = c.map((p) => mx(p[0])), ys = c.map((p) => my(p[1]));
            const leg = { m: l.m, coords: c, at, len, km: l.km, t: l.t, stop: l.stop, trip: ti, n: legs.length + mine.length,
                box: [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)] };
            mine.push(leg);
        });
        if (!mine.length) return;
        // A long road trip can have many short hops; the trip still fits in its share of time.
        const last = mine.map((l) => !!l.stop).lastIndexOf(true);
        const raw = mine.map((l, i) => {
            const base = l.m === 'plane' ? 2600 + 700 * Math.log10(1 + l.km / 400) * 2 : 1500 + 800 * Math.log10(1 + l.km / 25);
            return clamp(base, 1500, 5200) * (last >= 0 && i > last ? 0.6 : 1);
        });
        const k = Math.min(1, share / raw.reduce((a, b) => a + b, 0));
        chapters.push({ trip: ti, t0: total, first: legs.length });
        segs.push({ kind: 'cut', trip: ti, t0: total, dur: 1500, leg: mine[0] });
        total += 1500;
        // Each photo belongs to the stop nearest where it was taken; on a second
        // visit to the same place, to the one it was taken during.
        const pics = mine.map(() => []);
        const until = (i) => (i + 1 < mine.length ? mine[i + 1].t[0] : trip.end);
        photosOf[ti].forEach((p) => {
            const off = mine.map((l) => { const e = l.coords[l.coords.length - 1]; return Math.hypot((near(p.lon, e[0]) - e[0]) * Math.cos(p.lat * R), p.lat - e[1]); });
            const best = Math.min(...off), close = off.map((o, i) => i).filter((i) => off[i] <= best + 0.1);
            const i = close.find((k) => p.at <= until(k));
            pics[i == null ? close[close.length - 1] : i].push(p);
        });
        const seen = new Set();
        let shown = 0;
        mine.forEach((leg, i) => {
            legs.push(leg);
            segs.push({ kind: 'go', trip: ti, leg, t0: total, dur: raw[i] * k });
            total += raw[i] * k;
            const fresh = leg.stop && leg.stop.name && !seen.has(leg.stop.name);
            if (leg.stop) seen.add(leg.stop.name);
            const here = pics[i].slice(0, Math.min(2, 6 - shown));
            shown += here.length;
            if (fresh || here.length) {
                const dur = 650 + here.length * 1500;
                segs.push({ kind: 'stop', trip: ti, leg, t0: total, dur, name: fresh ? leg.stop.name : '', pics: here });
                total += dur;
            }
        });
    });
    segs.push({ kind: 'end', t0: total, dur: 5200, trip: J.trips.length - 1, leg: legs[legs.length - 1] });
    total += 5200;
    const kmBefore = [];
    legs.reduce((sum, l) => { kmBefore.push(sum); return sum + l.km; }, 0);
    const kmAll = legs.reduce((s, l) => s + l.km, 0);
    const toUnit = opts.unit === 'mi' ? 0.621371 : 1;

    /* ── DOM ──────────────────────────────────────────────────────────────── */
    root.classList.add('wr-map');
    const stars = el('canvas', 'stars'), gl = el('div', 'gl'), shade = el('div', 'shade');
    const hud = el('div', 'wr-hud', '<div class="wr-hud-row"><div class="cap" aria-live="polite"></div><div class="wr-odo"><b></b><span></span></div></div><div class="wr-year" aria-hidden="true"></div>');
    root.append(stars, gl, shade, hud);
    const cap = hud.querySelector('.cap'), odo = hud.querySelector('.wr-odo b'), day = hud.querySelector('.wr-odo span'), yearBar = hud.querySelector('.wr-year');
    const Y0 = +new Date(+opts.year, 0, 1), Y1 = +new Date(+opts.year + 1, 0, 1);
    const inYear = (ep) => clamp((ep * 1000 - Y0) / (Y1 - Y0), 0, 1) * 100;
    for (let m = 0; m < 12; m++) yearBar.append(el('span', '', new Date(2021, m, 1).toLocaleDateString(undefined, { month: 'short' })));
    J.trips.forEach((t) => { const i = el('i'); i.style.left = inYear(t.start) + '%'; i.style.width = Math.max(0.6, inYear(t.end) - inYear(t.start)) + '%'; yearBar.append(i); });
    const head = el('i', 'head'); yearBar.append(head);

    function paintStars() {
        const w = root.clientWidth, h = root.clientHeight, d = Math.min(2, devicePixelRatio || 1);
        stars.width = w * d; stars.height = h * d;
        const c = stars.getContext('2d'); c.scale(d, d);
        let s = 7; const rnd = () => (s = (s * 16807) % 2147483647) / 2147483647;
        for (let i = 0; i < w * h / 5200; i++) { c.globalAlpha = 0.15 + rnd() * 0.65; c.fillStyle = '#fff'; c.beginPath(); c.arc(rnd() * w, rnd() * h, 0.4 + rnd() * 0.9, 0, 7); c.fill(); }
    }

    // Seen from above, nose up; the marker turns them along the line.
    const RIDES = {
        plane: '<svg viewBox="0 0 48 48"><path d="M24 2c2.200 0 3.400 3 3.400 7v9.500L45 29v4.500l-17.600-5.300-.7 10.300 5.300 4V46L24 43.800 16 46v-3.500l5.300-4-.7-10.300L3 33.500V29l17.600-10.500V9c0-4 1.200-7 3.400-7z" fill="#fff"/></svg>',
        car: '<svg viewBox="0 0 48 48"><rect x="14" y="5" width="20" height="38" rx="7" fill="#ff6a2b" stroke="#fff" stroke-width="2.500"/><path d="M17 17c4-2.500 10-2.500 14 0l-1.500 6h-11zM18.500 34h11l1.500 4.500c-4 1.500-10 1.500-14 0z" fill="#12204a"/></svg>',
        boat: '<svg viewBox="0 0 48 48"><path d="M24 3c7 7 10 15 10 24 0 7-1 12-3 17H17c-2-5-3-10-3-17 0-9 3-17 10-24z" fill="#fff"/><rect x="19" y="20" width="10" height="15" rx="2" fill="#ff6a2b"/></svg>',
        bike: '<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="5.500" cy="16.500" r="3.500"/><circle cx="18.500" cy="16.500" r="3.500"/><path d="M5.500 16.500 9 9h6l3.500 7.500M9 9l3.500 7.500L15 9M14.500 6H17M7.500 9h3"/></svg>',
        walk: '<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.200" stroke-linecap="round" stroke-linejoin="round"><circle cx="13" cy="4" r="1.700" fill="#fff"/><path d="M12.500 8 11 14l3 3 1 5M11 14l-3 8M12.500 8 8.500 10.500V14M12.500 8l2.500 3.500 3 1"/></svg>',
    };

    let map = null, ride = null, rideKind = '', ready = false, now = 0, lastT = 0;
    let cam = null, aim = null, legShown = -1, capShown = '', placeMarks = [], snaps = [], firstFrame = true;

    /* ── MapLibre ─────────────────────────────────────────────────────────── */
    const fc = (features) => ({ type: 'FeatureCollection', features });
    const lineOf = (l) => ({ type: 'Feature', properties: { n: l.n, trip: l.trip, air: l.m === 'plane' ? 1 : 0 }, geometry: { type: 'LineString', coordinates: l.coords } });

    function dress() {
        // Runs on every style load: the globe, a night-ish basemap and our own layers.
        const sat = opts.basemap && opts.basemap.id === 'Satellite';
        map.setProjection({ type: 'globe' });
        const layers = map.getStyle().layers || [];
        const bottom = layers.length ? layers[0].id : undefined;
        map.addSource('wr-land', { type: 'geojson', data: opts.world });
        if (!layers.some((l) => l.type === 'background')) map.addLayer({ id: 'wr-sea', type: 'background', paint: { 'background-color': sat ? '#0a1a2c' : '#0b1d44' } }, bottom);
        map.addLayer({ id: 'wr-ground', type: 'fill', source: 'wr-land', paint: { 'fill-color': sat ? '#1d2c1c' : '#24386b' } }, bottom);
        layers.forEach((l) => { if (l.type === 'raster') { if (sat) map.setPaintProperty(l.id, 'raster-saturation', 0.15); map.setPaintProperty(l.id, 'raster-fade-duration', 200); } });
        map.addSource('wr-foot', { type: 'geojson', data: fc(J.footprint.map((p) => ({ type: 'Feature', properties: {}, geometry: { type: 'Point', coordinates: p } }))) });
        map.addLayer({ id: 'wr-foot', type: 'circle', source: 'wr-foot', paint: { 'circle-color': PAST, 'circle-opacity': 0, 'circle-opacity-transition': { duration: 1200 }, 'circle-radius': ['interpolate', ['linear'], ['zoom'], 1, 1.2, 8, 3], 'circle-blur': 0.4 } });
        map.addSource('wr-done', { type: 'geojson', data: fc(legs.map(lineOf)) });
        map.addSource('wr-live', { type: 'geojson', lineMetrics: true, data: fc([]) });
        const w = (a, b) => ['interpolate', ['linear'], ['zoom'], 1, a, 9, b];
        const round = { 'line-cap': 'round', 'line-join': 'round' };
        map.addLayer({ id: 'wr-done-case', type: 'line', source: 'wr-done', layout: round, filter: ['<', ['get', 'n'], 0], paint: { 'line-color': '#050a1c', 'line-opacity': 0.45, 'line-width': w(4, 9) } });
        map.addLayer({ id: 'wr-done', type: 'line', source: 'wr-done', layout: round, filter: ['<', ['get', 'n'], 0], paint: { 'line-color': PAST, 'line-width': w(2.6, 5) } });
        map.addLayer({ id: 'wr-glow', type: 'line', source: 'wr-live', layout: round, paint: { 'line-width': w(14, 30), 'line-blur': w(12, 24), 'line-gradient': gradient(0, true) } });
        map.addLayer({ id: 'wr-live', type: 'line', source: 'wr-live', layout: round, paint: { 'line-width': w(3.5, 7), 'line-gradient': gradient(0) } });
        legShown = -1; firstFrame = true;
        ready = true;
        root.classList.add('ready');
        draw(0);
    }
    // The line up to the head and nothing after it, hot at the tip like a comet.
    function gradient(p, glow) {
        const a = clamp(p, 0.002, 0.996), tail = Math.max(0.0005, a - 0.22);
        const c = glow ? 'rgba(255,106,43,0.10)' : LINE, tip = glow ? 'rgba(255,150,70,0.75)' : HOT;
        return ['interpolate', ['linear'], ['line-progress'], 0, c, tail, c, a, tip, a + 0.003, 'rgba(255,106,43,0)'];
    }

    function load(src) {
        return new Promise((resolve, reject) => {
            const go = () => {
                try {
                    paintStars();
                    map = new maplibregl.Map({
                        container: gl, style: opts.basemap ? opts.basemap.style : { version: 8, sources: {}, layers: [] }, center: [J.home.lon, J.home.lat], zoom: 1.6,
                        interactive: false, attributionControl: false, fadeDuration: 0, maxPitch: 70,
                    });
                } catch (e) { reject(e); return; }
                map.addControl(new maplibregl.AttributionControl({ compact: false }), 'top-right');
                map.on('style.load', () => { try { dress(); resolve(); } catch (e) { reject(e); } });
                map.on('error', () => {});   // a missing tile leaves our own land colour showing
            };
            if (window.maplibregl) { go(); return; }
            const s = el('script'); s.src = src; s.onload = go; s.onerror = () => reject(new Error('MapLibre did not load'));
            document.head.append(s);
        });
    }

    /* ── Drawing one moment ───────────────────────────────────────────────── */
    function segAt(t) {
        let lo = 0, hi = segs.length - 1;
        while (lo < hi) { const m = (lo + hi + 1) >> 1; if (segs[m].t0 <= t) lo = m; else hi = m - 1; }
        return segs[lo];
    }
    function zoomFor(box, fill) {
        const w = root.clientWidth, h = root.clientHeight * 0.62;
        const zx = Math.log2(w * fill / (512 * Math.max(box[2] - box[0], 1e-6))), zy = Math.log2(h * fill / (512 * Math.max(box[3] - box[1], 1e-6)));
        return Math.min(zx, zy);
    }
    function setRide(kind, pos, deg, show) {
        if (kind !== rideKind || !ride) {
            if (ride) ride.remove();
            const flat = kind === 'bike' || kind === 'walk';
            ride = new maplibregl.Marker({ element: el('div', 'wr-ride' + (flat ? ' badge' : ''), RIDES[kind] || RIDES.car),
                rotationAlignment: flat ? 'viewport' : 'map', pitchAlignment: flat ? 'viewport' : 'map' }).setLngLat(pos).addTo(map);
            ride.flat = flat; rideKind = kind;
        }
        ride.setLngLat(pos);
        if (!ride.flat) ride.setRotation(deg);
        ride.getElement().style.visibility = show ? '' : 'hidden';
    }
    function setCap(key, html) {
        if (key === capShown) return;
        capShown = key;
        cap.innerHTML = '<div class="swap">' + html + '</div>';
    }
    const dates = (t) => {
        const a = new Date(t.start * 1000), b = new Date(t.end * 1000), o = { month: 'long', day: 'numeric' };
        return a.toDateString() === b.toDateString() ? a.toLocaleDateString(undefined, o) : a.toLocaleDateString(undefined, o) + ' to ' + b.toLocaleDateString(undefined, a.getMonth() === b.getMonth() ? { day: 'numeric' } : o);
    };
    function tripCap(t) {
        const nights = t.nights ? (t.nights === 1 ? 'One night' : t.nights + ' nights') : 'A day trip';
        return '<h2>' + esc(t.title || t.region || 'Somewhere new') + '</h2><p class="sub">' + esc(nights) + ', ' + esc(dates(t)) + (t.times > 1 ? '. You went ' + (t.times === 2 ? 'twice' : t.times + ' times') + '.' : '') + '</p>';
    }
    function dropMarks() {
        placeMarks.forEach((m) => m.remove()); snaps.forEach((s) => s.m.remove());
        placeMarks = []; snaps = [];
    }
    function mark(name, pos) {
        const e = el('div', 'wr-place'); const s = el('span'); s.textContent = name; e.append(s);
        placeMarks.push(new maplibregl.Marker({ element: e, anchor: 'bottom-left', offset: [14, -12] }).setLngLat(pos).addTo(map));
    }
    function snap(p, i, pos) {
        const e = el('div', 'wr-snap'), f = el('figure', 'wr-print');
        f.style.margin = 0;
        f.style.setProperty('--rot', (i % 2 ? 4 : -5) + 'deg');
        const img = el('img'); img.alt = ''; img.src = p.thumb; img.onerror = () => e.remove();
        const c = el('figcaption'); c.textContent = p.caption || p.place || '';
        f.append(img, c); e.append(f);
        snaps.push({ p, until: now + 2900, m: new maplibregl.Marker({ element: e, anchor: 'bottom', offset: [i % 2 ? 82 : -82, -26] }).setLngLat(pos).addTo(map) });
    }

    // Pull each place and photo out of the stop segments passed since the last frame.
    function events(from, to, s) {
        segs.forEach((g) => {
            if (g.kind === 'stop' && g.trip === s.trip) {
                const pos = g.leg.coords[g.leg.coords.length - 1];
                if (g.name && g.t0 > from && g.t0 <= to) mark(g.name, pos);
                g.pics.forEach((p, i) => { const t = g.t0 + 120 + i * 1300; if (t > from && t <= to) snap(p, i, pos); });
            }
        });
        snaps = snaps.filter((x) => {
            if (now < x.until) return true;
            x.m.getElement().classList.add('gone'); setTimeout(() => x.m.remove(), 380);
            return false;
        });
    }

    function draw(dt) {
        const s = segAt(now), f = clamp((now - s.t0) / s.dur, 0, 1), leg = s.leg, trip = J.trips[s.trip];
        const go = s.kind === 'go' ? (leg.m === 'plane' ? ease(f) : f) : (s.kind === 'cut' ? 0 : 1);
        const pos = along(leg, go), deg = bearing(leg, go);

        // Lines
        if (legShown !== leg.n || firstFrame) {
            legShown = leg.n;
            map.getSource('wr-live').setData(fc([lineOf(leg)]));
        }
        const done = s.kind === 'end' ? legs.length : leg.n + (s.kind === 'stop' ? 1 : 0);
        ['wr-done', 'wr-done-case'].forEach((id) => map.setFilter(id, ['<', ['get', 'n'], done]));
        // This trip bright, the ones before it further back, all of them at the end.
        map.setPaintProperty('wr-done', 'line-opacity', s.kind === 'end' ? 1 : ['case', ['==', ['get', 'trip'], s.trip], 1, 0.4]);
        map.setPaintProperty('wr-done', 'line-color', s.kind === 'end' ? PAST : ['case', ['==', ['get', 'trip'], s.trip], LINE, PAST]);
        const live = s.kind === 'go' && go > 0;
        ['wr-live', 'wr-glow'].forEach((id) => map.setLayoutProperty(id, 'visibility', live ? 'visible' : 'none'));
        if (live) { map.setPaintProperty('wr-live', 'line-gradient', gradient(go)); map.setPaintProperty('wr-glow', 'line-gradient', gradient(go, true)); }
        map.setPaintProperty('wr-foot', 'circle-opacity', s.kind === 'end' ? 0.8 : 0);
        setRide(leg.m, pos, deg, s.kind !== 'end');

        // Camera
        let want;
        if (s.kind === 'end') {
            const b = legs.reduce((o, l) => [Math.min(o[0], l.box[0]), Math.min(o[1], l.box[1]), Math.max(o[2], l.box[2]), Math.max(o[3], l.box[3])], [9, 9, -9, -9]);
            const cx = (b[0] + b[2]) / 2 * 360 - 180, cy = Math.atan(Math.sinh(Math.PI * (1 - (b[1] + b[3])))) / R;
            const z = clamp(zoomFor(b, 0.86), Math.min(1.5, Math.log2(root.clientWidth / 300)), 9);
            want = { x: cx + (z < 3 ? (f - 0.5) * 30 : 0), y: clamp(cy, -55, 55), z, p: 0, b: 0 };
        } else {
            const plane = leg.m === 'plane';
            const fit = zoomFor(leg.box, plane ? 1.0 : 1.35);
            let z = plane ? clamp(fit, 1.7, 6) : clamp(fit, 3, 11.5);
            if (s.kind === 'go' && plane) z += 1.1 * (1 - Math.sin(Math.PI * f)) * (fit < 4 ? 1 : 0.4);
            if (s.kind === 'stop') z = Math.min(z + 0.7, 10.5);
            if (s.kind === 'cut') z = Math.max(1.8, z - 1.2);
            // A little ahead of the vehicle, never so far that it leaves the picture.
            const lead = Math.min(0.07, 0.1 * root.clientWidth / (512 * Math.pow(2, cam ? cam.z : z)) / leg.len);
            const look = s.kind === 'go' ? along(leg, Math.min(1, go + lead)) : pos;
            const turn = ((deg + 540) % 360) - 180;
            want = { x: look[0], y: look[1], z, p: calm ? 0 : z < 3 ? 12 : plane ? 34 : 52, b: calm || z < 3 ? 0 : clamp(turn, -120, 120) * 0.22 };
        }
        if (!cam || firstFrame || calm) cam = Object.assign({}, want);
        else {
            want.x = near(want.x, cam.x);
            // Move with the vehicle, and ease only what is left over from the last scene.
            if (aim && aim.s === s) { cam.x += near(want.x, aim.x) - aim.x; cam.y += want.y - aim.y; want.x = near(want.x, cam.x); }
            const q = 1 - Math.exp(-dt / (s.kind === 'cut' ? 420 : 380)), zq = 1 - Math.exp(-dt / (s.kind === 'end' ? 900 : leg.m === 'plane' ? 480 : 700));
            cam.x += (want.x - cam.x) * q; cam.y += (want.y - cam.y) * q;
            cam.z += (want.z - cam.z) * zq; cam.p += (want.p - cam.p) * zq; cam.b += (want.b - cam.b) * zq;
        }
        firstFrame = false;
        aim = { s, x: want.x, y: want.y };
        map.jumpTo({ center: [cam.x, cam.y], zoom: cam.z, pitch: cam.p, bearing: cam.b,
            padding: { top: 60, bottom: Math.round(root.clientHeight * 0.16), left: 0, right: 0 } });

        // Words and numbers
        const km = s.kind === 'end' ? kmAll : kmBefore[leg.n] + leg.km * go;
        odo.textContent = num(km * toUnit) + ' ' + opts.unit;
        const next = legs[leg.n + 1];
        const at = s.kind === 'go' ? leg.t[0] + (leg.t[1] - leg.t[0]) * go
            : s.kind === 'stop' ? leg.t[1] + ((next && next.trip === leg.trip ? next.t[0] : leg.t[1]) - leg.t[1]) * f : s.kind === 'cut' ? trip.start : trip.end;
        day.textContent = s.kind === 'end' ? opts.year : new Date(at * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
        head.style.left = inYear(at) + '%';
        if (s.kind === 'end') {
            const n = J.trip_count, a = J.nights_away;
            setCap('end', '<h2>' + num(n) + (n === 1 ? ' trip' : ' trips') + '</h2><p class="sub">' + (a ? num(a) + (a === 1 ? ' night' : ' nights') + ' away from home' : 'And home every night') + '</p>');
        } else setCap('t' + s.trip, tripCap(trip));
        return s;
    }

    function step(dt) {
        const before = now;
        now = Math.min(total, now + dt);
        if (!ready) { now = before; return now / total; }   // the style is still loading: hold the clock
        const s0 = segAt(before), s = segAt(now);
        if (s.trip !== s0.trip || (s.kind === 'end' && s0.kind !== 'end')) dropMarks();
        draw(dt);
        events(before, now, s);
        return now / total;
    }
    function seek(t) {
        now = t; dropMarks();
        if (ready) draw(16);
    }
    const chapterAt = () => { let i = 0; chapters.forEach((c, k) => { if (now >= c.t0) i = k; }); return i; };
    return {
        load, step,
        total: () => total,
        chapters: () => chapters.map((c) => c.t0 / total),
        start() { cam = aim = null; firstFrame = true; seek(0); if (map) map.resize(); },
        next() {
            const s = segAt(now);
            if (s.kind === 'end') return false;
            const i = chapterAt() + 1;
            seek(i < chapters.length ? chapters[i].t0 : segs[segs.length - 1].t0);
            return true;
        },
        prev() {
            const i = chapterAt(), c = chapters[i], late = now - c.t0 > 2500;
            if (!late && i === 0) return false;
            seek(late ? c.t0 : chapters[i - 1].t0);
            return true;
        },
        resize() { paintStars(); if (map) map.resize(); },
    };
};
