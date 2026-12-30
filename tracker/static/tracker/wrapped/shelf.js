/* Roamly Wrapped, the shelf of years: draws a year's own trips across its
   poster. A year that has not been counted yet gets a plain trail instead. */
(function () {
    'use strict';
    const src = document.getElementById('wsh-data');
    const years = src ? JSON.parse(src.textContent) : {};
    const R = Math.PI / 180, NS = 'http://www.w3.org/2000/svg';
    const calm = matchMedia('(prefers-reduced-motion: reduce)').matches || document.documentElement.dataset.motion === 'calm';

    // Mercator, longitudes kept continuous from the first point so that a
    // flight over the date line stays one line.
    function project(lines) {
        let ref = null;
        return lines.map((ln) => (ln.length === 2 ? arc(ln[0], ln[1]) : ln).map((p) => {
            let lon = p[0];
            if (ref !== null) { while (lon - ref > 180) lon -= 360; while (lon - ref < -180) lon += 360; }
            ref = lon;
            return [lon * R, -Math.log(Math.tan(Math.PI / 4 + Math.max(-80, Math.min(80, p[1])) * R / 2))];
        }));
    }
    function arc(a, b) {
        const v = (p) => [Math.cos(p[1] * R) * Math.cos(p[0] * R), Math.cos(p[1] * R) * Math.sin(p[0] * R), Math.sin(p[1] * R)];
        const p = v(a), q = v(b), w = Math.acos(Math.max(-1, Math.min(1, p[0] * q[0] + p[1] * q[1] + p[2] * q[2])));
        if (w < 0.02) return [a, b];
        const out = [];
        for (let i = 0; i <= 40; i++) {
            const k1 = Math.sin((1 - i / 40) * w) / Math.sin(w), k2 = Math.sin(i / 40 * w) / Math.sin(w), s = [0, 1, 2].map((j) => p[j] * k1 + q[j] * k2);
            out.push([Math.atan2(s[1], s[0]) / R, Math.asin(s[2]) / R]);
        }
        return out;
    }
    function add(svg, tag, attrs) { const n = document.createElementNS(NS, tag); Object.keys(attrs).forEach((k) => n.setAttribute(k, attrs[k])); svg.append(n); return n; }

    function draw(el) {
        const svg = el.querySelector('.wsh-lines'), W = el.clientWidth, H = el.clientHeight, big = el.classList.contains('wsh-hero');
        svg.replaceChildren();
        svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
        const lines = (years[el.dataset.year] || []).filter((l) => l.length > 1);
        const stroke = big ? Math.max(5, W / 170) : Math.max(4, W / 58);
        const paths = [];
        if (lines.length) {
            const pts = project(lines), all = pts.flat();
            const x0 = Math.min(...all.map((p) => p[0])), x1 = Math.max(...all.map((p) => p[0])), y0 = Math.min(...all.map((p) => p[1])), y1 = Math.max(...all.map((p) => p[1]));
            // The part of the poster the words leave free.
            const box = big && W > 700 ? [W * 0.57, H * 0.12, W * 0.94, H * 0.88] : big ? [W * 0.1, H * 0.07, W * 0.9, H * 0.36] : [W * 0.1, H * 0.4, W * 0.9, H * 0.73];
            const k = Math.min((box[2] - box[0]) / (x1 - x0 || 1e-6), (box[3] - box[1]) / (y1 - y0 || 1e-6));
            const at = (p) => [(box[0] + box[2]) / 2 + (p[0] - (x0 + x1) / 2) * k, (box[1] + box[3]) / 2 + (p[1] - (y0 + y1) / 2) * k];
            pts.forEach((ln) => paths.push('M' + ln.map((p) => at(p).map((v) => v.toFixed(1)).join(' ')).join('L')));
        } else {
            const y = big ? 0.3 : 0.56, r = Math.min(W, H) * (big ? 0.13 : 0.15), cx = W * (big && W > 700 ? 0.72 : 0.6), cy = H * y, b = cy + r;
            paths.push('M-20 ' + (b + r * 0.7) + 'C' + cx * 0.5 + ' ' + (b + r * 0.6) + ' ' + (cx - r * 0.8) + ' ' + b + ' ' + cx + ' ' + b
                + 'A' + r + ' ' + r + ' 0 1 0 ' + (cx - 0.1) + ' ' + b + 'C' + (cx + r) + ' ' + b + ' ' + W * 0.85 + ' ' + (b - r * 0.5) + ' ' + (W + 20) + ' ' + (b - r * 0.7));
        }
        paths.forEach((d) => {
            const p = add(svg, 'path', { d, 'stroke-width': stroke });
            if (calm || el.dataset.drawn) return;
            const len = p.getTotalLength();
            p.style.strokeDasharray = len + ' ' + (len + 20); p.style.strokeDashoffset = len;
            p.getBoundingClientRect(); p.style.strokeDashoffset = 0;
        });
        el.dataset.drawn = 1;
    }
    const arts = [...document.querySelectorAll('.wsh-art, .wsh-hero')];
    // Each poster draws itself when it is first seen.
    const seen = new IntersectionObserver((es) => es.forEach((e) => { if (e.isIntersecting) { seen.unobserve(e.target); draw(e.target); } }), { threshold: 0.2 });
    arts.forEach((a) => seen.observe(a));
    let t = 0, w = innerWidth;
    addEventListener('resize', () => { if (innerWidth === w) return; w = innerWidth; clearTimeout(t); t = setTimeout(() => arts.forEach((a) => a.dataset.drawn && draw(a)), 150); });
})();
