/* The public activity link: loads the one payload the token opens and hands it to
   RoamlyActivityView. Holds nothing of the owner's page (activity-page.js). */
(function () {
    'use strict';
    const token = document.getElementById('av').dataset.token;
    const view = window.RoamlyActivityView.create({ basemaps: [], storeKey: 'roamly_share_base' });
    function failed(text) {
        document.getElementById('av-title').textContent = text;
        document.getElementById('av-stats').hidden = true;
        document.getElementById('av-dock').hidden = true;
    }
    fetch(`/api/share/activity/${encodeURIComponent(token)}/`, { credentials: 'omit', cache: 'no-store' })
        .then(async r => {
            const d = await r.json().catch(() => ({}));
            if (!r.ok) { failed(d.error || 'This activity could not be loaded.'); return; }
            const a = d.activity, [y, m, day] = a.date.split('-').map(Number);
            // The date as it was there, whatever the viewer's own time zone is.
            a.when = new Date(y, m - 1, day).toLocaleDateString([], { dateStyle: 'full' });
            if (!a.ready) a.computed_at = null;
            view.renderActivity(a);
            view.renderPhotos(d.photos);
            view.renderTrack(d.track);
        })
        .catch(() => failed('This activity could not be loaded. Check your connection and reload the page.'));
})();
