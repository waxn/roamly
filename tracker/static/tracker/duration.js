/* Compact human durations: years, months, days, hours, minutes.
 *
 * Browser twin of tracker/duration_fmt.py (tests/test_duration_fmt.py runs both
 * over the same vectors). Break the span into y / mo / d / h / m, drop the zero
 * units and keep the two largest: "2y 3mo", "5d 4h", "3h 20m", "45m". The last unit
 * is floored. A year is 365.25 days, a month a twelfth of that. Under a minute is
 * "<1m"; zero, negative or unusable input is "0m".
 *
 *   RoamlyDuration.format(seconds) -> string
 */
(function (root) {
    'use strict';
    var UNITS = [['y', 31557600], ['mo', 2629800], ['d', 86400], ['h', 3600], ['m', 60]];

    function format(seconds) {
        var s = Math.floor(Number(seconds));
        if (!isFinite(s) || s <= 0) return '0m';
        if (s < 60) return '<1m';
        var parts = [];
        for (var i = 0; i < UNITS.length; i++) {
            var size = UNITS[i][1];
            var n = Math.floor(s / size);
            s -= n * size;
            if (n) {
                parts.push(n + UNITS[i][0]);
                if (parts.length === 2) break;
            }
        }
        return parts.join(' ');
    }

    var api = { format: format };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    root.RoamlyDuration = api;
})(typeof window !== 'undefined' ? window : globalThis);
