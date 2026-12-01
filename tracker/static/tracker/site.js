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
