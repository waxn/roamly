/* Roamly Wrapped: the story player (templates/tracker/wrapped.html).

   Fetches the year, builds one slide per thing worth saying (a slide with
   nothing behind it is left out), and pans through them along one trail line.
   A slide is {theme, html, trail(g), enter(s), dur}; the map slide plays
   WrappedMap (map.js) on the same clock. See docs/claude/stats.md. */
(function () {
    'use strict';
    const $ = (id) => document.getElementById(id);
    const root = $('wr'), track = $('wr-track'), barsEl = $('wr-bars');
    const YEAR = root.dataset.year;
    const calm = (function () {
        if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) return true;
        try { return (JSON.parse(localStorage.getItem('roamly_appearance') || '{}') || {}).motion === 'calm'; } catch (e) { return false; }
    })();
    root.classList.toggle('calm', calm);

    const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const fmt = (n, d) => Number(n || 0).toLocaleString(undefined, { maximumFractionDigits: d || 0 });
    const many = (n, one, more) => fmt(n) + ' ' + (n === 1 ? one : more);
    const list = (a) => { try { return new Intl.ListFormat(undefined, { type: 'conjunction' }).format(a); } catch (e) { return a.join(', '); } };
    const month = (i, how) => new Date(2021, i, 1).toLocaleDateString(undefined, { month: how || 'long' });
    const weekday = (i) => new Date(2021, 1, 1 + i).toLocaleDateString(undefined, { weekday: 'long' });   // 1 Feb 2021 was a Monday
    const dayOf = (iso) => new Date(iso + 'T12:00:00').toLocaleDateString(undefined, { month: 'long', day: 'numeric' });
    const hour = (h) => new Date(2021, 0, 1, h).toLocaleTimeString(undefined, { hour: 'numeric' });
    const store = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };
    const seenYear = () => { try { return +localStorage.getItem('roamly_wrapped_seen') || 0; } catch (e) { return 0; } };
    // The same shuffle every time this year is opened.
    const shuffled = (a, seed) => { a = a.slice(); let s = seed; for (let i = a.length - 1; i > 0; i--) { s = (s * 16807) % 2147483647; const j = s % (i + 1); [a[i], a[j]] = [a[j], a[i]]; } return a; };

    let slides = [{ el: $('wr-cover'), theme: 'night', dur: 4200, trail: coverTrail, enter: null }];
    let idx = 0, elapsed = 0, paused = false, data = null, world = null, last = 0, mapPlay = null;

    /* ── The trail ────────────────────────────────────────────────────────── */
    // Each trail() returns {pts, out}: points in px, and the height it leaves at,
    // which is where the next slide's picks it up.
    // Centripetal Catmull-Rom: tight loops next to long runs without overshooting.
    function smooth(p) {
        p = p.filter((q, i) => !i || Math.hypot(q[0] - p[i - 1][0], q[1] - p[i - 1][1]) > 0.5);
        let d = 'M' + p[0][0].toFixed(1) + ' ' + p[0][1].toFixed(1);
        const gap = (a, b) => Math.sqrt(Math.hypot(a[0] - b[0], a[1] - b[1])) || 1;
        for (let i = 0; i < p.length - 1; i++) {
            const b = p[i], c = p[i + 1], a = p[i - 1] || [2 * b[0] - c[0], 2 * b[1] - c[1]], e = p[i + 2] || [2 * c[0] - b[0], 2 * c[1] - b[1]];
            const d1 = gap(a, b), d2 = gap(b, c), d3 = gap(c, e);
            const k = [0, 1].map((j) => (d1 * d1 * c[j] - d2 * d2 * a[j] + (2 * d1 * d1 + 3 * d1 * d2 + d2 * d2) * b[j]) / (3 * d1 * (d1 + d2)));
            const m = [0, 1].map((j) => (d3 * d3 * b[j] - d2 * d2 * e[j] + (2 * d3 * d3 + 3 * d3 * d2 + d2 * d2) * c[j]) / (3 * d3 * (d3 + d2)));
            d += 'C' + [k[0], k[1], m[0], m[1], c[0], c[1]].map((v) => v.toFixed(1)).join(' ');
        }
        return d;
    }
    function geom(s, inY) {
        const art = s.el.querySelector('.wr-art'), W = root.clientWidth, H = root.clientHeight;
        const r = art ? art.getBoundingClientRect() : { left: 0, top: 0, width: W, height: H };
        const o = s.el.getBoundingClientRect();
        return { W, H, inY, x: r.left - o.left, y: r.top - o.top, w: r.width, h: r.height, cx: r.left - o.left + r.width / 2,
            side: r.left - o.left > W * 0.4 };   // words left, picture right (a phone on its side)
    }
    // A loop the line can run into and out of without a kink: in along the bottom
    // and over the top, or (hang) in along the top and under. Always left to right.
    function loop(cx, cy, r, hang, laps) {
        const out = [], n = 16 * (laps || 1);
        for (let i = 0; i <= n; i++) { const a = (hang ? -1 : 1) * (Math.PI * 0.46 - (laps || 1) * 2 * Math.PI * i / n); out.push([cx + Math.cos(a) * r, cy + Math.sin(a) * r]); }
        return out;
    }
    function wave(g, a, b) {
        const y = (f) => g.y + g.h * f;
        return { pts: [[-40, g.inY], [g.x + g.w * 0.12, y(a)], [g.x + g.w * 0.5, y(b)], [g.x + g.w * 0.88, y(a)], [g.W + 40, y((a + b) / 2)]], out: y((a + b) / 2) };
    }
    function coverTrail(g) {
        const r = Math.min(g.w, g.h) * 0.27, cx = g.cx + g.w * 0.05, cy = g.y + g.h * 0.47;
        const b = cy + r;
        return { pts: [[-40, b + r * 0.55], [cx - r * 1.7, b + r * 0.24]].concat(loop(cx, cy, r), [[cx + r * 1.8, b - r * 0.34], [g.W + 40, b - r * 0.6]]), out: b - r * 0.6 };
    }
    function layTrails() {
        let inY = root.clientHeight * 0.7;
        const width = Math.max(12, Math.min(26, columnWidth() * 0.044));
        slides.forEach((s) => {
            s.el.style.setProperty('--trail-w', width);
            const path = s.el.querySelector('.wr-trail .line');
            if (!path || !s.trail) return;
            const t = s.trail(geom(s, inY));
            path.setAttribute('d', smooth(t.pts));
            const under = s.el.querySelector('.wr-trail .ground');
            if (under) under.setAttribute('d', smooth(t.pts) + 'V' + (root.clientHeight + 40) + 'H-40Z');
            path.style.strokeWidth = width + 'px';
            s.len = path.getTotalLength();
            path.style.transition = 'none';
            path.style.strokeDasharray = s.len + ' ' + (s.len + 60);
            path.style.strokeDashoffset = s.drawn || calm ? 0 : s.len;
            inY = t.out;
        });
    }
    function drawTrail(s) {
        const path = s.el.querySelector('.wr-trail .line');
        if (!path || !s.trail || s.drawn) return;
        s.drawn = true;
        if (calm) { path.style.strokeDashoffset = 0; return; }
        path.getBoundingClientRect();
        path.style.transition = 'stroke-dashoffset ' + (s.trailMs || 1900) + 'ms cubic-bezier(.45, .1, .25, 1) 120ms';
        path.style.strokeDashoffset = 0;
    }
    function columnWidth() { return Math.round(Math.min(root.clientWidth, root.clientHeight * 0.62, 560)); }

    /* ── The globe (canvas, orthographic) ─────────────────────────────────── */
    const R = Math.PI / 180;
    function globe(c, cx, cy, r, lon0, lat0, o) {
        const s0 = Math.sin(lat0 * R), c0 = Math.cos(lat0 * R);
        const at = (lon, lat) => {
            const l = (lon - lon0) * R, p = lat * R, cp = Math.cos(p), sp = Math.sin(p);
            return [cp * Math.sin(l), c0 * sp - s0 * cp * Math.cos(l), s0 * sp + c0 * cp * Math.cos(l)];
        };
        c.save();
        c.beginPath(); c.arc(cx, cy, r, 0, 7); c.fillStyle = o.sea; c.fill(); c.clip();
        c.fillStyle = o.land;
        (world ? world.features : []).forEach((f) => {
            const polys = f.geometry.type === 'Polygon' ? [f.geometry.coordinates] : f.geometry.coordinates;
            c.fillStyle = o.been && o.been.has(f.properties.name) ? o.beenColor : o.land;
            polys.forEach((poly) => {
                const ring = poly[0].map((p) => at(p[0], p[1]));
                if (!ring.some((p) => p[2] > 0)) return;
                c.beginPath();
                ring.forEach((p, i) => {
                    let x = p[0], y = p[1];
                    if (p[2] < 0) { const k = 1 / (Math.hypot(x, y) || 1); x *= k; y *= k; }   // behind: pushed to the rim
                    if (i) c.lineTo(cx + x * r, cy - y * r); else c.moveTo(cx + x * r, cy - y * r);
                });
                c.fill();
            });
        });
        if (o.lines) {
            c.strokeStyle = o.lineColor; c.lineWidth = o.lineWidth; c.lineJoin = c.lineCap = 'round';
            o.lines.forEach((ln) => {
                c.beginPath(); let up = false;
                ln.forEach((p) => { const q = at(p[0], p[1]); if (q[2] < 0) { up = false; return; } if (up) c.lineTo(cx + q[0] * r, cy - q[1] * r); else c.moveTo(cx + q[0] * r, cy - q[1] * r); up = true; });
                c.stroke();
            });
        }
        c.restore();
    }
    function tripLines(d) {
        const out = [];
        ((d.journey || {}).trips || []).forEach((t) => t.legs.forEach((l) => {
            if (l.m !== 'plane' || l.c.length !== 2) { out.push(l.c); return; }
            const v = (p) => [Math.cos(p[1] * R) * Math.cos(p[0] * R), Math.cos(p[1] * R) * Math.sin(p[0] * R), Math.sin(p[1] * R)];
            const a = v(l.c[0]), b = v(l.c[1]), w = Math.acos(Math.min(1, a[0] * b[0] + a[1] * b[1] + a[2] * b[2])) || 1e-6, arc = [];
            for (let i = 0; i <= 60; i++) {
                const f = i / 60, k1 = Math.sin((1 - f) * w) / Math.sin(w), k2 = Math.sin(f * w) / Math.sin(w);
                const p = [0, 1, 2].map((j) => a[j] * k1 + b[j] * k2);
                arc.push([Math.atan2(p[1], p[0]) / R, Math.asin(p[2]) / R]);
            }
            out.push(arc);
        }));
        return out;
    }

    /* ── Building slides ──────────────────────────────────────────────────── */
    // text and art are trusted markup from below: every value in them goes through esc().
    function add(o) {
        const s = document.createElement('section');
        s.className = 'wr-slide' + (o.cls ? ' ' + o.cls : '');
        s.dataset.theme = o.theme;
        s.innerHTML = (o.trail ? '<svg class="wr-trail" aria-hidden="true">' + (o.ridge ? '<path class="ground"/>' : '') + '<path class="line"/></svg>' : '')
            + (o.full ? '' : '<div class="wr-col"><div class="wr-text">' + o.text + '</div><div class="wr-art">' + (o.art || '') + '</div></div>');
        track.append(s);
        slides.push(Object.assign({ dur: 7000 }, o, { el: s }));
        return s;
    }
    const huge = (n, unit) => '<p class="wr-num' + (fmt(n).length + (unit || '').length > 12 ? ' longest' : fmt(n).length + (unit || '').length > 7 ? ' long' : '') + '"><span data-count="' + n + '">' + fmt(n) + '</span>' + (unit ? '<small>' + esc(unit) + '</small>' : '') + '</p>';
    function countUp(s) {
        s.el.querySelectorAll('[data-count]').forEach((e) => {
            const to = parseFloat(e.dataset.count) || 0;
            if (calm) { e.textContent = fmt(to); return; }
            const t0 = performance.now() + 350;
            (function tick(t) {
                const p = Math.max(0, Math.min(1, (t - t0) / 1500));
                e.textContent = fmt(to * (1 - Math.pow(1 - p, 4)));
                if (p < 1) requestAnimationFrame(tick);
            })(performance.now());
        });
    }

    function build(d) {
        const u = d.unit || 'km', J = d.journey, been = new Set(d.countries || []);
        // Our country shapes spell this one out.
        if (been.has('United States')) been.add('United States of America');

        /* How far */
        let line = d.earth_laps >= 1 ? 'That is ' + fmt(d.earth_laps, 1) + ' times around the Earth.' : d.earth_laps >= 0.02 ? 'That is ' + fmt(d.earth_laps * 100) + '% of the way around the Earth.' : '';
        if (d.yardstick) line += ' Or ' + fmt(d.yardstick.times, 1) + ' ' + esc(d.yardstick.what) + '.';
        if (d.last_year != null && Math.abs(d.last_year) >= 3) line += ' <b>' + Math.abs(d.last_year) + '% ' + (d.last_year > 0 ? 'more' : 'less') + ' than ' + (YEAR - 1) + '.</b>';
        if (d.untracked_flown) line += ' ' + fmt(d.untracked_flown) + ' ' + esc(u) + ' of it comes from your flight log, flown with tracking off.';
        const ring = (g) => ({ cx: g.cx, cy: g.y + g.h * 0.5, r: Math.min(g.w * 0.43, g.h * 0.43) });
        add({ theme: 'sky', dur: 8000, trailMs: 2600,
            text: '<h2 class="wr-h">' + (d.name ? esc(d.name) + ', you' : 'You') + ' went a long way.</h2>' + huge(d.distance, u) + '<p class="wr-p">' + line + '</p>',
            art: '<canvas class="wr-globe" aria-hidden="true"></canvas>',
            trail(g) {
                const c = ring(g), laps = Math.max(1, Math.min(3, Math.round(d.earth_laps)));
                const b = c.cy + c.r;
                return { pts: [[-40, g.inY], [g.cx - c.r * 1.5, b + c.r * 0.04]].concat(loop(c.cx, c.cy, c.r, false, laps), [[g.cx + c.r * 1.5, b - c.r * 0.22], [g.W + 40, b - c.r * 0.3]]), out: b - c.r * 0.3 };
            },
            enter(s) {
                countUp(s);
                const cv = s.el.querySelector('canvas');
                const g = geom(s, 0), r = ring(g).r * 0.84, dpr = Math.min(2, devicePixelRatio || 1);
                cv.width = cv.height = Math.max(2, r * 2 * dpr); cv.style.width = cv.style.height = r * 2 + 'px';
                const c = cv.getContext('2d'), lon = J ? J.home.lon : 0, lat = J ? Math.max(-35, Math.min(35, J.home.lat)) : 15;
                (function spin(t) {
                    c.clearRect(0, 0, cv.width, cv.height);
                    globe(c, cv.width / 2, cv.height / 2, cv.width / 2 - 1, lon + (calm ? 0 : t / 60), lat, { sea: '#2465d6', land: '#fff', been, beenColor: '#ffc52e' });
                    if (!calm && slides[idx] === s) requestAnimationFrame(spin);
                })(0);
            } });

        /* Guess, then the answer */
        const towns = d.top_cities || [];
        if (towns.length >= 4) {
            // Second place is the interesting question: everyone knows where they live.
            const answer = towns[1].name, options = shuffled(towns.slice(1, 4).map((t) => t.name), +YEAR + 11);
            add({ theme: 'sun', dur: 15000, wait: true,
                text: '<h2 class="wr-h">Apart from ' + esc(towns[0].name) + ', where did you spend the most time?</h2><p class="wr-p wr-verdict" aria-live="polite">Take a guess.</p>',
                art: '<div class="wr-signs">' + options.map((o, i) => '<button type="button" class="wr-sign-btn wr-act" data-in style="--i:' + i + '" data-town="' + esc(o) + '"><span>' + esc(o) + '</span></button>').join('') + '</div>',
                trail(g) { const y = g.y + g.h * 0.94; return { pts: [[-40, g.inY], [g.x * 0.5, g.y + g.h * 0.5], [g.x + g.w * 0.1, y], [g.x + g.w * 0.9, y], [g.W + 40, g.y + g.h * 0.8]], out: g.y + g.h * 0.8 }; },
                enter(s) {
                    if (s.wired) return;
                    s.wired = true;
                    const say = s.el.querySelector('.wr-verdict'), btns = [...s.el.querySelectorAll('.wr-sign-btn')];
                    s.answer = (town, btn) => {
                        if (s.done) return;
                        s.done = true; elapsed = Math.max(elapsed, s.dur - 4200);
                        btns.forEach((b) => { b.disabled = true; b.classList.add(b.dataset.town === answer ? 'right' : 'miss'); });
                        say.innerHTML = (town === answer ? 'You know yourself. ' : town ? 'Close, but no. ' : 'Time is up. ') + '<b>' + esc(answer) + '</b>, for ' + esc(towns[1].time) + '.';
                        if (town === answer && !calm) burst(btn);
                    };
                    btns.forEach((b) => b.addEventListener('click', () => s.answer(b.dataset.town, b)));
                } });
        }
        if (towns.length) {
            add({ theme: 'lake', text: '<h2 class="wr-h">' + (towns.length > 1 ? 'The towns that had you longest.' : 'One town had you all year.') + '</h2>',
                art: '<div class="wr-gantry" data-in style="--from:-3deg"><ol class="wr-sign">' + towns.map((t) => '<li><span>' + esc(t.name) + '</span><span>' + esc(t.time) + '</span></li>').join('') + '</ol></div>',
                trail(g) { const y = g.y + g.h * 0.97; return { pts: [[-40, g.inY], [g.x + g.w * 0.2, y], [g.x + g.w * 0.8, y - 6], [g.W + 40, g.y + g.h * 0.9]], out: g.y + g.h * 0.9 }; } });
        }
        if (d.cities) {
            add({ theme: 'pink', text: '<h2 class="wr-h">You turned up in</h2>' + huge(d.cities, d.cities === 1 ? 'town' : 'towns')
                    + (d.new_towns ? '<p class="wr-p"><b>' + (d.new_towns === 1 ? 'One was' : fmt(d.new_towns) + ' were') + ' new to you</b>, like ' + esc(list(d.new_town_names.slice(0, 3))) + '.</p>' : d.states > 1 ? '<p class="wr-p">Spread over ' + fmt(d.states) + ' states or regions.</p>' : ''),
                art: '',
                trail(g) {   // a scribble with a knot for every handful of towns
                    const n = Math.max(3, Math.min(7, Math.round(Math.sqrt(d.cities)))), pts = [[-40, g.inY]];
                    for (let i = 0; i < n; i++) { const r = Math.min(g.w / n * 0.5, g.h * 0.2) * (i % 3 === 1 ? 0.72 : 1), cx = g.x + g.w * (0.12 + 0.76 * i / (n - 1)); loop(cx, g.y + g.h * 0.5 + (i % 2 ? r : -r), r, i % 2 === 1).forEach((p) => pts.push(p)); }
                    pts.push([g.W + 40, g.y + g.h * 0.55]); return { pts, out: g.y + g.h * 0.55 };
                }, trailMs: 3200, enter: countUp });
        }

        /* The map */
        const trips = J ? J.trips : [];
        if (trips.length) {
            const s = add({ theme: 'night', full: true, dur: 60000, map: true });
            s.setAttribute('aria-label', 'Animated map of your trips');
            if (d.nights_away !== 0 || J.furthest) {
                const top = trips.slice().sort((a, b) => b.far_km - a.far_km).slice(0, 4), far = J.furthest;
                add({ theme: 'trail', dur: 7500, tags: true,
                    text: '<h2 class="wr-h">' + (J.nights_away ? 'You slept away from home ' + many(J.nights_away, 'night', 'nights') + '.' : 'You were home every night.') + '</h2>'
                        + (far && far.name ? '<p class="wr-p">The farthest you got was <b>' + esc(far.name) + '</b>, ' + fmt(far.distance) + ' ' + esc(u) + ' from your own bed.</p>' : ''),
                    art: '<ol class="wr-tags">' + top.map((t, i) => '<li class="wr-tag" data-in style="--i:' + i + ';--from:' + (i % 2 ? 5 : -5) + 'deg;--rot:' + [-1.6, 1.2, -0.7, 1.5][i] + 'deg"><b>' + esc(t.title || t.region) + '</b><span>' + (t.nights ? many(t.nights, 'night', 'nights') : 'Day trip') + ' in ' + month(new Date(t.start * 1000).getMonth()) + '</span><span class="d">' + fmt(t.far) + ' ' + esc(u) + ' away</span></li>').join('') + '</ol>',
                    trail(g) {
                        // As many tags as there is room for.
                        const me = slides.find((s) => s.tags);
                        if (me) me.el.querySelectorAll('.wr-tag').forEach((t, i) => { t.style.display = i && (i + 1) * 88 > g.h ? 'none' : ''; });
                        if (g.side) return { pts: [[-40, g.inY], [g.x * 0.5, g.H - 50], [g.x, g.H - 24], [g.W + 40, g.H - 30]], out: g.H - 30 };
                        const x = g.x + 26; return { pts: [[-40, g.inY], [x - 34, g.y + 4], [x, g.y + g.h * 0.3], [x, g.y + g.h * 0.85], [x + 60, g.H - 16], [g.W + 40, g.H - 30]], out: g.H - 30 }; } });
            }
        }

        /* Photos */
        const pics = d.photos || [];
        if (pics.length >= 2 || d.photos_locked) {
            add({ theme: 'sign', dur: pics.length > 6 ? 11000 : 8000,
                text: '<h2 class="wr-h">' + (pics.length ? (d.photo_count > 1 ? fmt(d.photo_count) + ' photos to remember it by.' : 'A photo to remember it by.') : 'Your photos are locked.') + '</h2>'
                    + (d.photos_locked ? '<p class="wr-p"><a class="wr-act" style="color:inherit" href="' + esc(root.dataset.journals) + '">Unlock Journals</a> and open this again to see the ones from your journal.</p>' : ''),
                art: '<div class="wr-photos"></div>',
                trail(g) { return wave(g, 0.86, 0.3); },
                enter: (s) => deal(s, pics) });
        }

        /* Countries */
        if (d.country_count > 1 || (d.new_countries || []).length) {
            const fresh = new Set(d.new_countries || []), inks = ['#2465d6', '#b3261e', '#0b6b46', '#4a1f5c', '#c2410c'];
            const show = (d.countries || []).slice(0, 14);
            add({ theme: 'paper', text: huge(d.country_count, d.country_count === 1 ? 'country' : 'countries') + '<p class="wr-p">' + (fresh.size ? '<b>' + esc(list([...fresh].slice(0, 3))) + '</b>' + (fresh.size > 3 ? ' and ' + (fresh.size - 3) + ' more were' : fresh.size > 1 ? ' were' : ' was') + ' a first for you.' : 'All of them old friends.') + '</p>',
                art: '<div class="wr-stamps' + (show.length <= 6 ? ' few' : '') + '">' + show.map((c, i) => '<div class="wr-stamp" data-in style="--i:' + (i * 1.6) + ';--rot:' + [-7, 4, -3, 8, -5, 6][i % 6] + 'deg;--c:' + inks[i % 5] + '">' + esc(c) + '<small>' + (fresh.has(c) ? 'First visit, ' : '') + YEAR + '</small></div>').join('') + '</div>',
                trail(g) { return { pts: [[-40, g.inY], [g.x, g.H - 40], [g.cx, g.H - 22], [g.x + g.w, g.H - 44], [g.W + 40, g.H * 0.72]], out: g.H * 0.72 }; }, enter: countUp });
        }

        /* Months: the trail is the year's elevation profile */
        if (d.best_month != null) {
            const max = Math.max.apply(null, d.months) || 1;
            const peak = (g, i) => [g.x + g.w * (i + 0.5) / 12, g.y + g.h * (0.86 - 0.66 * d.months[i] / max)];
            add({ theme: 'plum', trailMs: 2600,
                text: '<h2 class="wr-h">' + month(d.best_month) + ' was the high point.</h2><p class="wr-p"><b>' + fmt(d.months[d.best_month]) + ' ' + esc(u) + '</b> in one month.</p>',
                art: '<div class="wr-flag" data-in style="--i:9">' + month(d.best_month) + '</div><div class="wr-months">' + d.months.map((_, i) => '<span>' + esc(month(i, 'narrow')) + '</span>').join('') + '</div>',
                trail(g) {
                    const f = slides.find((s) => s.ridge) , b = peak(g, d.best_month);
                    if (f) { const flag = f.el.querySelector('.wr-flag'); flag.style.left = Math.max(60, Math.min(g.w - 60, b[0] - g.x)) + 'px'; flag.style.top = b[1] - g.y - 34 + 'px'; }
                    return { pts: [[-40, g.inY]].concat(d.months.map((_, i) => peak(g, i)), [[g.W + 40, g.y + g.h * 0.6]]), out: g.y + g.h * 0.6 };
                }, ridge: true });
        }

        /* Days */
        {
            const marks = new Set(d.day_marks || []), jan1 = new Date(+YEAR, 0, 1);
            const big = d.biggest_day, bigIdx = big ? Math.round((new Date(big.date + 'T00:00:00') - jan1) / 86400000) : -1;
            let cells = '', n = 0;
            for (let m = 0; m < 12; m++) {
                cells += '<div><span>' + esc(month(m, 'short')) + '</span>' + '<em></em>'.repeat((new Date(+YEAR, m, 1).getDay() + 6) % 7);
                const len = new Date(+YEAR, m + 1, 0).getDate();
                for (let k = 0; k < len; k++, n++) cells += '<i data-d="' + n + '"></i>';
                cells += '</div>';
            }
            const r = d.rhythm;
            add({ theme: 'night', dur: 8500,
                text: '<h2 class="wr-h">On the move</h2>' + huge(d.active_days, d.active_days === 1 ? 'day' : 'days')
                    + '<p class="wr-p">' + (big ? 'The biggest was <b>' + esc(dayOf(big.date)) + '</b>, ' + fmt(big.distance) + ' ' + esc(u) + ' in one go. ' : '') + (r && r.streak >= 5 ? 'Your longest run without a day off: ' + fmt(r.streak) + ' days.' : '') + '</p>',
                art: '<div class="wr-daybox"><div class="wr-days" aria-hidden="true">' + cells + '</div></div>',
                enter(s) {
                    countUp(s);
                    const cs = s.el.querySelectorAll('.wr-days i'), order = [...marks].sort((a, b) => a - b);
                    const finish = () => { if (cs[bigIdx]) cs[bigIdx].classList.add('big'); };
                    if (calm) { order.forEach((i) => cs[i] && cs[i].classList.add('go')); finish(); return; }
                    if (s.lit) return; s.lit = true;
                    const t0 = performance.now() + 700; let k = 0;
                    (function tick(t) { const want = Math.min(order.length, Math.floor((t - t0) / 2400 * order.length)); while (k < want) { const c = cs[order[k++]]; if (c) c.classList.add('go'); } if (k < order.length) requestAnimationFrame(tick); else setTimeout(finish, 250); })(0);
                } });
        }

        /* Rhythm: a 24-hour clock */
        if (d.rhythm) {
            const r = d.rhythm, top = Math.max.apply(null, r.hours) || 1; let bars = '';
            r.hours.forEach((v, h) => {
                const a = (h / 24 * 360 - 90) * R, a0 = 58, len = 6 + 72 * Math.sqrt(v / top);
                const hot = Math.abs(((h - r.top_hour + 36) % 24) - 12) <= 1;
                bars += '<line x1="' + (Math.cos(a) * a0).toFixed(1) + '" y1="' + (Math.sin(a) * a0).toFixed(1) + '" x2="' + (Math.cos(a) * (a0 + len)).toFixed(1) + '" y2="' + (Math.sin(a) * (a0 + len)).toFixed(1) + '" stroke="' + (hot ? '#ff6a2b' : '#12204a') + '" stroke-width="13" stroke-linecap="round"/>';
            });
            const h = r.top_hour, part = h < 5 ? 'in the small hours' : h < 12 ? 'in the morning' : h < 17 ? 'in the afternoon' : h < 21 ? 'in the evening' : 'at night';
            add({ theme: 'sun', text: '<h2 class="wr-h">You are a ' + esc(weekday(r.top_day)) + ' person.</h2><p class="wr-p">' + Math.round(r.week[r.top_day] * 100) + '% of your distance fell on that day, and you were most likely to be moving ' + part + ', around ' + esc(hour(h)) + '.</p>',
                art: '<svg class="wr-clock" viewBox="-142 -142 284 284" style="width:min(100%,58vh);max-height:100%" aria-hidden="true">' + bars + '<text y="-34">' + esc(hour(0)) + '</text><text x="25" y="-11">' + esc(hour(6)) + '</text><text y="34">' + esc(hour(12)) + '</text><text x="-25" y="11">' + esc(hour(18)) + '</text></svg>' });
        }

        /* Places */
        const places = d.top_places || [];
        if (places.length) {
            const spot = (g, i) => { const n = places.length; return [g.x + g.w * (i % 2 ? 0.88 : 0.12), g.y + g.h * (0.12 + 0.76 * (n === 1 ? 0.4 : i / (n - 1)))]; };
            add({ theme: 'lake', dur: 7500, trailMs: 2600, places: true, text: '<h2 class="wr-h">The places you kept going back to.</h2>',
                art: places.map((p, i) => '<div class="wr-pin' + (i % 2 ? ' flip' : '') + '" data-in style="--i:' + (i * 2) + '"><svg viewBox="0 0 40 54" aria-hidden="true"><path d="M20 53C9 37 2 29 2 19a18 18 0 1 1 36 0c0 10-7 18-18 34z" fill="#ff6a2b" stroke="#fff" stroke-width="3"/><text x="20" y="27" text-anchor="middle" font-family="IBM Plex Sans" font-weight="700" font-size="20" fill="#fff">' + (i + 1) + '</text></svg><div><b>' + esc(p.name) + '</b><span>' + esc(p.time) + '</span></div></div>').join(''),
                trail(g) {
                    const me = slides.find((s) => s.places);
                    if (me) me.el.querySelectorAll('.wr-pin').forEach((p, i) => { const q = spot(g, i); p.style.top = q[1] - g.y - 24 + 'px'; p.style[i % 2 ? 'right' : 'left'] = g.w * 0.12 - 22 + 'px'; });
                    const pts = [[-40, g.inY], [g.x + g.w * 0.3, g.y - 4]]; places.forEach((_, i) => pts.push(spot(g, i))); pts.push([g.W + 40, g.H - 60]);
                    return { pts, out: g.H - 60 };
                } });
        }

        /* Getting around */
        if ((d.modes || []).length) {
            const top = d.modes[0].distance || 1, ICON = { Flying: 'M50 17c0 2-3 3-7 3h-8L25 32h-5l5-12H13l-4 5H5l2-8-2-8h4l4 5h12L20 2h5l10 12h8c4 0 7 1 7 3z', Walking: 'M20 6a4 4 0 1 1 8 0 4 4 0 0 1-8 0zm-2 12 5-6h4l5 7 5 2-1 3-7-2-2-3-2 6 5 5 1 8h-4l-1-6-6-5-3 11h-4l5-19-3 4v5h-3z', Cycling: 'M12 17a7 7 0 1 0 .1 0zM40 17a7 7 0 1 0 .1 0zM12 24l7-13h12l9 13M19 11l8 13 4-13M31 11l-1-5h5M16 11h6' };
            const car = 'M4 25v-7l6-2 6-9h16l9 9 7 2v7h-4a5 5 0 0 0-10 0H18a5 5 0 0 0-10 0zM13 22a3.500 3.500 0 1 0 .1 0zM39 22a3.500 3.500 0 1 0 .1 0z';
            const say = { Flying: 'Most of it was in the air.', Walking: 'Most of it was on foot.', Cycling: 'Most of it was by bike.', 'On the road': 'Most of it was by road or rail.', Boat: 'Most of it was on the water.' }[d.modes[0].mode] || esc(d.modes[0].mode) + ' took you furthest.';
            add({ theme: 'road', text: '<h2 class="wr-h">' + say + '</h2>',
                art: '<div class="wr-lanes">' + d.modes.map((m) => '<div class="wr-lane"><p><span>' + esc(m.mode === 'On the road' ? 'Road or rail' : m.mode) + '</span><span>' + fmt(m.distance) + ' ' + esc(u) + '</span></p><div class="go"><svg viewBox="0 0 52 34" data-to="' + Math.max(0.02, Math.sqrt(m.distance / top)) + '" aria-hidden="true"><path d="' + (ICON[m.mode] || car) + '" ' + (m.mode === 'Cycling' ? 'fill="none" stroke="#ffc52e" stroke-width="2.500" stroke-linejoin="round"' : 'fill="#ffc52e"') + '/></svg></div></div>').join('') + '</div>',
                enter(s) { requestAnimationFrame(() => s.el.querySelectorAll('.go svg').forEach((v) => { v.style.left = 'calc((100% - 52px) * ' + v.dataset.to + ')'; })); } });
        }

        /* Flights */
        const f = d.flights || {};
        if (f.count) {
            add({ theme: 'sky', text: huge(f.count, f.count === 1 ? 'flight' : 'flights') + '<p class="wr-p">' + (f.distance ? fmt(f.distance) + ' ' + esc(u) + ' in the air, through ' + many(f.airports, 'airport', 'airports') + '.' : 'Through ' + many(f.airports, 'airport', 'airports') + '.') + '</p>',
                art: f.longest ? '<div class="wr-pass" data-in style="--from:-6deg;--rot:-2deg"><div class="wr-pass-top"><b>' + esc(f.longest.from) + '</b><svg viewBox="0 0 84 34" aria-hidden="true"><path d="M4 30Q42 -6 80 30" fill="none" stroke="#b9c3d6" stroke-width="2.500" stroke-dasharray="4 5"/><path class="wr-plane-fly" d="M10 0 3 2-1 9h-3l2-7h-5l-2 3h-2l1-5-1-5h2l2 3h5l-2-7h3l4 7z" fill="#ff6a2b"/></svg><b>' + esc(f.longest.to) + '</b></div><div class="wr-pass-low"><span>Your longest flight<b>' + fmt(f.longest.distance) + ' ' + esc(u) + '</b></span><span>Passenger<b>' + esc(d.name || 'You') + '</b></span></div></div>' : '',
                trail(g) { return { pts: [[-40, g.inY], [g.x + g.w * 0.2, g.H - 30], [g.x + g.w * 0.7, g.y + g.h * 0.86], [g.W + 40, g.y + g.h * 0.1]], out: g.y + g.h * 0.1 }; }, enter: countUp });
        }

        /* Steps and activities */
        const mv = d.moved;
        if (mv) {
            const kinds = { ride: ['ride', 'rides'], run: ['run', 'runs'], walk: ['walk', 'walks'], hike: ['hike', 'hikes'], row: ['row', 'rows'], other: ['other', 'others'] };
            const rows = [];
            if (mv.activities) rows.push('<b>' + fmt(mv.activities) + '</b><span>recorded ' + (mv.activities === 1 ? 'activity' : 'activities') + ', ' + esc(list(mv.kinds.map((k) => many(k.n, (kinds[k.kind] || kinds.other)[0], (kinds[k.kind] || kinds.other)[1])))) + '</span>');
            if (mv.climb_m >= 50) rows.push('<b>' + fmt(u === 'mi' ? mv.climb_m * 3.28084 : mv.climb_m) + '</b><span>' + (u === 'mi' ? 'feet' : 'metres') + ' climbed</span>');
            if (mv.best_steps) rows.push('<b>' + fmt(mv.best_steps.steps) + '</b><span>steps on your best day, ' + esc(dayOf(mv.best_steps.date)) + '</span>');
            add({ theme: 'pink', text: mv.steps ? '<h2 class="wr-h">Your feet did their share.</h2>' + huge(mv.steps, 'steps') : '<h2 class="wr-h">You did it for fun, too.</h2>',
                art: '<ul class="wr-facts">' + rows.map((r, i) => '<li data-in style="--i:' + (i + 3) + '">' + r + '</li>').join('') + '</ul>',
                trail(g) { const y = g.y + g.h * (g.side ? 0.42 : 0.2); const pts = [[-40, g.inY]]; for (let i = 0; i < 9; i++) pts.push([g.W * (i + 0.5) / 9, y + (i % 2 ? 26 : -26)]); pts.push([g.W + 40, y]); return { pts, out: y }; }, enter: countUp });
        }

        /* Journal */
        const j = d.journal || {};
        if (j.entries) {
            add({ theme: 'paper', cls: 'lined', text: '<h2 class="wr-h">You wrote it down.</h2>' + huge(j.words, j.words === 1 ? 'word' : 'words') + '<p class="wr-p">Over ' + many(j.entries, 'day', 'days') + ' in your journal' + (j.favorites ? ', ' + fmt(j.favorites) + ' of them favourites' : '') + '.</p>',
                art: j.mood ? '<div class="wr-facts"><div data-in style="--i:4"><p class="wr-mood">' + esc(j.mood) + '</p><p class="wr-p">was how you felt most often.</p></div></div>' : '',
                trail(g) { const pts = [[-40, g.inY]]; for (let i = 0; i < 4; i++) { const x = g.x + g.w * (0.2 + i * 0.2); loop(x, g.y + g.h * 0.28, g.w * 0.085).forEach((p) => pts.push(p)); } pts.push([g.W + 40, g.y + g.h * 0.32]); return { pts, out: g.y + g.h * 0.32 }; }, enter: countUp });
        }

        /* Travel type */
        if (d.persona) {
            add({ theme: 'trail', dur: 7500, text: '<h2 class="wr-h">So this year, you were</h2>',
                art: '<div class="wr-patch" data-in style="--from:-24deg;--rot:-5deg;--i:3">' + patch(d.persona) + '</div>' });
        }

        /* The end */
        add({ theme: 'night', cls: 'end', dur: 9000, end: true, text: '',
            art: '<div class="wr-end"><canvas width="1080" height="1500" role="img" aria-label="' + esc(summary(d)) + '"></canvas><div class="wr-actions"><button type="button" class="wr-btn wr-act" data-act="save">Save image</button><button type="button" class="wr-btn quiet wr-act" data-act="again">Watch again</button><a class="wr-btn quiet wr-act" href="' + esc(root.dataset.shelf) + '">All years</a></div></div>',
            enter(s) { card(s.el.querySelector('canvas'), d); } });
    }
    function emptyYear() {
        add({ theme: 'lake', end: true, text: '<h2 class="wr-h">Nothing recorded in ' + esc(YEAR) + '.</h2><p class="wr-p">' + (+YEAR < new Date().getFullYear() ? 'Import an older location history and this year fills in.' : 'Once your phone or a logger sends points, this fills up on its own.') + '</p><div class="wr-actions"><a class="wr-btn wr-act" href="' + esc(root.dataset.map) + '">Open the map</a><a class="wr-btn quiet wr-act" href="' + esc(root.dataset.shelf) + '">All years</a></div>',
            trail: (g) => wave(g, 0.8, 0.4) });
    }

    function burst(from) {
        const o = root.getBoundingClientRect(), r = from.getBoundingClientRect();
        for (let i = 0; i < 34; i++) {
            const b = document.createElement('i'), a = Math.random() * 6.3, v = 120 + Math.random() * 260;
            b.className = 'wr-bit';
            b.style.cssText = 'left:' + (r.left - o.left + r.width / 2) + 'px;top:' + (r.top - o.top + r.height / 2) + 'px;background:' + ['#ff6a2b', '#fff', '#2465d6', '#4a1f5c'][i % 4] + ';--dx:' + Math.cos(a) * v + 'px;--dy:' + (Math.sin(a) * v + 220) + 'px;--dr:' + (Math.random() * 900 - 450) + 'deg';
            root.append(b); setTimeout(() => b.remove(), 1600);
        }
    }

    // Photos dealt onto the table six at a time, the pile changing as they run out.
    function deal(s, pics) {
        const box = s.el.querySelector('.wr-photos');
        if (!pics.length || s.dealt) return;
        s.dealt = true;
        const n = Math.min(6, pics.length), w = box.clientWidth, h = box.clientHeight;
        const cols = n <= 2 ? (w > h ? 2 : 1) : w > h * 1.15 ? 3 : 2, rows = Math.ceil(n / cols);
        const size = Math.min(w / cols * 1.04, (h / rows) * 0.92);
        let k = 0;
        const lay = (slot, wait) => {
            const p = pics[k++ % pics.length], f = document.createElement('figure');
            f.className = 'wr-print';
            const cx = w * (slot % cols + 0.5) / cols, cy = h * (Math.floor(slot / cols) + 0.5) / rows;
            f.style.cssText = 'margin:0;width:' + size * 0.92 + 'px;left:' + (cx - size * 0.46) + 'px;top:' + (cy - size * 0.52) + 'px;--rot:' + (Math.random() * 14 - 7).toFixed(1) + 'deg;--from:' + (Math.random() * 60 - 30).toFixed(0) + 'deg;--i:' + wait;
            f.dataset.in = '';
            const img = new Image(); img.alt = p.caption || 'Photo from ' + dayOf(p.date); img.src = p.thumb; img.onerror = () => f.remove();
            const c = document.createElement('figcaption'); c.textContent = p.caption || p.place || dayOf(p.date);
            f.append(img, c); box.append(f);
            return f;
        };
        const live = []; for (let i = 0; i < n; i++) live.push(lay(i, i * 1.4));
        if (pics.length <= n || calm) return;
        let slot = 0;
        s.deck = setInterval(() => {
            if (slides[idx] !== s || paused) return;
            const old = live[slot % n]; live[slot % n] = lay(slot % n, -4); slot++;
            setTimeout(() => old.remove(), 500);
        }, 850);
    }

    function patch(p) {
        const words = p.title.split(' '), a = words.slice(0, -1).join(' '), b = words[words.length - 1];
        // The line under the title, broken to fit the badge.
        const lines = []; p.line.split(' ').forEach((w) => { const l = lines[lines.length - 1]; if (l && (l + ' ' + w).length <= 22) lines[lines.length - 1] = l + ' ' + w; else lines.push(w); });
        const t = 'text-anchor="middle" font-family="Fraunces, serif"';
        return '<svg viewBox="0 0 320 320" role="img" aria-label="' + esc(p.title + '. ' + p.line) + '"><circle cx="160" cy="160" r="156" fill="#12204a"/><circle cx="160" cy="160" r="145" fill="none" stroke="#ffc52e" stroke-width="5" stroke-dasharray="11 7"/>'
            + '<clipPath id="wr-pc"><circle cx="160" cy="160" r="132"/></clipPath><g clip-path="url(#wr-pc)"><rect width="320" height="320" fill="#bfe3ff"/><circle cx="222" cy="88" r="27" fill="#ffc52e"/><path d="M0 168 74 82l44 50 40-34 62 64 40-28 60 50v140H0z" fill="#0b6b46"/><path d="M0 182h320v140H0z" fill="#12204a"/><path d="M160 98c-24 32 44 42 6 84" fill="none" stroke="#ff6a2b" stroke-width="9" stroke-linecap="round"/></g>'
            + '<text x="160" y="209" ' + t + ' font-weight="700" font-size="20" fill="#fff">' + esc(a) + '</text><text x="160" y="243" ' + t + ' font-weight="900" font-size="' + Math.min(38, 330 / b.length) + '" letter-spacing="-.8" fill="#ffc52e">' + esc(b) + '</text>'
            + lines.slice(0, 2).map((l, i) => '<text x="160" y="' + (263 + i * 16) + '" text-anchor="middle" font-family="IBM Plex Sans" font-weight="500" font-size="13" fill="#fff">' + esc(l) + '</text>').join('') + '</svg>';
    }

    /* ── The picture to keep (drawn, so it can be saved) ──────────────────── */
    function facts(d) {
        const top = (d.top_cities || [])[0], J = d.journey;
        return [['Distance', fmt(d.distance) + ' ' + d.unit], ['Days on the move', fmt(d.active_days)],
            d.country_count > 1 ? ['Countries', fmt(d.country_count)] : ['Trips', fmt(J ? J.trip_count : 0)], ['Towns', fmt(d.cities)],
            d.persona ? ['Travel type', d.persona.title] : null,
            J && J.furthest && J.furthest.name ? ['Farthest from home', J.furthest.name] : top ? ['Top town', top.name] : null].filter(Boolean);
    }
    const summary = (d) => 'My ' + YEAR + ' in Roamly. ' + facts(d).map((f) => f[0] + ': ' + f[1]).join('. ') + '.';
    function card(cv, d) {
        const c = cv.getContext('2d'), W = cv.width, H = cv.height, J = d.journey;
        const go = () => {
            c.clearRect(0, 0, W, H);
            c.fillStyle = '#ffc52e'; c.fillRect(0, 0, W, H);
            const lines = tripLines(d), far = J ? J.furthest : null;
            const lon = J ? J.home.lon + (far ? ((far.lon - J.home.lon + 540) % 360 - 180) * 0.35 : 0) : 0, lat = J ? Math.max(-30, Math.min(38, J.home.lat)) : 20;
            // Sits low on the right, cut by the edge, the year across it.
            globe(c, W * 0.6, 500, 440, lon, lat, { sea: '#2465d6', land: '#ffffff', been: new Set((d.countries || []).concat((d.countries || []).includes('United States') ? ['United States of America'] : [])), beenColor: '#bfe3ff', lines, lineColor: '#ff6a2b', lineWidth: 9 });
            c.fillStyle = '#12204a'; c.fillRect(0, 900, W, H - 900);
            c.textBaseline = 'alphabetic'; c.textAlign = 'left';
            c.fillStyle = '#12204a'; c.font = '800 58px Fraunces, serif'; c.fillText((d.name ? d.name + "'s" : 'My') + ' year', 70, 116);
            c.fillStyle = '#ffffff'; c.strokeStyle = '#12204a'; c.lineWidth = 26; c.lineJoin = 'round'; c.font = '900 372px Fraunces, serif';
            try { c.letterSpacing = '-20px'; } catch (e) {}
            c.strokeText(YEAR, 48, 880); c.fillText(YEAR, 48, 880);
            try { c.letterSpacing = '0px'; } catch (e) {}
            facts(d).slice(0, 6).forEach((f, i) => {
                const x = i % 2 ? 570 : 70, y = 1010 + Math.floor(i / 2) * 150;
                c.fillStyle = '#bfe3ff'; c.font = '500 30px "IBM Plex Sans", sans-serif'; c.fillText(f[0], x, y);
                c.fillStyle = '#ffffff'; let size = 60; do { c.font = '800 ' + size + 'px Fraunces, serif'; size -= 3; } while (c.measureText(f[1]).width > 450 && size > 26);
                c.fillText(f[1], x, y + 62);
            });
            c.fillStyle = '#ff6a2b'; c.fillRect(0, H - 22, W, 22);
            c.fillStyle = '#ffffff'; c.font = '700 32px "IBM Plex Sans", sans-serif'; c.fillText('Roamly Wrapped', 70, H - 52);
        };
        go();
        if (document.fonts && document.fonts.load) Promise.all(['900 372px Fraunces', '500 30px "IBM Plex Sans"', '700 32px "IBM Plex Sans"'].map((x) => document.fonts.load(x))).then(go, () => {});
    }
    function saveCard(btn) {
        const cv = track.querySelector('.wr-end canvas');
        cv.toBlob((blob) => {
            const name = 'roamly-wrapped-' + YEAR + '.png', file = new File([blob], name, { type: 'image/png' });
            const down = () => { const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 4000); btn.textContent = 'Image saved'; };
            // Phones share a file straight into another app; a desktop wants the file.
            if (matchMedia('(pointer: coarse)').matches && navigator.canShare && navigator.canShare({ files: [file] })) navigator.share({ files: [file] }).catch((e) => { if (e.name !== 'AbortError') down(); });
            else down();
        }, 'image/png');
    }

    /* ── Playing ──────────────────────────────────────────────────────────── */
    function place() {
        slides.forEach((s, i) => { s.el.style.left = calm ? '0' : i * 100 + '%'; });
        track.style.transform = calm ? 'none' : 'translateX(' + -idx * 100 + '%)';
    }
    function bars() {
        if (barsEl.children.length !== slides.length) barsEl.innerHTML = '<i><b></b></i>'.repeat(slides.length);
        [...barsEl.children].forEach((b, i) => { b.firstChild.style.transform = 'scaleX(' + (i < idx ? 1 : 0) + ')'; });
    }
    function show(i) {
        const was = slides[idx];
        idx = Math.max(0, Math.min(slides.length - 1, i)); elapsed = 0;
        const s = slides[idx];
        slides.forEach((x, k) => {
            x.el.classList.toggle('on', k === idx);
            x.el.classList.toggle('near', !calm && (k === idx - 1 || k === idx + 1 || x === was));
            x.el.inert = k !== idx;
        });
        track.style.transform = calm ? 'none' : 'translateX(' + -idx * 100 + '%)';
        $('wr').querySelector('.wr-chrome').style.color = getComputedStyle(s.el).getPropertyValue('--ink');
        bars(); drawTrail(s);
        if (s.map && mapPlay) mapPlay.start();
        if (s.enter) s.enter(s);
        if (idx > 0) store('roamly_wrapped_seen', Math.max(+YEAR, seenYear()));
    }
    function forward() {
        const s = slides[idx];
        if (!data || (s.wait && !s.done && s.answer && (s.answer('', null), true))) return;
        if (s.map && mapPlay && mapPlay.next()) return;
        if (idx < slides.length - 1) show(idx + 1);
    }
    function back() { const s = slides[idx]; if (s.map && mapPlay && mapPlay.prev()) return; show(idx - 1); }
    function frame(t) {
        const dt = Math.min(100, t - (last || t)); last = t;
        const s = slides[idx];
        if (data && !paused) {
            let p;
            if (s.map && mapPlay) p = mapPlay.step(dt);
            else { elapsed += dt; p = elapsed / s.dur; if (s.wait && !s.done && p >= 0.72) s.answer('', null); }
            const b = barsEl.children[idx]; if (b) b.firstChild.style.transform = 'scaleX(' + Math.min(1, p) + ')';
            if (p >= 1 && idx < slides.length - 1) show(idx + 1);
        }
        requestAnimationFrame(frame);
    }
    function setPaused(p) {
        if (p === paused) return;
        paused = p;
        $('wr-pause-ico').setAttribute('d', p ? 'M3 1l10 6-10 6z' : 'M3 1h3v12H3zM8 1h3v12H8z');
        $('wr-pause').setAttribute('aria-label', p ? 'Play' : 'Pause');
    }
    function relayout() {
        root.style.setProperty('--col', columnWidth() + 'px');
        layTrails();
        if (mapPlay) mapPlay.resize();
    }
    let rz = 0;
    addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(relayout, 120); });

    $('wr-next').addEventListener('click', forward);
    $('wr-prev').addEventListener('click', back);
    $('wr-pause').addEventListener('click', () => setPaused(!paused));
    // Press and hold to pause, like a story; the click that ends the hold does nothing else.
    let holdT = 0, held = false;
    [$('wr-next'), $('wr-prev')].forEach((b) => {
        b.addEventListener('pointerdown', () => { held = false; if (!paused) holdT = setTimeout(() => { held = true; setPaused(true); }, 280); });
        ['pointerup', 'pointercancel', 'pointerleave'].forEach((e) => b.addEventListener(e, () => { clearTimeout(holdT); if (held) setPaused(false); }));
        b.addEventListener('click', (e) => { if (held) { held = false; e.stopImmediatePropagation(); } }, true);
        b.addEventListener('contextmenu', (e) => e.preventDefault());
    });
    track.addEventListener('click', (e) => {
        const b = e.target.closest('[data-act]');
        if (!b) return;
        if (b.dataset.act === 'again') { setPaused(false); show(1); }
        if (b.dataset.act === 'save') saveCard(b);
    });
    document.addEventListener('keydown', (e) => {
        const onButton = e.target.closest && e.target.closest('button, a');
        if (e.key === 'ArrowRight') forward();
        else if (e.key === 'ArrowLeft') back();
        else if (e.key === ' ' && !onButton) { e.preventDefault(); setPaused(!paused); }
        else if (e.key === 'Escape') location.href = $('wr-close').href;
    });
    document.addEventListener('visibilitychange', () => { if (document.hidden) setPaused(true); });

    function dropMap() {
        // No WebGL, or no map library: the trips are still told on the next slide.
        const i = slides.findIndex((s) => s.map);
        if (i < 0) return;
        const here = idx === i;
        slides[i].el.remove(); slides.splice(i, 1);
        if (idx > i) idx--;
        mapPlay = null; place(); layTrails();
        if (here) show(i); else bars();
    }
    function startMap(d) {
        const s = slides.find((x) => x.map);
        if (!s) return;
        const basemap = JSON.parse($('wr-basemap').textContent);
        const m = WrappedMap(s.el, { journey: d.journey, photos: d.photos, basemap, unit: d.unit, year: YEAR, calm, world: root.dataset.world });
        mapPlay = m;
        m.load(root.dataset.maplibre).catch((e) => { console.warn('Wrapped map unavailable', e); dropMap(); });
    }

    // The year is counted on the server in the background: 202 means ask again shortly.
    let tries = 0;
    const load = () => fetch(root.dataset.api, { credentials: 'same-origin', headers: { Accept: 'application/json' } }).then((r) => {
        if (r.status === 202 && tries++ < 240) return new Promise((ok) => setTimeout(ok, 2500)).then(load);
        if (!r.ok) throw new Error(r.status);
        return r.json();
    });
    const shapes = fetch(root.dataset.world).then((r) => r.json()).then((w) => { world = w; }).catch(() => {});
    const fonts = document.fonts ? Promise.all(['800 40px Fraunces', '700 20px "IBM Plex Sans"'].map((f) => document.fonts.load(f))).catch(() => {}) : null;

    relayout(); place(); bars();
    setTimeout(() => drawTrail(slides[0]), 200);
    requestAnimationFrame(frame);
    Promise.all([load(), shapes, fonts]).then(([d]) => {
        if (d.empty) emptyYear(); else build(d);
        place(); relayout(); bars();
        slides.forEach((s, i) => { s.el.inert = i !== idx; });
        startMap(d);
        $('wr-status').textContent = d.empty ? 'Nothing to show yet.' : (d.name ? 'Ready when you are, ' + d.name + '.' : 'Ready when you are.');
        data = d; elapsed = 0;
        slides[1].el.classList.add('near');
        const jump = new URLSearchParams(location.search).get('at');
        const to = jump === 'map' ? slides.findIndex((s) => s.map) : -1;
        if (to > 0) show(to);
    }).catch((e) => {
        console.error(e);
        const p = $('wr-status');
        p.innerHTML = 'Your year could not be counted just now. <button type="button" class="wr-btn wr-act" style="margin-top:14px">Try again</button>';
        p.querySelector('button').addEventListener('click', () => location.reload());
    });
})();
