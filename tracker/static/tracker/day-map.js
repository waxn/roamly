/* RoamlyDayMap: the Chronicle day map, shared by the Timeline, Journals and the
   Overview so every one of them draws a day the same way.

   It is the Timeline's own map engine moved out of timeline.html unchanged:
   the user's basemap (#roamly-basemaps, else the theme's CARTO style), the day
   from /api/track/ split across tracking holes, optionally coloured by speed,
   neighbouring days faint underneath, stops as rings, optional "Location dots"
   (every fix, coloured by transport mode), the classic map's view keys
   (roamly_globe, roamly_speed_gradient, roamly_hide_suspect, roamly_dot_size)
   so a choice carries everywhere. Pages own their chrome (buttons, settings
   popover, notes); the engine owns the map.

   Added for Journals: highlight(t0, t1) lights the stretch of the day's track
   between two unix times (and the stops inside it), and nearest(lngLat) gives
   the time of the closest drawn fix, for "click the map to insert a time".

   const dm = RoamlyDayMap.create(holder, {
       sizeEl,              // element whose box decides visibility/fit (default holder)
       basemaps,            // list from #roamly-basemaps, or null
       tileQs,              // CARTO instance query string for the theme style
       opts,                // live object: {globe, gradient, suspect, ctx, pins, dots}
       padding(w, h),       // fit padding (default: the Timeline's)
       pointsUrl(iso),      // the ?points= source for Location dots
       onNote(msg, actions),// a short status line ('' clears); actions = [[label, fn]]
       onFallback(msg),     // the map cannot start at all
       onDotsState(),       // the dots hint should repaint
       nav: true,           // MapLibre zoom control bottom-right
       onTrack(iso, payload),// the day's /api/track/ payload arrived
       roads: false,        // the account can snap (ROAD_SNAP_ENABLED); with the /map/ page's
                            // "snapped view" (roamly_snap_roads) on, the day is drawn as the
                            // road-following Trip Lines (/api/track/lines/?snap=1) instead of the
                            // recorded line, which shows until they arrive
   });
   dm.showDay(iso, ctxDays, pins)   dm.refresh()   dm.resize()   dm.fit()
   dm.basemapsChanged(list)   dm.chooseBasemap(id)   dm.appliedId()   dm.chosenId()
   dm.optionChanged(key)   dm.dotsInfo()   dm.highlight(t0, t1)   dm.nearest(lngLat)
   dm.dayPoints()   dm.map */
