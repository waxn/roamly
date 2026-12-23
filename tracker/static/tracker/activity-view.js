/* The activity map page: full-bleed route map, figures, speed and elevation charts.
   Shared by the owner's page (activity_detail.html + activity-page.js) and the public
   link (activity_share.html), so it holds nothing that writes, and nothing that reads
   beyond the two payloads it is handed. Markup: _activity_view.html, CSS: activity-view.css.

   RoamlyActivityView.create({basemaps, storeKey}) -> {renderActivity, renderTrack, setOverlay, fit, ...} */
(function () {
    'use strict';

    const LABEL = { ride: 'Ride', run: 'Run', walk: 'Walk', hike: 'Hike', row: 'Row', other: 'Activity' };
    const ICON = { ride: 'bike', run: 'run', walk: 'walk', hike: 'hike', row: 'row', other: 'pin' };
    // The main map's blue→green→amber→red speed ramp, stretched over THIS activity's own
    // range (5th–95th percentile): on an absolute scale a whole walk would be one colour.
    const RAMP = ['#3b82f6', '#22c55e', '#f59e0b', '#ef4444'];
    const ROUTE = '#e8763d';
    const SPEED_STEPS = 24;

    const $ = id => document.getElementById(id);
    function sget(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (e) { return d; } }
    function sset(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } }
    function esc(s) {
        return String(s ?? '').replace(/[&<>"']/g, c =>
            ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }
    function cssVar(n, fb) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim() || fb; }

    // ── Units and figures ──
    function isImperial() { return sget('roamly_speed_unit', 'kmh') === 'mph'; }
    function toDist(km) { return isImperial() ? km * 0.621371 : km; }
    function distUnit() { return isImperial() ? 'mi' : 'km'; }
    function speedUnit() { return isImperial() ? 'mph' : 'km/h'; }
    function toElev(m) { return isImperial() ? m * 3.28084 : m; }
    function elevUnit() { return isImperial() ? 'ft' : 'm'; }
    function fmtDuration(s) {
        if (!s) return '—';
        const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
        // Under a minute in seconds: a short recording otherwise read "0m".
        if (h === 0 && m === 0) return `${Math.max(1, Math.round(s))}s`;
        return h > 0 ? `${h}h ${m}m` : `${m}m`;
    }
    function percentile(sorted, p) {
        if (!sorted.length) return 0;
        return sorted[Math.min(sorted.length - 1, Math.max(0, Math.round(p * (sorted.length - 1))))];
    }
    /** Round tick *step* (1/2/2.5/5 x 10^n), then multiply: rounding the ceiling
     *  instead puts gridlines on values the labels never show. */
    function niceStep(max, ticks) {
        if (!(max > 0)) return 1 / ticks;
        const raw = max / ticks, mag = Math.pow(10, Math.floor(Math.log10(raw))), n = raw / mag;
        return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * mag;
    }

    // ── Route geometry ──
    // The route is drawn as whole lines, never as one feature per hop. MapLibre drops any
    // line shorter than about half a pixel when it cuts a zoom level's tiles, and a second
    // of walking is far shorter than that once zoomed out, so a hop-by-hop line broke into
    // dots and then vanished.
    const fc = features => ({ type: 'FeatureCollection', features });
    const lineFeature = (coordinates, properties = {}) =>
        ({ type: 'Feature', properties, geometry: { type: 'LineString', coordinates } });
    const wholeLines = segments => segments.filter(s => s.length > 1).map(s => lineFeature(s));
    /** Consecutive hops of about the same speed as one line, coloured by `s`.
     *  Neighbouring runs share a vertex, so there is no seam between colours. */
    function speedRuns(track, lo, hi) {
        const out = [];
        const bucket = v => Math.max(0, Math.min(SPEED_STEPS, Math.round((v - lo) / (hi - lo) * SPEED_STEPS)));
        const value = b => lo + b / SPEED_STEPS * (hi - lo);
        track.segments.forEach((seg, si) => {
            const sp = track.speeds[si];
            let from = 0, b = null;
            for (let i = 1; i < seg.length; i++) {
                const nb = bucket((sp[i - 1] + sp[i]) / 2);
                if (b !== null && nb !== b) { out.push(lineFeature(seg.slice(from, i), { s: value(b) })); from = i - 1; }
                b = nb;
            }
            if (b !== null) out.push(lineFeature(seg.slice(from), { s: value(b) }));
        });
        return out;
    }

    // ── Basemaps ──
    function raster(id, tiles, attribution) {
        return { id, label: id, style: { version: 8,
            sources: { base: { type: 'raster', tiles, tileSize: 256, maxzoom: 19, attribution } },
            layers: [{ id: 'base', type: 'raster', source: 'base' }] } };
    }
    function builtinBasemaps(qs) {
        const carto = '&copy; OpenStreetMap contributors &copy; CARTO';
        return [
            raster('Streets', ['https://basemaps.cartocdn.com/light_all/{z}/{x}/{y}.png' + qs], carto),
            raster('Dark', ['https://basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png' + qs], carto),
            raster('Satellite', ['https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'], 'Imagery &copy; Esri'),
        ];
    }

    function create(opts) {
        const root = $('av');
        const tileQs = root.dataset.tileQs || '';
        const storeKey = opts.storeKey;
        const list = (opts.basemaps || []).filter(b => b && b.id && b.style);
        const basemaps = list.length ? list : builtinBasemaps(tileQs);
        const isLight = document.documentElement.getAttribute('data-theme') === 'light';
        let basemap = basemaps.find(b => b.id === sget(storeKey, ''))
            || basemaps.find(b => b.id === (isLight ? 'Streets' : 'Dark')) || basemaps[0];

        let map = null, styleReady = false, track = null, drawn = null, overlay = [], hover = null, fitted = false;
        const cloneStyle = s => typeof s === 'string' ? s : JSON.parse(JSON.stringify(s));

        // ── Map ──
        function initMap() {
            if (!window.maplibregl) { note('The map library did not load.'); return; }
            map = new maplibregl.Map({ container: 'av-map', style: cloneStyle(basemap.style),
                center: [0, 20], zoom: 1, attributionControl: false, dragRotate: false, pitchWithRotate: false });
            map.touchZoomRotate.disableRotation();
            map.addControl(new maplibregl.AttributionControl({ compact: true }), 'bottom-right');
            map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'bottom-right');
            map.on('style.load', () => { styleReady = true; addLayers(); if (!fitted) fit(0); });
        }
        function addLayers() {
            if (!map || !styleReady || !drawn) return;
            ['av-casing', 'av-base', 'av-line', 'av-dropped', 'av-start', 'av-end'].forEach(id => { if (map.getLayer(id)) map.removeLayer(id); });
            ['av-route', 'av-runs', 'av-overlay', 'av-ends'].forEach(id => { if (map.getSource(id)) map.removeSource(id); });
            const round = { 'line-join': 'round', 'line-cap': 'round' };
            // tolerance 0 keeps every piece at every zoom. The solid line underneath is what
            // guarantees an unbroken route whatever the coloured runs do.
            map.addSource('av-route', { type: 'geojson', tolerance: 0, data: fc(drawn.base) });
            map.addSource('av-runs', { type: 'geojson', tolerance: 0, data: fc(drawn.runs) });
            map.addSource('av-overlay', { type: 'geojson', tolerance: 0, data: fc(overlay) });
            // A dark casing under the coloured line keeps it legible on every basemap.
            map.addLayer({ id: 'av-casing', type: 'line', source: 'av-route', layout: round,
                paint: { 'line-color': '#111', 'line-width': 7, 'line-opacity': 0.55 } });
            map.addLayer({ id: 'av-base', type: 'line', source: 'av-route', layout: round,
                paint: { 'line-color': drawn.runs.length ? RAMP[1] : ROUTE, 'line-width': 4.5 } });
            map.addLayer({ id: 'av-line', type: 'line', source: 'av-runs', layout: round,
                paint: { 'line-color': drawn.color, 'line-width': 4.5 } });
            map.addLayer({ id: 'av-dropped', type: 'line', source: 'av-overlay', layout: round,
                paint: { 'line-color': '#8a8a8a', 'line-width': 5.5 } });
            if (track.start && track.end) {
                const pt = (kind, coordinates) => ({ type: 'Feature', properties: { kind }, geometry: { type: 'Point', coordinates } });
                map.addSource('av-ends', { type: 'geojson', data: fc([pt('start', track.start), pt('end', track.end)]) });
                [['start', '#22c55e'], ['end', '#d0694a']].forEach(([kind, color]) => map.addLayer({
                    id: 'av-' + kind, type: 'circle', source: 'av-ends', filter: ['==', 'kind', kind],
                    paint: { 'circle-radius': 7, 'circle-color': color, 'circle-stroke-width': 2.5, 'circle-stroke-color': '#fff' } }));
            }
        }
        /** Grey lines over the route: the parts an unsaved edit would drop. */
        function setOverlay(features) {
            overlay = features;
            if (map && styleReady && map.getSource('av-overlay')) map.getSource('av-overlay').setData(fc(features));
        }
        /** Fit the route into the part of the map no panel covers. */
        function fit(duration = 500) {
            if (!map || !track || !(track.segments || []).length) return;
            const b = new maplibregl.LngLatBounds();
            track.segments.forEach(seg => seg.forEach(c => b.extend(c)));
            if (b.isEmpty()) return;
            const m = root.getBoundingClientRect(), pad = { top: 72, right: 40, bottom: 40, left: 40 };
            const side = $('av-side').getBoundingClientRect();
            if (narrow.matches) pad.bottom = m.bottom - side.top + 24;
            else {
                pad.left = side.right - m.left + 40;
                pad.bottom = m.bottom - $('av-dock').getBoundingClientRect().top + 32;
            }
            // Never ask for more padding than there is map.
            if (pad.top + pad.bottom > m.height - 60) pad.bottom = Math.max(0, m.height - 60 - pad.top);
            if (pad.left + pad.right > m.width - 60) pad.left = pad.right = 20;
            fitted = true;
            map.fitBounds(b, { padding: pad, maxZoom: 16.5, duration });
        }
        function showOnMap(coord) {
            if (!map) return;
            if (!coord) { if (hover) { hover.remove(); hover = null; } return; }
            if (!hover) {
                const el = document.createElement('div');
                el.className = 'av-hover';
                hover = new maplibregl.Marker({ element: el }).setLngLat(coord).addTo(map);
            } else hover.setLngLat(coord);
        }
        function note(text) { $('av-note').textContent = text; }

        // ── Tools ──
        const sel = $('av-basemap');
        sel.innerHTML = basemaps.map(b => `<option value="${esc(b.id)}">${esc(b.label || b.name || b.id)}</option>`).join('');
        sel.value = basemap.id;
        sel.addEventListener('change', () => {
            const b = basemaps.find(x => x.id === sel.value);
            if (!b || !map) return;
            basemap = b; sset(storeKey, b.id);
            styleReady = false;
            map.setStyle(cloneStyle(b.style), { diff: false });
        });
        $('av-fit').addEventListener('click', () => fit());

        // ── Figures ──
        function tile(value, unit, label, title) {
            return `<div class="av-stat"${title ? ` title="${esc(title)}"` : ''}><div class="v">${esc(value)}` +
                `${unit ? `<small>${esc(unit)}</small>` : ''}</div><div class="l">${esc(label)}</div></div>`;
        }
        function healthTiles(h) {
            const kcal = n => Number(n).toLocaleString();
            const out = [h.steps
                ? tile(Number(h.steps).toLocaleString(), '', 'steps')
                : tile('—', '', 'steps', 'No step count was recorded for the time of this activity')];
            if (h.calories_kcal) {
                out.push(tile(kcal(h.calories_kcal), 'kcal', h.calories_kind === 'active' ? 'active calories' : 'calories'));
            } else if (h.calories_estimated_kcal) {
                out.push(tile('~' + kcal(h.calories_estimated_kcal), 'kcal', 'calories (estimated)',
                    'No calories were recorded for this activity. Estimated from the activity type, its time and its average speed.'));
            } else {
                out.push(tile('—', '', 'calories', 'No calories were recorded for the time of this activity'));
            }
            // Resting burn for the activity's own length plus the active part, or the phone's recorded total.
            if (h.burn_kcal) {
                out.push(tile((h.burn_estimated ? '~' : '') + kcal(h.burn_kcal), 'kcal',
                    h.burn_estimated ? 'total burn (estimated)' : 'total burn',
                    h.burn_estimated ? 'Estimated: resting burn for the length of the activity (from a default body profile) plus the active calories.'
                        : 'Recorded by your phone for this activity.'));
            }
            return out;
        }
        function renderActivity(a) {
            $('av-glyph').innerHTML = window.RoamlyIcons ? window.RoamlyIcons.svg(ICON[a.kind] || ICON.other, 22) : '';
            const name = a.title || LABEL[a.kind] || LABEL.other;
            $('av-title').textContent = name;
            document.title = name + ' — Roamly';
            // The browser's own locale decides 12- or 24-hour time.
            $('av-when').textContent = a.when || (
                new Date(a.start).toLocaleString([], { dateStyle: 'full', timeStyle: 'short' }) + ' – ' +
                new Date(a.end).toLocaleTimeString([], { timeStyle: 'short' }));
            $('av-notes').textContent = a.notes || '';
            $('av-notes').hidden = !a.notes;

            const stats = $('av-stats');
            stats.setAttribute('aria-busy', 'false');
            if (a.computed_at === null) {
                stats.innerHTML = `<div class="av-pending">Waiting for this activity's points to finish
                    uploading. The figures fill in by themselves once they land.</div>`;
                return;
            }
            const speed = v => v != null ? toDist(v).toFixed(1) : '—';
            const tiles = [
                tile(toDist(a.distance_km ?? 0).toFixed(2), distUnit(), 'distance'),
                tile(fmtDuration(a.moving_seconds), '', 'moving'),
                tile(speed(a.avg_speed_kmh), speedUnit(), 'avg speed'),
                tile(fmtDuration(a.elapsed_seconds), '', 'elapsed'),
                tile(speed(a.max_speed_kmh), speedUnit(), 'max speed'),
            ];
            if (a.elevation_gain_m != null) {
                tiles.push(tile(Math.round(toElev(a.elevation_gain_m)).toLocaleString(), elevUnit(), 'elevation gain'));
            }
            if (a.health) tiles.push(...healthTiles(a.health));
            stats.innerHTML = tiles.join('');
        }

        // ── Photos ──
        let photos = [], shown = 0;
        const light = $('av-light');
        function renderPhotos(list) {
            photos = list || [];
            $('av-photos').hidden = !photos.length;
            const row = $('av-photo-row');
            row.textContent = '';
            photos.forEach((p, i) => {
                const b = document.createElement('button');
                b.type = 'button'; b.className = 'av-photo';
                b.setAttribute('aria-label', p.caption || `Photo ${i + 1} of ${photos.length}`);
                const img = document.createElement('img');
                img.src = p.thumbnail; img.alt = ''; img.loading = 'lazy';
                b.appendChild(img);
                b.addEventListener('click', () => { showPhoto(i); if (!light.open) light.showModal(); });
                row.appendChild(b);
            });
            if (light.open) { if (photos.length) showPhoto(Math.min(shown, photos.length - 1)); else light.close(); }
        }
        function showPhoto(i) {
            shown = (i + photos.length) % photos.length;
            const p = photos[shown];
            $('av-light-img').src = p.url;
            $('av-light-img').alt = p.caption || '';
            $('av-light-cap').textContent = p.caption || '';
            $('av-light-n').textContent = photos.length > 1 ? `${shown + 1} / ${photos.length}` : '';
            $('av-light-prev').hidden = $('av-light-next').hidden = photos.length < 2;
        }
        $('av-light-prev').addEventListener('click', () => showPhoto(shown - 1));
        $('av-light-next').addEventListener('click', () => showPhoto(shown + 1));
        $('av-light-close').addEventListener('click', () => light.close());
        light.addEventListener('click', e => { if (e.target === light) light.close(); });
        light.addEventListener('keydown', e => {
            if (photos.length < 2) return;
            if (e.key === 'ArrowLeft') showPhoto(shown - 1);
            if (e.key === 'ArrowRight') showPhoto(shown + 1);
        });

        // ── Track ──
        function renderTrack(t) {
            track = t;
            if (!t.segments || !t.segments.length) {
                note('No GPS points landed in this activity’s window yet.');
                $('av-dock').hidden = true;
                drawn = { base: [], runs: [], color: ROUTE };
                addLayers();
                return;
            }
            $('av-dock').hidden = false;
            const verts = t.segments.reduce((n, s) => n + s.length, 0);
            note(t.point_count == null ? ''
                : `${t.point_count.toLocaleString()} ${t.source === 'track' ? 'recorded' : 'history'} points · cleaned + smoothed · ${verts.toLocaleString()} drawn`);
            const all = [];
            t.speeds.forEach(seg => seg.forEach(v => all.push(v)));
            all.sort((x, y) => x - y);
            const lo = percentile(all, 0.05), hi = Math.max(percentile(all, 0.95), lo + 0.5), step = (hi - lo) / 3;
            const gradientOn = sget('roamly_speed_gradient', 'on') === 'on';
            $('av-legend').hidden = !gradientOn;
            $('av-legend-lo').textContent = toDist(lo).toFixed(1);
            $('av-legend-hi').textContent = toDist(hi).toFixed(1) + ' ' + speedUnit();
            drawn = {
                base: wholeLines(t.segments),
                runs: gradientOn ? speedRuns(t, lo, hi) : [],
                color: ['interpolate', ['linear'], ['get', 's'],
                    lo, RAMP[0], lo + step, RAMP[1], lo + 2 * step, RAMP[2], hi, RAMP[3]],
            };
            addLayers();
            drawCharts();
            fit(fitted ? 500 : 0);
        }

        // ── Charts ──
        /** A value-over-TIME chart, hand-rolled on canvas (this app has no charting
         *  library). Time, not point index, on x, otherwise a dense stretch is drawn wide
         *  and a sparse one narrow; each gap-split segment is its own run, so a tracking
         *  hole reads as a break and not a straight ramp. ``ceilP`` sets the y-axis from a
         *  percentile, so one leftover spike can't flatten the chart. Hovering (or dragging
         *  a finger) marks the spot on the map. */
        function drawTimeChart(cfg) {
            const { wrapId, times, values, coords, unit, fmt, ceilP, floorToMin } = cfg;
            const wrap = $(wrapId), canvas = wrap.querySelector('canvas'), tip = wrap.querySelector('.av-tip');
            const w = wrap.clientWidth, h = wrap.clientHeight;
            if (w < 40 || h < 40) return;    // collapsed: drawn when it opens
            const pts = [];   // flattened [t, v, coord, segIndex]
            times.forEach((seg, si) => seg.forEach((t, i) => {
                const v = values[si][i];
                if (v != null) pts.push([t, v, coords[si][i], si]);
            }));
            const dpr = window.devicePixelRatio || 1;
            canvas.width = w * dpr; canvas.height = h * dpr;
            const ctx = canvas.getContext('2d');
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, w, h);
            const muted = cssVar('--text-muted', '#888');
            if (pts.length < 2) {
                ctx.fillStyle = muted; ctx.font = '13px system-ui';
                ctx.fillText('Not enough points to chart.', 12, h / 2);
                return;
            }
            const sorted = pts.map(p => p[1]).sort((a, b) => a - b);
            const vMax = ceilP ? percentile(sorted, ceilP) * 1.08 : sorted[sorted.length - 1];
            const vMin = floorToMin ? sorted[0] : 0;
            const step = niceStep(Math.max(vMax - vMin, 1e-6), h < 150 ? 3 : 4);
            const base = floorToMin ? Math.floor(vMin / step) * step : 0;
            const top = base + step * Math.ceil((vMax - base) / step || 1);
            const t0 = pts[0][0], t1 = pts[pts.length - 1][0];

            ctx.font = '11px ui-monospace, monospace';
            let gutter = 0;
            for (let v = base; v <= top + 1e-9; v += step) gutter = Math.max(gutter, ctx.measureText(fmt(v)).width);
            const padL = gutter + 12, padR = 8, padT = 10, padB = 22;
            const plotW = w - padL - padR, plotH = h - padT - padB;
            const X = t => padL + ((t - t0) / Math.max(1, t1 - t0)) * plotW;
            const Y = v => padT + plotH - Math.max(0, Math.min(1, (v - base) / (top - base))) * plotH;

            ctx.strokeStyle = cssVar('--border', '#333'); ctx.fillStyle = muted; ctx.lineWidth = 1;
            for (let v = base; v <= top + 1e-9; v += step) {
                const y = Y(v);
                ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
                ctx.fillText(fmt(v), padL - gutter - 6, y + 4);
            }
            // Elapsed-time ticks along x, as many as fit without touching.
            const dur = t1 - t0, maxTicks = Math.max(2, Math.floor(plotW / 64));
            const tickS = [60, 300, 600, 900, 1800, 3600, 7200, 10800].find(s => dur / s <= maxTicks) || 21600;
            for (let s = tickS; s < dur; s += tickS) {
                const x = X(t0 + s);
                const lbl = s >= 3600 ? `${Math.floor(s / 3600)}h${s % 3600 ? String(Math.floor(s % 3600 / 60)).padStart(2, '0') : ''}` : `${s / 60}m`;
                const lw = ctx.measureText(lbl).width;
                if (x + lw / 2 <= w) ctx.fillText(lbl, x - lw / 2, h - 6);
            }

            const primary = getComputedStyle(canvas).getPropertyValue('--av-line').trim() || ROUTE;
            const runs = [];
            pts.forEach(p => {
                if (!runs.length || runs[runs.length - 1][0][3] !== p[3]) runs.push([]);
                runs[runs.length - 1].push(p);
            });
            // Quadratic curves through the midpoints between samples, so the line bends
            // through each sample instead of kinking at it.
            const trace = run => {
                ctx.moveTo(X(run[0][0]), Y(run[0][1]));
                for (let i = 1; i < run.length - 1; i++) {
                    const x = X(run[i][0]), y = Y(run[i][1]);
                    ctx.quadraticCurveTo(x, y, (x + X(run[i + 1][0])) / 2, (y + Y(run[i + 1][1])) / 2);
                }
                const l = run[run.length - 1];
                ctx.lineTo(X(l[0]), Y(l[1]));
            };
            ctx.lineJoin = 'round'; ctx.lineCap = 'round';
            runs.forEach(run => {
                ctx.beginPath(); trace(run);
                ctx.strokeStyle = primary; ctx.lineWidth = 1.75; ctx.stroke();
                ctx.lineTo(X(run[run.length - 1][0]), padT + plotH);
                ctx.lineTo(X(run[0][0]), padT + plotH);
                ctx.closePath();
                ctx.globalAlpha = 0.12; ctx.fillStyle = primary; ctx.fill(); ctx.globalAlpha = 1;
            });

            const snapshot = ctx.getImageData(0, 0, canvas.width, canvas.height);
            canvas.onpointermove = canvas.onpointerdown = ev => {
                const r = canvas.getBoundingClientRect();
                const t = t0 + ((ev.clientX - r.left - padL) / plotW) * (t1 - t0);
                let lo = 0, hi = pts.length - 1;
                while (lo < hi) { const m = (lo + hi) >> 1; pts[m][0] < t ? lo = m + 1 : hi = m; }
                if (lo > 0 && Math.abs(pts[lo - 1][0] - t) < Math.abs(pts[lo][0] - t)) lo--;
                const p = pts[lo], x = X(p[0]);
                ctx.putImageData(snapshot, 0, 0);
                ctx.strokeStyle = muted; ctx.lineWidth = 1;
                ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + plotH); ctx.stroke();
                ctx.fillStyle = primary;
                ctx.beginPath(); ctx.arc(x, Y(p[1]), 3.5, 0, Math.PI * 2); ctx.fill();
                const el = p[0] - t0;
                tip.textContent = `${fmt(p[1])} ${unit} · ${el ? fmtDuration(el) : '0m'}`;
                tip.style.display = 'block';
                tip.style.left = Math.min(Math.max(0, x - tip.offsetWidth / 2), w - tip.offsetWidth) + 'px';
                showOnMap(p[2]);
            };
            canvas.onpointerleave = canvas.onpointercancel = () => {
                ctx.putImageData(snapshot, 0, 0);
                tip.style.display = 'none';
                showOnMap(null);
            };
        }
        function drawCharts() {
            if (!track || !(track.segments || []).length) return;
            // ``chart`` is the server's even-in-time, full-resolution series; the map's
            // vertices are only a fallback.
            const c = track.chart || { times: track.times, speeds: track.speeds,
                                       elevations: track.elevations, coords: track.segments };
            const elev = (c.elevations || []).map(seg => seg.map(v => v == null ? null : toElev(v)));
            const hasElev = elev.some(seg => seg.some(v => v != null));
            $('av-elev-box').hidden = !hasElev;
            $('av-speed-unit').textContent = speedUnit();
            $('av-elev-unit').textContent = elevUnit();
            drawTimeChart({
                wrapId: 'av-speed', times: c.times, values: c.speeds.map(seg => seg.map(v => toDist(v))),
                coords: c.coords, unit: speedUnit(), ceilP: 0.99, fmt: v => (Math.round(v * 10) / 10).toString(),
            });
            if (hasElev) drawTimeChart({
                wrapId: 'av-elev', times: c.times, values: elev, coords: c.coords, unit: elevUnit(),
                floorToMin: true, fmt: v => Math.round(v).toString(),
            });
        }

        // ── Panels: a side panel and a chart dock on a wide screen, one bottom sheet on a phone ──
        const narrow = window.matchMedia('(max-width: 768px)');
        const side = $('av-side'), dock = $('av-dock'), grab = $('av-grab');
        function place() {
            if (narrow.matches) $('av-dock-slot').appendChild(dock);
            else root.appendChild(dock);
            side.style.height = '';
            measure();
        }
        /** The map's own controls sit above whatever covers the bottom edge. */
        function measure() {
            const m = root.getBoundingClientRect();
            const covered = narrow.matches ? m.bottom - side.getBoundingClientRect().top
                : dock.hidden ? 0 : m.bottom - dock.getBoundingClientRect().top;
            root.style.setProperty('--av-covered', Math.max(0, Math.round(covered)) + 'px');
        }
        function setSheet(state) {
            side.style.height = '';
            root.dataset.sheet = state;
            grab.setAttribute('aria-expanded', state === 'full' ? 'true' : 'false');
        }
        let drag = null;
        grab.addEventListener('pointerdown', e => {
            if (!narrow.matches) return;
            drag = { y: e.clientY, h: side.offsetHeight, moved: false };
            grab.setPointerCapture(e.pointerId);
        });
        grab.addEventListener('pointermove', e => {
            if (!drag) return;
            if (Math.abs(e.clientY - drag.y) > 6) drag.moved = true;
            if (drag.moved) side.style.height = Math.max(96, Math.min(root.clientHeight - 56, drag.h + drag.y - e.clientY)) + 'px';
        });
        grab.addEventListener('pointerup', () => {
            const d = drag; drag = null;
            if (!d || !d.moved) return;
            const f = side.offsetHeight / root.clientHeight;
            setSheet(f < 0.3 ? 'peek' : f < 0.65 ? 'half' : 'full');
            // The click that follows a drag is not a tap.
            grab.dataset.dragged = '1';
            setTimeout(() => { delete grab.dataset.dragged; }, 0);
        });
        grab.addEventListener('pointercancel', () => { drag = null; side.style.height = ''; });
        grab.addEventListener('click', () => {
            if (grab.dataset.dragged) return;
            setSheet(root.dataset.sheet === 'half' ? 'full' : 'half');
        });
        $('av-dock-toggle').addEventListener('click', e => {
            const shut = dock.classList.toggle('is-shut');
            e.currentTarget.setAttribute('aria-expanded', shut ? 'false' : 'true');
            e.currentTarget.textContent = shut ? 'Show charts' : 'Hide charts';
        });
        narrow.addEventListener('change', () => { place(); drawCharts(); fit(0); });
        let chartTimer = null;
        const ro = new ResizeObserver(() => {
            measure();
            clearTimeout(chartTimer);
            chartTimer = setTimeout(drawCharts, 60);
        });
        [root, side, dock, $('av-speed')].forEach(el => ro.observe(el));
        place();
        initMap();

        return {
            renderActivity, renderTrack, renderPhotos, setOverlay, fit, setSheet, lineFeature,
            get map() { return map; }, get track() { return track; },
            get photo() { return photos[shown]; }, closePhoto() { light.close(); },
            get narrow() { return narrow.matches; },
        };
    }

    window.RoamlyActivityView = { create, LABEL, ICON, esc, toDist, distUnit, fmtDuration };
})();
