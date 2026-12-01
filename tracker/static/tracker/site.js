/* Roamly public site behaviour (landing + quickstart). Everything here is an
 * enhancement: with scripts off the page still reads and every link works. */
(function () {
  'use strict';
  var root = document.documentElement;
  root.classList.add('js');

  // ── header menu on small screens ──
  var top = document.querySelector('.top');
  var btn = document.querySelector('.menu-btn');
  if (top && btn) {
    btn.addEventListener('click', function () {
      var open = top.classList.toggle('open');
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && top.classList.contains('open')) {
        top.classList.remove('open');
        btn.setAttribute('aria-expanded', 'false');
        btn.focus();
      }
    });
  }

  // ── copy buttons: [data-copy="<id of the element holding the text>"] ──
  var live = document.getElementById('copy-status');
  function say(msg) { if (live) { live.textContent = ''; setTimeout(function () { live.textContent = msg; }, 20); } }
  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    return ok;
  }
  document.querySelectorAll('[data-copy]').forEach(function (b) {
    var label = b.textContent;
    b.addEventListener('click', function () {
      var src = document.getElementById(b.getAttribute('data-copy'));
      if (!src) return;
      var text = src.textContent.replace(/\s+$/, '') + '\n';
      var done = function (ok) {
        b.textContent = ok ? 'Copied' : 'Press Ctrl+C';
        if (ok) b.setAttribute('data-done', '');
        say(ok ? 'Copied to clipboard' : 'Copy failed. Select the text and copy it by hand.');
        setTimeout(function () { b.textContent = label; b.removeAttribute('data-done'); }, 1800);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(fallbackCopy(text)); });
      } else { done(fallbackCopy(text)); }
    });
  });

  // ── "Download docker-compose.yml": builds the file from the panel text ──
  document.querySelectorAll('[data-download]').forEach(function (a) {
    var src = document.getElementById(a.getAttribute('data-download'));
    if (!src || !window.Blob || !window.URL) { a.hidden = true; return; }
    a.hidden = false;
    a.addEventListener('click', function () {
      var blob = new Blob([src.textContent.replace(/\s+$/, '') + '\n'], { type: 'text/yaml' });
      a.href = URL.createObjectURL(blob);
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 4000);
    });
  });

  // ── hero legend: show the distance in the unit the app is set to ──
  var imperial = false;
  try { imperial = localStorage.getItem('roamly_speed_unit') === 'mph'; } catch (e) { /* storage blocked */ }
  document.querySelectorAll('[data-meters]').forEach(function (el) {
    var m = +el.getAttribute('data-meters');
    if (!isFinite(m)) return;
    el.textContent = Math.round(imperial ? m / 1609.344 : m / 1000).toLocaleString();
  });
  document.querySelectorAll('[data-count]').forEach(function (el) {
    var n = +el.getAttribute('data-count');
    if (isFinite(n)) el.textContent = n.toLocaleString();
  });
  document.querySelectorAll('[data-distance-unit]').forEach(function (el) { el.textContent = imperial ? 'mi tracked' : 'km tracked'; });

  // ── landing: the Timeline miniature. Choosing a day shows its route (which
  //    redraws, since the draw animation restarts when the group is shown) and
  //    announces the day in the caption. The server renders day 0 selected. ──
  document.querySelectorAll('[data-ch-demo]').forEach(function (demo) {
    var days = demo.querySelectorAll('[data-ch-day]');
    var cap = demo.querySelector('[data-ch-cap]');
    days.forEach(function (b) {
      b.addEventListener('click', function () {
        var id = b.getAttribute('data-ch-day');
        days.forEach(function (o) { o.setAttribute('aria-pressed', o === b ? 'true' : 'false'); });
        demo.querySelectorAll('[data-ch-route]').forEach(function (g) {
          g.classList.toggle('is-on', g.getAttribute('data-ch-route') === id);
        });
        if (cap) cap.textContent = b.getAttribute('data-cap') || '';
      });
    });
  });

  // ── landing: the sample year on the atlas. Country outlines come from the
  //    same-origin world-countries.json (path in data-geo, since the static
  //    storage hashes file names); land is drawn once to an offscreen canvas
  //    and only the route is redrawn per frame. The year plays once on load
  //    (never under reduced motion, which shows the whole year at once); the
  //    range input scrubs it and the button plays or pauses it. Every trip
  //    and figure is invented. ?yearday=N parks it on day N (for screenshots). ──
  document.querySelectorAll('[data-year]').forEach(function (fig) {
    var cv = fig.querySelector('.lp-atlas-canvas');
    var bars = fig.querySelector('.lp-scrub-bars');
    var range = fig.querySelector('[data-y-range]');
    var play = fig.querySelector('[data-y-play]');
    if (!cv || !cv.getContext || !range) return;
    var el = function (k) { return fig.querySelector('[data-y-' + k + ']'); };
    var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
    var mi = false;
    try { mi = localStorage.getItem('roamly_speed_unit') === 'mph'; } catch (e) { /* storage blocked */ }
    var UNIT = mi ? 'mi' : 'km', PER = mi ? 1.609344 : 1;

    var P = {
      home: ['Amsterdam', 'Netherlands', 4.90, 52.37], ber: ['Berlin', 'Germany', 13.40, 52.52],
      lis: ['Lisbon', 'Portugal', -9.14, 38.72], opo: ['Porto', 'Portugal', -8.61, 41.15],
      par: ['Paris', 'France', 2.35, 48.86], ham: ['Hamburg', 'Germany', 9.99, 53.55],
      cph: ['Copenhagen', 'Denmark', 12.57, 55.68], osl: ['Oslo', 'Norway', 10.75, 59.91],
      bgo: ['Bergen', 'Norway', 5.32, 60.39], ath: ['Athens', 'Greece', 23.73, 37.98],
      nax: ['Naxos', 'Greece', 25.38, 37.10], edi: ['Edinburgh', 'United Kingdom', -3.19, 55.95],
      muc: ['Munich', 'Germany', 11.58, 48.14], vie: ['Vienna', 'Austria', 16.37, 48.21]
    };
    // [day of year, from, to, g(round) | a(ir)]
    var LEGS = [[45, 'home', 'ber', 'g'], [48, 'ber', 'home', 'g'], [70, 'home', 'lis', 'a'], [75, 'lis', 'opo', 'g'],
      [77, 'opo', 'home', 'a'], [141, 'home', 'par', 'g'], [144, 'par', 'home', 'g'], [170, 'home', 'ham', 'g'],
      [171, 'ham', 'cph', 'g'], [173, 'cph', 'osl', 'g'], [176, 'osl', 'bgo', 'g'], [180, 'bgo', 'home', 'a'],
      [216, 'home', 'ath', 'a'], [219, 'ath', 'nax', 'g'], [225, 'nax', 'ath', 'g'], [226, 'ath', 'home', 'a'],
      [282, 'home', 'edi', 'a'], [286, 'edi', 'home', 'a'], [353, 'home', 'muc', 'g'], [355, 'muc', 'vie', 'g'],
      [360, 'vie', 'home', 'a']];
    var MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
    var seed = 7;
    function rnd() { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; }
    function hav(a, b) {
      var r = Math.PI / 180, dl = (b[3] - a[3]) * r, dg = (b[2] - a[2]) * r;
      var h = Math.sin(dl / 2) * Math.sin(dl / 2) + Math.cos(a[3] * r) * Math.cos(b[3] * r) * Math.sin(dg / 2) * Math.sin(dg / 2);
      return 12742 * Math.asin(Math.sqrt(h));
    }
    // per-day location, distance and running totals
    var DAYS = [], loc = 'home', li = 0, cum = 0;
    for (var d = 0; d < 365; d++) {
      var km = (d % 7 === 5 || d % 7 === 6) ? 4 + rnd() * 16 : 1.5 + rnd() * 9;
      while (li < LEGS.length && LEGS[li][0] === d) {
        km += hav(P[LEGS[li][1]], P[LEGS[li][2]]) * (LEGS[li][3] === 'g' ? 1.2 : 1);
        loc = LEGS[li][2]; li++;
      }
      cum += km;
      DAYS.push({ loc: loc, km: km, cum: cum });
    }
    var MAXKM = 0;
    DAYS.forEach(function (x) { MAXKM = Math.max(MAXKM, Math.log(1 + x.km)); });
    // a wobble per ground leg, so roads do not look ruled
    LEGS.forEach(function (l) { l.w = [(rnd() - 0.5) * 2, (rnd() - 0.5) * 2]; });

    // projection: Mercator, fitted so the route sits clear of the cards
    var W = 0, H = 0, dpr = 1, k = 1, ox = 0, oy = 0, land = null, geo = null, phone = false;
    function my(lat) { return Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360)); }
    function pr(lon, lat) { return [ox + lon * Math.PI / 180 * k, oy - my(lat) * k]; }
    function fit() {
      var r = cv.getBoundingClientRect();
      W = r.width; H = r.height; dpr = Math.min(window.devicePixelRatio || 1, 2);
      cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
      phone = W < 600;
      var bx = phone ? [16, W - 16, 16, H - 84] : [W * 0.24, W * 0.76, H * 0.07, H - 104];
      var x0 = -10 * Math.PI / 180, x1 = 26 * Math.PI / 180, y0 = my(61.5), y1 = my(36.5);
      k = Math.min((bx[1] - bx[0]) / (x1 - x0), (bx[3] - bx[2]) / (y0 - y1));
      ox = (bx[0] + bx[1]) / 2 - k * (x0 + x1) / 2;
      oy = (bx[2] + bx[3]) / 2 + k * (y0 + y1) / 2;
      drawLand();
    }
    function css(name, fb) { var v = getComputedStyle(fig).getPropertyValue(name).trim(); return v || fb; }
    function drawLand() {
      land = document.createElement('canvas'); land.width = cv.width; land.height = cv.height;
      var g = land.getContext('2d'); g.scale(dpr, dpr);
      g.fillStyle = css('--sea', '#d5dfe0'); g.fillRect(0, 0, W, H);
      if (!geo) return;
      g.fillStyle = css('--land', '#fbfaf5'); g.strokeStyle = css('--land-line', '#c3c8c0'); g.lineWidth = 0.7; g.lineJoin = 'round';
      geo.forEach(function (polys) {
        g.beginPath();
        polys.forEach(function (ring) {
          ring.forEach(function (c, i) { var p = pr(c[0], c[1]); if (i) g.lineTo(p[0], p[1]); else g.moveTo(p[0], p[1]); });
          g.closePath();
        });
        g.fill('evenodd'); g.stroke();
      });
    }
    function legPts(l) {
      var a = pr(P[l[1]][2], P[l[1]][3]), b = pr(P[l[2]][2], P[l[2]][3]);
      var dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1, nx = -dy / len, ny = dx / len, pts = [];
      for (var i = 0; i <= 24; i++) {
        var t = i / 24, bend = l[3] === 'a' ? Math.sin(Math.PI * t) * len * 0.16
          : (Math.sin(Math.PI * t) * l.w[0] * 0.07 + Math.sin(3 * Math.PI * t) * l.w[1] * 0.035) * len;
        pts.push([a[0] + dx * t + nx * bend, a[1] + dy * t + ny * bend]);
      }
      return pts;
    }
    function stroke(g, pts, upto) {
      var n = Math.max(1, Math.floor(upto * 24));
      g.beginPath(); g.moveTo(pts[0][0], pts[0][1]);
      for (var i = 1; i <= n; i++) g.lineTo(pts[i][0], pts[i][1]);
      var f = upto * 24 - n;
      if (n < 24 && f > 0) g.lineTo(pts[n][0] + (pts[n + 1][0] - pts[n][0]) * f, pts[n][1] + (pts[n + 1][1] - pts[n][1]) * f);
      g.stroke();
    }
    var day = 364;
    function draw() {
      var g = cv.getContext('2d');
      g.setTransform(1, 0, 0, 1, 0, 0);
      if (land) g.drawImage(land, 0, 0);
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.lineCap = 'round'; g.lineJoin = 'round';
      var trail = css('--trail', '#e05a1e'), ink = css('--ink', '#15191a'), card = css('--card', '#fffffc');
      var seen = { home: 1 };
      LEGS.forEach(function (l) {
        if (l[0] > day) return;
        var t = Math.min(1, (day - l[0]) / 0.9 + 0.001), pts = legPts(l);
        if (l[3] === 'a') {
          g.setLineDash([2, 5]); g.globalAlpha = 0.6; g.strokeStyle = ink; g.lineWidth = 1.3; stroke(g, pts, t); g.setLineDash([]); g.globalAlpha = 1;
        } else {
          g.strokeStyle = card; g.lineWidth = 6; stroke(g, pts, t);
          g.strokeStyle = trail; g.lineWidth = 2.6; stroke(g, pts, t);
        }
        if (t >= 1) seen[l[2]] = 1;
      });
      var here = DAYS[Math.floor(day)].loc;
      g.font = '500 ' + (phone ? 10 : 12) + 'px "IBM Plex Sans", system-ui, sans-serif';
      Object.keys(seen).forEach(function (id) {
        var p = pr(P[id][2], P[id][3]), big = id === 'home';
        g.beginPath(); g.arc(p[0], p[1], big ? 5.5 : 3.8, 0, 7);
        g.fillStyle = ink; g.fill(); g.lineWidth = 2; g.strokeStyle = card; g.stroke();
        if (!phone || big || id === here) {
          g.lineWidth = 3.5; g.strokeStyle = card; g.strokeText(P[id][0], p[0] + 9, p[1] + 4);
          g.fillStyle = ink; g.fillText(P[id][0], p[0] + 9, p[1] + 4);
        }
      });
      var c = pr(P[here][2], P[here][3]);
      g.beginPath(); g.arc(c[0], c[1], 13, 0, 7); g.fillStyle = 'rgba(224,90,30,.18)'; g.fill();
      g.beginPath(); g.arc(c[0], c[1], 6.5, 0, 7); g.fillStyle = trail; g.fill(); g.lineWidth = 2.5; g.strokeStyle = card; g.stroke();
      drawBars();
      text();
    }
    function drawBars() {
      if (!bars) return;
      var r = bars.getBoundingClientRect(); if (!r.width) return;
      bars.width = Math.round(r.width * dpr); bars.height = Math.round(r.height * dpr);
      var g = bars.getContext('2d'); g.scale(dpr, dpr);
      var bw = r.width / 365, ink = css('--ink', '#15191a'), mute = css('--rule-2', '#bdbbb1');
      for (var i = 0; i < 365; i++) {
        var h = Math.max(2, Math.log(1 + DAYS[i].km) / MAXKM * (r.height - 4));
        g.fillStyle = i <= day ? ink : mute;
        g.fillRect(i * bw, r.height - h, Math.max(1, bw - 0.6), h);
      }
    }
    function fmt(n) { return Math.round(n / PER).toLocaleString(); }
    function text() {
      var i = Math.floor(day), x = DAYS[i], dt = new Date(Date.UTC(2025, 0, 1 + i)), p = P[x.loc];
      var by = {}, ctry = {};
      for (var j = 0; j <= i; j++) { var o = DAYS[j].loc; by[o] = (by[o] || 0) + 1; ctry[P[o][1]] = 1; }
      var top = Object.keys(by).sort(function (a, b) { return by[b] - by[a]; }).slice(0, 4);
      el('num').textContent = dt.getUTCDate();
      el('month').textContent = MONTHS[dt.getUTCMonth()];
      el('where').textContent = x.loc === 'home' ? 'Home, Amsterdam' : p[0] + ', ' + p[1];
      el('km').textContent = (x.km / PER).toFixed(1) + ' ' + UNIT + ' that day';
      el('total').textContent = fmt(x.cum);
      el('unit').textContent = UNIT;
      el('countries').textContent = Object.keys(ctry).length;
      el('places').textContent = Object.keys(by).length;
      el('list').innerHTML = top.map(function (id) { return '<li><span>' + P[id][0] + '</span><b>' + by[id] + ' d</b></li>'; }).join('');
      range.value = i;
      range.setAttribute('aria-valuetext', dt.getUTCDate() + ' ' + MONTHS[dt.getUTCMonth()] + ', ' + p[0] + ', ' + fmt(x.cum) + ' ' + UNIT + ' so far');
    }

    // playback
    var raf = 0, t0 = 0, from = 0, SPAN = 9000;
    function setPlaying(on) {
      if (!play) return;
      if (on) { play.setAttribute('data-playing', ''); play.setAttribute('aria-label', 'Pause the sample year'); }
      else { play.removeAttribute('data-playing'); play.setAttribute('aria-label', 'Play the sample year'); }
    }
    function stop() { cancelAnimationFrame(raf); raf = 0; setPlaying(false); }
    function tick(now) {
      if (!t0) t0 = now;
      day = Math.min(364, from + (now - t0) / SPAN * 364);
      draw();
      if (day < 364) raf = requestAnimationFrame(tick); else stop();
    }
    function start() {
      from = day >= 364 ? 0 : day; t0 = 0; setPlaying(true);
      cancelAnimationFrame(raf); raf = requestAnimationFrame(tick);
    }
    range.addEventListener('input', function () { stop(); day = +range.value; draw(); });
    if (play) {
      play.hidden = false;
      play.addEventListener('click', function () { if (raf) stop(); else start(); });
    }
    var resizeT = 0;
    window.addEventListener('resize', function () { clearTimeout(resizeT); resizeT = setTimeout(function () { fit(); draw(); }, 120); });

    var park = /[?&]yearday=(\d+)/.exec(location.search);
    var url = fig.getAttribute('data-geo');
    fit();
    if (park) { day = Math.min(364, +park[1]); draw(); }
    else if (reduce) { draw(); }
    else { day = 0; draw(); }
    var go = function () {
      if (!url || !window.fetch) { if (!park && !reduce) start(); return; }
      fetch(url).then(function (r) { return r.json(); }).then(function (j) {
        geo = [];
        j.features.forEach(function (f) {
          var gm = f.geometry; if (!gm) return;
          var polys = gm.type === 'Polygon' ? [gm.coordinates] : gm.coordinates;
          polys.forEach(function (rings) {
            var keep = rings[0].some(function (c) { return c[0] > -32 && c[0] < 52 && c[1] > 24 && c[1] < 74; });
            if (keep) geo.push(rings);
          });
        });
        drawLand(); draw();
      }).catch(function () { /* the sea alone still reads */ })
        .then(function () { if (!park && !reduce) setTimeout(start, 600); });
    };
    if (document.readyState === 'complete') go(); else window.addEventListener('load', go);
  });

  // ── landing: the closing date is today in the visitor's own time zone ──
  var tn = document.querySelector('[data-today-num]');
  var ts = document.querySelector('[data-today-sub]');
  if (tn && ts) {
    var now = new Date();
    tn.textContent = now.getDate();
    try { ts.textContent = now.toLocaleDateString('en-GB', { weekday: 'long' }) + ', ' + now.toLocaleDateString('en-GB', { month: 'long' }); } catch (e) { /* keep server text */ }
  }

  // ── latest Android build: size and version, filled in when the server can say ──
  var dl = document.querySelectorAll('[data-apk-version]');
  if (dl.length && window.fetch) {
    fetch('/api/mobile/version/', { headers: { Accept: 'application/json' }, credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (!j || !j.version_name) return;
        var mb = j.size ? (j.size / 1048576).toFixed(0) + ' MB' : '';
        dl.forEach(function (el) {
          el.textContent = 'Version ' + j.version_name + (mb ? ', ' + mb : '') + ', Android 8.0 or newer';
        });
      })
      .catch(function () { /* leave the static text */ });
  }
})();