(function () {
    'use strict';
    if (window.RoamlyDayMap) return;

    const TRACK_GAP_S = 20 * 60;       // split a drawn track across a tracking hole
    const TRACK_CACHE = 40;
    const DOTS_CACHE = 8;              // days of location dots kept in memory
    // Dot radius by zoom (px), by the classic map's own dot-size setting (roamly_dot_size).
    const DOT_RADIUS = {
        small:  [8, 0.8, 12, 1.6, 16, 3.5],
        medium: [8, 1.2, 12, 2.6, 16, 5],
        large:  [8, 1.8, 12, 3.8, 16, 7.5],
    };
    const EMPTY = { type: 'FeatureCollection', features: [] };
    const OPT_KEY = { globe: 'roamly_globe', gradient: 'roamly_speed_gradient', suspect: 'roamly_hide_suspect', ctx: 'roamly_ch_tm_ctx', pins: 'roamly_ch_tm_pins', dots: 'roamly_ch_tm_dots' };
    const OPT_DEF = { globe: 'off', gradient: 'on', suspect: 'on', ctx: 'on', pins: 'on', dots: 'off' };

    function lsGet(k, fb) { try { const v = localStorage.getItem(k); return v == null ? fb : v; } catch (e) { return fb; } }
    function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
    function reduced() {
        try {
            if (document.documentElement.getAttribute('data-motion') === 'calm') return true;
            return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        } catch (e) { return false; }
    }

    /* The view options, read from the shared keys. */
    function loadOpts() {
        const o = {};
        Object.keys(OPT_KEY).forEach(k => { o[k] = lsGet(OPT_KEY[k], OPT_DEF[k]) === 'on'; });
        return o;
    }
    function saveOpt(opts, k) { if (OPT_KEY[k]) lsSet(OPT_KEY[k], opts[k] ? 'on' : 'off'); }

    /* The basemap list rendered into the page, if any. */
    function pageBasemaps() {
        try {
            const el = document.getElementById('roamly-basemaps');
            const list = el ? JSON.parse(el.textContent) : null;
            if (Array.isArray(list) && list.length) return list;
        } catch (e) {}
        return null;
    }

    function create(holder, cfg) {
        cfg = cfg || {};
        const sizeEl = cfg.sizeEl || holder;
        const opts = cfg.opts || loadOpts();
        let basemapList = cfg.basemaps || pageBasemaps();
        let lastNote = '';
        // A short status line on the page; the last one is kept so a recovered basemap can clear its own warning.
        function noteFn(msg, actions) { lastNote = msg || ''; if (typeof cfg.onNote === 'function') cfg.onNote(msg, actions); }
        const noop = { map: null, showDay() {}, refresh() {}, resize() {}, fit() {}, basemapsChanged() {}, chooseBasemap() {},
            appliedId() { return null; }, chosenId() { return null; }, optionChanged() {}, dotsInfo() { return ''; },
            highlight() {}, nearest() { return null; }, dayPoints() { return []; }, basemaps() { return basemapList || []; }, failed: true };
        function fallback(msg) { if (typeof cfg.onFallback === 'function') cfg.onFallback(msg); return noop; }
        if (!window.maplibregl) return fallback('The map couldn’t load on this device.');

        // MapLibre can't read CSS variables, and color-mix()/oklch() output
        // doesn't always parse, so paint each token into a pixel and read it back.
        const probeCanvas = document.createElement('canvas');
        probeCanvas.width = probeCanvas.height = 1;
        const pctx = probeCanvas.getContext('2d', { willReadFrequently: true });
        function token(name, fb) {
            const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
            if (!v || !pctx) return fb;
            try {
                pctx.clearRect(0, 0, 1, 1);
                pctx.fillStyle = fb;
                pctx.fillStyle = v;
                pctx.fillRect(0, 0, 1, 1);
                const p = pctx.getImageData(0, 0, 1, 1).data;
                return 'rgb(' + p[0] + ',' + p[1] + ',' + p[2] + ')';
            } catch (e) { return fb; }
        }
        const C = {
            primary: token('--primary', '#e8763d'),
            ink: token('--text', '#e9e5d8'),
            bg: token('--bg', '#14160f'),
            muted: token('--text-muted', '#9a9a8c'),
            // Location dots by how you were moving (the same tokens as the day's mode bar).
            walk: token('--clay-mint', '#6fbf9a'),
            cycle: token('--clay-amber', '#e0a84a'),
            vehicle: token('--clay-sky', '#6aa6d8'),
            plane: token('--clay-lavender', '#a58fd6'),
            boat: token('--clay-coral', '#e08a7c'),
            hl: token('--clay-amber', '#f2b134'),
        };
        const light = document.documentElement.getAttribute('data-theme') === 'light';
        const qs = cfg.tileQs || '';

        // Basemaps
        function themeStyle() {
            const flavor = light ? 'light_all' : 'dark_all';
            return {
                version: 8,
                sources: { base: { type: 'raster', tiles: ['https://basemaps.cartocdn.com/' + flavor + '/{z}/{x}/{y}.png' + qs], tileSize: 256, maxzoom: 19, attribution: '© OpenStreetMap contributors © CARTO' } },
                layers: [{ id: 'base', type: 'raster', source: 'base' }],
            };
        }
        function findBase(id) { return (basemapList || []).find(b => b && b.id === id) || null; }
        function defaultId() {
            const want = light ? 'Streets' : 'Dark';
            if (findBase(want)) return want;
            return basemapList && basemapList.length ? basemapList[0].id : null;
        }
        function chosenId() {
            const saved = lsGet('roamly_map_tile_style', '');
            if (saved && findBase(saved)) return saved;
            return defaultId();
        }
        let appliedId = null;       // null = the built-in theme style
        function styleForInit() {
            const id = chosenId();
            const b = id && findBase(id);
            if (b && b.style) { appliedId = id; return b.style; }
            return themeStyle();
        }

        let map;
        try {
            map = new maplibregl.Map({
                container: holder,
                style: styleForInit(),
                center: [0, 25], zoom: 1.3,
                attributionControl: false,
                dragRotate: false, pitchWithRotate: false, touchPitch: false,
            });
        } catch (e) {
            return fallback('The map needs WebGL, which this browser has turned off.');
        }
        try {
            // Both corner controls bottom-right, one column: the "i" is added first so it sits
            // lowest, the zoom group above it. Nothing lives bottom-left.
            map.addControl(new maplibregl.AttributionControl({ compact: true }), 'bottom-right');
            if (cfg.nav !== false) map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'bottom-right');
            if (map.touchZoomRotate && map.touchZoomRotate.disableRotation) map.touchZoomRotate.disableRotation();
        } catch (e) {}

        let ready = false;
        let seq = 0;
        let current = null;          // {iso, ctx, pins}
        let dayFc = EMPTY, ctxFc = EMPTY, dotsFc = EMPTY, hlFc = EMPTY;
        let hlRange = null;          // [t0, t1] unix seconds
        let tileErrors = 0;
        let dirty = true;            // a day was asked for before the style was up
        const raw = new Map();       // iso -> /api/track/ payload
        const inflight = new Map();  // iso -> Promise
        const lines = new Map();     // iso -> /api/track/lines/?snap=1 payload (road-following)
        const linesInflight = new Map();
        const dotsRaw = new Map();   // iso -> ?points= payload (the day's every fix)
        const dotsInflight = new Map();
        let dotsSeq = 0;
        let dotsState = 'idle';      // idle | loading | error

        function applyProjection() {
            try { map.setProjection({ type: opts.globe ? 'globe' : 'mercator' }); } catch (e) {}
        }
        function addLayers() {
            ['ctx', 'day', 'hl', 'dots', 'pins'].forEach(id => { if (!map.getSource(id)) map.addSource(id, { type: 'geojson', data: EMPTY }); });
            const lineLayout = { 'line-join': 'round', 'line-cap': 'round' };
            if (!map.getLayer('ctx-line')) map.addLayer({ id: 'ctx-line', type: 'line', source: 'ctx', layout: lineLayout,
                paint: { 'line-color': C.primary, 'line-width': 2, 'line-opacity': 0.35 } });
            if (!map.getLayer('day-casing')) map.addLayer({ id: 'day-casing', type: 'line', source: 'day', layout: lineLayout,
                paint: { 'line-color': C.bg, 'line-width': 6.5, 'line-opacity': 0.85 } });
            if (!map.getLayer('day-line')) map.addLayer({ id: 'day-line', type: 'line', source: 'day', layout: lineLayout,
                paint: { 'line-color': ['coalesce', ['get', 'color'], C.primary], 'line-width': 3.5 } });
            // The highlighted stretch (Journals: a time in the text under the pointer): a glow, then the line.
            if (!map.getLayer('hl-glow')) map.addLayer({ id: 'hl-glow', type: 'line', source: 'hl', layout: lineLayout,
                filter: ['==', ['geometry-type'], 'LineString'],
                paint: { 'line-color': C.hl, 'line-width': 14, 'line-opacity': 0.35, 'line-blur': 4 } });
            if (!map.getLayer('hl-line')) map.addLayer({ id: 'hl-line', type: 'line', source: 'hl', layout: lineLayout,
                filter: ['==', ['geometry-type'], 'LineString'],
                paint: { 'line-color': C.hl, 'line-width': 5 } });
            // Every recorded fix, under the stops: zoom-scaled, coloured by transport mode
            // (unclassified fixes use the muted ink).
            if (!map.getLayer('dots')) map.addLayer({ id: 'dots', type: 'circle', source: 'dots',
                paint: {
                    'circle-radius': ['interpolate', ['linear'], ['zoom']].concat(DOT_RADIUS[lsGet('roamly_dot_size', 'medium')] || DOT_RADIUS.medium),
                    'circle-color': ['match', ['get', 'm'], 1, C.walk, 2, C.cycle, 3, C.vehicle, 4, C.plane, 5, C.boat, C.muted],
                    'circle-opacity': 0.9,
                    'circle-stroke-color': C.bg,
                    'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 11, 0, 14, 0.75],
                    'circle-stroke-opacity': 0.8,
                } });
            if (!map.getLayer('pins')) map.addLayer({ id: 'pins', type: 'circle', source: 'pins',
                paint: { 'circle-radius': 5, 'circle-color': C.bg, 'circle-stroke-color': C.primary, 'circle-stroke-width': 2 } });
            if (!map.getLayer('hl-pt')) map.addLayer({ id: 'hl-pt', type: 'circle', source: 'hl',
                filter: ['==', ['geometry-type'], 'Point'],
                paint: { 'circle-radius': 7, 'circle-color': C.hl, 'circle-stroke-color': C.bg, 'circle-stroke-width': 2.5 } });
        }
        function setData(id, data) { const s = ready ? map.getSource(id) : null; if (s) s.setData(data); }
        function pushData() {
            setData('day', dayFc);
            setData('ctx', opts.ctx ? ctxFc : EMPTY);
            setData('dots', dotsFc);
            setData('pins', pinsFc());
            setData('hl', hlFc);
        }
        function pinsFc() {
            if (!opts.pins || !current) return EMPTY;
            return { type: 'FeatureCollection', features: current.pins.map(c => ({ type: 'Feature', properties: {}, geometry: { type: 'Point', coordinates: c } })) };
        }

        // The style (re)loads on first paint and after every basemap swap;
        // our layers live in it, so each load puts them back.
        map.on('style.load', () => {
            ready = true;
            addLayers();
            applyProjection();
            tileErrors = 0;
            noteFn('');
            if (current && (dirty || !raw.has(current.iso))) showDay(current.iso, current.ctx, current.pins);
            else { derive(); pushData(); }
        });
        map.on('error', ev => {
            const err = ev && ev.error;
            if (!ready && !ev.sourceId && !(ev.tile)) {
                // The style itself failed (a style URL, a revoked key): use the theme's own.
                if (appliedId !== null) useThemeStyle();
                return;
            }
            if (ev && (ev.sourceId === 'day' || ev.sourceId === 'ctx' || ev.sourceId === 'dots' || ev.sourceId === 'pins' || ev.sourceId === 'hl')) return;
            // A 404 is a tile the basemap simply does not have (past its coverage).
            if (err && err.status !== 404 && err.status !== 204) tileErrors += 1;
        });
        map.on('idle', () => {
            if (tileErrors >= 3) {
                noteFn('This basemap’s tiles didn’t load.', [['Try again', () => reloadStyle()], ['Use the default', () => chooseBasemap(defaultId())]]);
            } else if (tileErrors === 0 && lastNote && /basemap/.test(lastNote)) noteFn('');
        });

        function swapStyle(style) {
            ready = false;
            tileErrors = 0;
            noteFn('');
            try { map.setStyle(style, { diff: false }); } catch (e) { fallback('The map couldn’t load on this device.'); }
        }
        function useThemeStyle() { appliedId = null; swapStyle(themeStyle()); }
        function reloadStyle() {
            const b = appliedId && findBase(appliedId);
            swapStyle(b && b.style ? b.style : themeStyle());
        }
        function chooseBasemap(id) {
            const b = id && findBase(id);
            if (!b || !b.style) { useThemeStyle(); return; }
            lsSet('roamly_map_tile_style', id);
            appliedId = id;
            swapStyle(b.style);
        }
        function basemapsChanged(list) {
            if (Array.isArray(list)) basemapList = list;
            const id = chosenId();
            if (!id || id === appliedId) return;
            // Nothing saved and the theme's own style is up: it already is the default basemap.
            if (!lsGet('roamly_map_tile_style', '') && appliedId === null && id === defaultId()) { appliedId = id; return; }
            const b = findBase(id);
            if (b && b.style) { appliedId = id; swapStyle(b.style); }
        }

        // Tracks
        function cleanPoints(dev) {
            return (Array.isArray(dev.points) ? dev.points : []).filter(p => {
                const c = p && p.c;
                if (!Array.isArray(c) || typeof c[0] !== 'number' || typeof c[1] !== 'number') return false;
                return !(opts.suspect && p.flag === 'suspect');
            });
        }
        function toFeatures(payload, gradient) {
            const features = [];
            const devices = payload && Array.isArray(payload.devices) ? payload.devices : [];
            devices.forEach(dev => {
                const pts = cleanPoints(dev);
                if (gradient) {
                    for (let i = 1; i < pts.length; i++) {
                        const a = pts[i - 1], b = pts[i];
                        const dt = (typeof a.ts === 'number' && typeof b.ts === 'number') ? b.ts - a.ts : 0;
                        if (dt > TRACK_GAP_S) continue;
                        let sp = typeof b.speed === 'number' && b.speed > 0 ? b.speed : 0;
                        if (!sp && dt > 0) sp = metres(a.c, b.c) / dt;
                        features.push({ type: 'Feature', properties: { color: speedColor(sp) }, geometry: { type: 'LineString', coordinates: [a.c, b.c] } });
                    }
                    return;
                }
                let line = [], lastTs = null;
                const flush = () => { if (line.length >= 2) features.push({ type: 'Feature', properties: {}, geometry: { type: 'LineString', coordinates: line } }); line = []; };
                pts.forEach(p => {
                    if (lastTs != null && typeof p.ts === 'number' && p.ts - lastTs > TRACK_GAP_S) flush();
                    line.push([p.c[0], p.c[1]]);
                    if (typeof p.ts === 'number') lastTs = p.ts;
                });
                flush();
            });
            return { type: 'FeatureCollection', features: features };
        }
        function metres(a, b) {
            const R = 6371000, rad = Math.PI / 180;
            const dLat = (b[1] - a[1]) * rad, dLon = (b[0] - a[0]) * rad;
            const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[1] * rad) * Math.cos(b[1] * rad) * Math.sin(dLon / 2) ** 2;
            return 2 * R * Math.asin(Math.min(1, Math.sqrt(h)));
        }
        // The classic map's speed ramp (m/s), a functional encoding: blue, green, amber, red.
        function speedColor(v) {
            const stops = [[1, [59, 130, 246]], [5, [34, 197, 94]], [15, [245, 158, 11]], [30, [239, 68, 68]]];
            if (v <= 1) return C.primary;
            if (v >= 30) return 'rgb(239,68,68)';
            for (let i = 1; i < stops.length; i++) {
                if (v <= stops[i][0]) {
                    const lo = stops[i - 1], hi = stops[i], t = (v - lo[0]) / (hi[0] - lo[0]);
                    const m = k => Math.round(lo[1][k] + (hi[1][k] - lo[1][k]) * t);
                    return 'rgb(' + m(0) + ',' + m(1) + ',' + m(2) + ')';
                }
            }
            return C.primary;
        }
        // Road-following lines obey the same two switches as /map/: the account's road snapping
        // (Settings -> Road snapping, passed in as cfg.roads) and this browser's snapped view.
        function roadsOn() { return !!cfg.roads && lsGet('roamly_snap_roads', 'on') === 'on'; }
        function linesFetch(iso) {
            if (lines.has(iso)) return Promise.resolve(lines.get(iso));
            if (linesInflight.has(iso)) return linesInflight.get(iso);
            const url = '/api/track/lines/?start_date=' + encodeURIComponent(iso) + '&end_date=' + encodeURIComponent(iso) + '&snap=1&filled=1';
            const p = fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
                .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
                .then(json => {
                    lines.set(iso, json);
                    if (lines.size > TRACK_CACHE) lines.delete(lines.keys().next().value);
                    return json;
                })
                .finally(() => linesInflight.delete(iso));
            linesInflight.set(iso, p);
            return p;
        }
        // Trip Lines segments as the day layer's features: the road line (`coords`) where the
        // server matched one, else the recorded one (`raw`); with the gradient on, each leg is
        // coloured by its own speed (`sp`, legs bounded by `vi` on the road line).
        function roadFeatures(payload, gradient) {
            const features = [];
            const devices = payload && Array.isArray(payload.devices) ? payload.devices : [];
            devices.forEach(dev => (dev.segments || []).forEach(seg => {
                const road = Array.isArray(seg.coords) && seg.coords.length >= 2;
                const coords = road ? seg.coords : seg.raw;
                if (!Array.isArray(coords) || coords.length < 2) return;
                const sp = gradient && Array.isArray(seg.sp) ? seg.sp : null;
                if (!sp) { features.push({ type: 'Feature', properties: {}, geometry: { type: 'LineString', coordinates: coords } }); return; }
                const vi = road && Array.isArray(seg.vi) ? seg.vi : null;
                for (let k = 0; k < sp.length; k++) {
                    const from = vi ? vi[k] : k, to = vi ? vi[k + 1] : k + 1;
                    if (to === undefined || to <= from) continue;
                    features.push({ type: 'Feature', properties: { color: speedColor(sp[k] || 0) }, geometry: { type: 'LineString', coordinates: coords.slice(from, to + 1) } });
                }
            }));
            return { type: 'FeatureCollection', features: features };
        }
        function trackRaw(iso) {
            if (raw.has(iso)) return Promise.resolve(raw.get(iso));
            if (inflight.has(iso)) return inflight.get(iso);
            const url = '/api/track/?start_date=' + encodeURIComponent(iso) + '&end_date=' + encodeURIComponent(iso) + '&filled=1';
            const p = fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
                .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
                .then(json => {
                    raw.set(iso, json);
                    if (raw.size > TRACK_CACHE) raw.delete(raw.keys().next().value);
                    return json;
                })
                .finally(() => inflight.delete(iso));
            inflight.set(iso, p);
            return p;
        }
        function visible() { return sizeEl.offsetHeight > 40 && sizeEl.offsetWidth > 40; }
        function defaultPadding(w, h) {
            const small = w < 520 || h < 360;
            return small ? { top: 64, bottom: 24, left: 24, right: 24 } : { top: 76, bottom: 44, left: 44, right: 56 };
        }
        function fit(fc, pins, animate) {
            fc = fc || dayFc; pins = pins || (current ? current.pins : []);
            if (!visible()) return false;
            let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity, n = 0;
            const add = c => { minX = Math.min(minX, c[0]); maxX = Math.max(maxX, c[0]); minY = Math.min(minY, c[1]); maxY = Math.max(maxY, c[1]); n++; };
            fc.features.forEach(f => f.geometry.coordinates.forEach(add));
            (pins || []).forEach(add);
            if (!n) return false;
            const dur = reduced() || animate === false ? 0 : 600;
            const w = sizeEl.offsetWidth, h = sizeEl.offsetHeight;
            const padding = Object.assign({}, (cfg.padding || defaultPadding)(w, h));
            if (padding.top + padding.bottom >= h - 40 || padding.left + padding.right >= w - 40) {
                padding.top = padding.bottom = padding.left = padding.right = 8;
            }
            try {
                if (maxX - minX < 1e-5 && maxY - minY < 1e-5) map.easeTo({ center: [minX, minY], zoom: 14, duration: dur });
                else map.fitBounds([[minX, minY], [maxX, maxY]], { padding: padding, maxZoom: 15, duration: dur });
            } catch (e) {}
            return true;
        }
        function derive() {
            const day = current && raw.get(current.iso);
            const road = current && roadsOn() ? lines.get(current.iso) : null;
            const roadFc = road ? roadFeatures(road, opts.gradient) : null;
            dayFc = roadFc && roadFc.features.length ? roadFc : (day ? toFeatures(day, opts.gradient) : EMPTY);
            const feats = [];
            if (current) current.ctx.forEach(d => { if (raw.has(d)) feats.push.apply(feats, toFeatures(raw.get(d), false).features); });
            ctxFc = { type: 'FeatureCollection', features: feats };
            dotsFc = dotsFeatures(current && opts.dots ? dotsRaw.get(current.iso) : null);
            hlFc = hlFeatures();
            if (typeof cfg.onDotsState === 'function') cfg.onDotsState();
        }

        // Location dots: every fix of the selected day, from ?points=D. Fetched only
        // while the option is on; the server thins a very busy day (and says so).
        function dotsFeatures(payload) {
            const pts = payload && Array.isArray(payload.points) ? payload.points : [];
            const feats = [];
            for (let i = 0; i < pts.length; i++) {
                const p = pts[i];
                if (!Array.isArray(p) || typeof p[0] !== 'number' || typeof p[1] !== 'number') continue;
                if (opts.suspect && p[3] === 1) continue;
                feats.push({ type: 'Feature', properties: { m: p[2] | 0 }, geometry: { type: 'Point', coordinates: [p[0], p[1]] } });
            }
            return feats.length ? { type: 'FeatureCollection', features: feats } : EMPTY;
        }
        function dotsFetch(iso) {
            if (dotsRaw.has(iso)) return Promise.resolve(dotsRaw.get(iso));
            if (dotsInflight.has(iso)) return dotsInflight.get(iso);
            const url = cfg.pointsUrl ? cfg.pointsUrl(iso) : '/api/layout/timeline/?points=' + encodeURIComponent(iso);
            const p = fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
                .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
                .then(json => {
                    if (!json || !Array.isArray(json.points)) throw new Error('Unexpected response');
                    dotsRaw.set(iso, json);
                    if (dotsRaw.size > DOTS_CACHE) dotsRaw.delete(dotsRaw.keys().next().value);
                    return json;
                })
                .finally(() => dotsInflight.delete(iso));
            dotsInflight.set(iso, p);
            return p;
        }
        // Redraws only the dot layer from what is already in memory.
        function applyDots() {
            dotsFc = dotsFeatures(current && opts.dots ? dotsRaw.get(current.iso) : null);
            setData('dots', dotsFc);
            if (typeof cfg.onDotsState === 'function') cfg.onDotsState();
        }
        function ensureDots() {
            const mine = ++dotsSeq;
            if (!opts.dots || !current) { dotsState = 'idle'; applyDots(); return; }
            const iso = current.iso;
            if (dotsRaw.has(iso)) { dotsState = 'idle'; applyDots(); return; }
            dotsState = 'loading';
            applyDots();
            dotsFetch(iso).then(() => {
                if (mine !== dotsSeq || !current || current.iso !== iso) return;
                dotsState = 'idle'; applyDots();
            }).catch(() => {
                if (mine !== dotsSeq) return;
                dotsState = 'error'; if (typeof cfg.onDotsState === 'function') cfg.onDotsState();
            });
        }
        function dotsInfo() {
            if (!opts.dots || !current) return '';
            const d = dotsRaw.get(current.iso);
            if (dotsState === 'loading') return 'Loading points…';
            if (dotsState === 'error') return 'The points didn’t load. Switch it off and on to try again.';
            if (!d) return '';
            const n = Number(d.shown) || 0, t = Number(d.total) || n;
            if (!t) return 'No points were recorded on this day.';
            if (d.thinned) return 'Showing ' + n.toLocaleString() + ' of ' + t.toLocaleString() + ' points, evenly spaced.';
            return t.toLocaleString() + (t === 1 ? ' point' : ' points') + ' recorded.';
        }

        // Highlight: the drawn fixes of the day between t0 and t1 (unix seconds), as one
        // line per device run, plus a dot where a single fix is all there is.
        function dayPoints() {
            const day = current && raw.get(current.iso);
            const out = [];
            const devices = day && Array.isArray(day.devices) ? day.devices : [];
            devices.forEach(dev => cleanPoints(dev).forEach(p => { if (typeof p.ts === 'number') out.push(p); }));
            out.sort((a, b) => a.ts - b.ts);
            return out;
        }
        function hlFeatures() {
            if (!hlRange || !current) return EMPTY;
            const t0 = hlRange[0], t1 = hlRange[1];
            const feats = [];
            const day = raw.get(current.iso);
            const devices = day && Array.isArray(day.devices) ? day.devices : [];
            devices.forEach(dev => {
                let line = [], lastTs = null;
                const flush = () => {
                    if (line.length >= 2) feats.push({ type: 'Feature', properties: {}, geometry: { type: 'LineString', coordinates: line } });
                    else if (line.length === 1) feats.push({ type: 'Feature', properties: {}, geometry: { type: 'Point', coordinates: line[0] } });
                    line = [];
                };
                cleanPoints(dev).forEach(p => {
                    if (typeof p.ts !== 'number' || p.ts < t0 || p.ts > t1) { flush(); lastTs = null; return; }
                    if (lastTs != null && p.ts - lastTs > TRACK_GAP_S) flush();
                    line.push([p.c[0], p.c[1]]);
                    lastTs = p.ts;
                });
                flush();
            });
            // Nothing recorded inside the window: point at the fix nearest its middle.
            if (!feats.length) {
                const mid = (t0 + t1) / 2;
                let best = null;
                dayPoints().forEach(p => { if (!best || Math.abs(p.ts - mid) < Math.abs(best.ts - mid)) best = p; });
                if (best && Math.abs(best.ts - mid) <= 3 * 3600) feats.push({ type: 'Feature', properties: {}, geometry: { type: 'Point', coordinates: best.c } });
            }
            return { type: 'FeatureCollection', features: feats };
        }
        let hlView = null;     // the camera before a highlight zoomed in, so clearing can go back
        function highlight(t0, t1, o) {
            o = o || {};
            hlRange = (typeof t0 === 'number' && typeof t1 === 'number') ? [Math.min(t0, t1), Math.max(t0, t1)] : null;
            hlFc = hlFeatures();
            setData('hl', hlFc);
            try {
                if (hlRange && o.reveal && hlFc.features.length) {
                    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
                    const add = c => { minX = Math.min(minX, c[0]); maxX = Math.max(maxX, c[0]); minY = Math.min(minY, c[1]); maxY = Math.max(maxY, c[1]); };
                    hlFc.features.forEach(f => (f.geometry.type === 'Point' ? [f.geometry.coordinates] : f.geometry.coordinates).forEach(add));
                    const b = map.getBounds();
                    const inView = b && b.contains([minX, minY]) && b.contains([maxX, maxY]);
                    if (!inView) {
                        if (!hlView) hlView = { center: map.getCenter(), zoom: map.getZoom() };
                        map.easeTo({ center: [(minX + maxX) / 2, (minY + maxY) / 2], duration: reduced() ? 0 : 350 });
                    }
                } else if (!hlRange && hlView && o.restore) {
                    map.easeTo({ center: hlView.center, zoom: hlView.zoom, duration: reduced() ? 0 : 350 });
                    hlView = null;
                } else if (!hlRange) hlView = null;
            } catch (e) {}
            return hlFc.features.length > 0;
        }
        function nearest(lngLat, maxPx) {
            const pts = dayPoints();
            if (!pts.length || !lngLat) return null;
            let best = null, bestD = Infinity;
            let target;
            try { target = map.project(lngLat); } catch (e) { return null; }
            pts.forEach(p => {
                let q;
                try { q = map.project(p.c); } catch (e) { return; }
                const d = (q.x - target.x) ** 2 + (q.y - target.y) ** 2;
                if (d < bestD) { bestD = d; best = p; }
            });
            const lim = (maxPx || 24) ** 2;
            return best && bestD <= lim ? best : null;
        }

        function showDay(iso, ctx, pins) {
            const sameDay = current && current.iso === iso;
            current = { iso: iso, ctx: ctx || [], pins: pins || [] };
            if (!sameDay) hlRange = null;
            const mine = ++seq;
            if (!ready) { dirty = true; return Promise.resolve(); }   // style.load picks it up once the style is up
            dirty = false;
            noteFn('');
            if (raw.has(iso)) derive(); else { dayFc = EMPTY; ctxFc = EMPTY; dotsFc = EMPTY; hlFc = EMPTY; }
            pushData();
            ensureDots();
            return trackRaw(iso).then(payload => {
                if (mine !== seq) return;
                derive();
                pushData();
                if (typeof cfg.onTrack === 'function') { try { cfg.onTrack(iso, payload); } catch (e) {} }
                // The recorded line is up; swap in the road-following one when it lands.
                if (roadsOn() && !lines.has(iso)) {
                    linesFetch(iso).then(() => { if (mine === seq) { derive(); pushData(); } }).catch(() => { /* the recorded line stays */ });
                }
                const fitted = fit(dayFc, current.pins);
                if (!dayFc.features.length) noteFn(current.pins.length ? 'No track recorded, showing where you stopped' : 'No track recorded on this day');
                else if (fitted === false) noteFn('');
                if (opts.ctx && current.ctx.length) {
                    Promise.all(current.ctx.map(d => trackRaw(d).catch(() => null))).then(() => {
                        if (mine !== seq) return;
                        derive(); pushData();
                    });
                }
            }).catch(() => {
                if (mine !== seq) return;
                noteFn('This day’s track didn’t load', [['Try again', () => { if (current) showDay(current.iso, current.ctx, current.pins); }]]);
            });
        }
        function refresh() {
            requestAnimationFrame(() => {
                try { map.resize(); } catch (e) {}
                if (current && raw.has(current.iso)) fit(dayFc, current.pins);
            });
        }
        if ('ResizeObserver' in window) {
            let was = visible();
            let rz = 0;
            new ResizeObserver(() => {
                const now = visible();
                cancelAnimationFrame(rz);
                rz = requestAnimationFrame(() => {
                    try { map.resize(); } catch (e) {}
                    // Re-fit only when the map comes back into view (the sheet, the collapse).
                    if (now && !was && current && raw.has(current.iso)) fit(dayFc, current.pins);
                    was = now;
                });
            }).observe(sizeEl);
        }
        function optionChanged(k) {
            saveOpt(opts, k);
            if (k === 'globe') applyProjection();
            else if (k === 'ctx' && opts.ctx && current) showDay(current.iso, current.ctx, current.pins);
            else if (k === 'dots') ensureDots();
            else { derive(); pushData(); }
        }
        function resize() { requestAnimationFrame(() => { try { map.resize(); } catch (e) {} }); }

        return {
            map: map, opts: opts,
            showDay: showDay, refresh: refresh, resize: resize,
            fit: function (animate) { return fit(dayFc, current ? current.pins : [], animate); },
            basemapsChanged: basemapsChanged, chooseBasemap: chooseBasemap,
            appliedId: function () { return appliedId; }, chosenId: chosenId, defaultId: defaultId,
            basemaps: function () { return basemapList || []; },
            optionChanged: optionChanged, dotsInfo: dotsInfo,
            highlight: highlight, nearest: nearest, dayPoints: dayPoints,
            hasDay: function () { return !!(current && raw.has(current.iso)); },
            failed: false,
        };
    }

    window.RoamlyDayMap = { create: create, loadOpts: loadOpts, OPT_KEY: OPT_KEY };
})();
