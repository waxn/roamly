package com.roamly.tracking

import android.location.Location
import android.util.Log

private const val TAG = "LocationFilter"

// Implied speed above which a fix is treated as a GPS glitch / teleport and dropped.
// 357 m/s ≈ 1285 km/h — faster than an airliner, so anything beyond it between two
// consecutive accepted fixes is a bad jump, not real travel. (Ported from GPSLogger.)
private const val MAX_PLAUSIBLE_SPEED_MPS = 357.0

/** Saved points remembered for [LocationFilter.acceptLate]: over ten minutes at 10 s. */
private const val RECENT_KEPT = 64

/**
 * Rejects fixes that are stale, duplicated, or physically impossible, and de-duplicates
 * fixes that arrive faster than the tracking interval. It **never filters by movement** —
 * a stationary user keeps logging a point every interval on purpose, so dwelling in one
 * place shows up as a dense cluster ("big dot") on the map.
 *
 * Accuracy is **not** rejected here — `acquireBestFix` in the service keeps the most
 * accurate fix it can get within the cycle budget, treating the user's target as an
 * early-stop goal, not a cutoff. The hard accuracy gate ("Discard fixes worse than" in
 * Settings) lives one layer up, in `LocationTrackingService.saveOrDwell` — it discards a
 * fix worse than the target but substitutes a dwell point (last known position) when one
 * is recent enough, so discarding bad fixes doesn't reopen the gaps a naive cutoff here
 * used to cause.
 *
 * **[accept] is a pure check and [commit] is what advances the state**, and they are
 * deliberately separate. When `accept()` also did the advancing as a side effect of
 * returning true, a fix that then failed the accuracy gate in `saveOrDwell` still moved
 * `lastAcceptedTimeMs` to ~now — so the dwell point substituted in its place (stamped now)
 * was immediately rejected by the de-dup window below, and so was every fast retry that
 * followed, since 4 s and 10 s are both inside it. A stretch of poor accuracy therefore
 * recorded *nothing at all* rather than dwelling, which is the opposite of what the dwell
 * fallback exists for. The window now measures from the last point actually **saved**, so
 * a discarded fix costs nothing.
 */
class LocationFilter(
    /** Reject fixes older than this (ms). Set to a couple of intervals by the service so
     *  a just-acquired or post-wake fix isn't dropped for being slightly behind now(). */
    var maxAgeMs: Long = 60_000L,
    /** Drop fixes that arrive closer together in time than this (the tracking
     *  interval). 0 disables de-dup. Purely time-based — no displacement check. */
    var minTimeBetweenMs: Long = 0L,
) {
    /** Extra age a fix may have on arrival, set by the service to the stream's batch window
     *  while the provider is holding fixes back. A batched fix is stamped when produced, so
     *  without this every fix but the newest in a batch would be rejected as stale. */
    @Volatile var batchAllowanceMs: Long = 0L

    /**
     * The actual rejection window, as a fraction of [minTimeBetweenMs].
     *
     * Was 80%. The continuous stream is requested at exactly the interval, so any
     * stream fix arriving even slightly early — 7.9s into a 10s interval — was
     * thrown away for no benefit, inflating the gap percentiles. Worse, the service's
     * retry tiers sat inside the window, so a retry could not produce an accepted fix
     * however healthy the GPS was. 60% still blocks what de-dup exists for (two
     * sources saving the same instant) without punishing honest early fixes.
     */
    private val dedupSlackPercent = 60

    /** The window [accept] rejects inside, so the service can keep its retry cadence
     *  outside it rather than scheduling retries that cannot possibly succeed. */
    @Synchronized
    fun dedupWindowMs(): Long =
        if (minTimeBetweenMs > 0L) minTimeBetweenMs * dedupSlackPercent / 100 else 0L

    private var lastAcceptedTimeMs: Long = 0L
    private var lastAccepted: Location? = null
    /** The points most recently saved, on time or late, for [acceptLate]. */
    private val recent = ArrayDeque<Location>()

    /**
     * Whether [loc] is worth saving. **Pure** — call [commit] once the point is actually
     * persisted. Both the stream callback (on the `RoamlyLocCb` HandlerThread) and the fix
     * cycle (on `Dispatchers.IO`) reach this, hence the lock.
     */
    @Synchronized
    fun accept(loc: Location): Boolean {
        val ageMs = System.currentTimeMillis() - loc.time
        if (ageMs > maxAgeMs + batchAllowanceMs) {
            Log.d(TAG, "Rejected stale fix: age=${ageMs}ms")
            CaptureStats.bump(CaptureStats.Counter.STALE)
            return false
        }
        // Cached/repeat fix: its timestamp is at or before the last one we kept. FusedLocation
        // and getCurrentLocation can hand back a previously-seen fix; never log it twice.
        if (lastAccepted != null && loc.time <= lastAcceptedTimeMs) {
            Log.d(TAG, "Rejected duplicate/older fix: ${loc.time} <= $lastAcceptedTimeMs")
            CaptureStats.bump(CaptureStats.Counter.DUPLICATE)
            return false
        }
        // Teleport guard: a physically impossible jump from the last accepted fix is a
        // GPS glitch. Compare against the previous *accepted* point so jitter that the
        // accuracy gate already passed can't masquerade as thousand-km/h travel.
        lastAccepted?.let { prev ->
            val dtSec = (loc.time - prev.time) / 1000.0
            if (dtSec > 0) {
                val speed = loc.distanceTo(prev) / dtSec
                if (speed > MAX_PLAUSIBLE_SPEED_MPS) {
                    Log.w(TAG, "Rejected teleport: ${speed.toInt()}m/s over ${dtSec}s")
                    CaptureStats.bump(CaptureStats.Counter.TELEPORT)
                    return false
                }
            }
        }
        // Time-based de-dup only (see dedupSlackPercent). Never a distance check —
        // stationary points are kept by design.
        if (minTimeBetweenMs > 0L && lastAcceptedTimeMs > 0L &&
            (loc.time - lastAcceptedTimeMs) < minTimeBetweenMs * dedupSlackPercent / 100
        ) {
            Log.d(TAG, "Rejected fix arriving faster than the interval")
            CaptureStats.bump(CaptureStats.Counter.DEDUP)
            return false
        }
        return true
    }

    /**
     * Record [loc] as the point the next [accept] compares against. Called from `savePoint`
     * *after* the row is persisted, with the location as recorded (drift-resolved), so the
     * de-dup and teleport guards reason about what is actually in the database.
     */
    @Synchronized
    fun commit(loc: Location) {
        lastAcceptedTimeMs = loc.time
        lastAccepted = loc
        remember(loc)
    }

    /** Whether [loc] was taken before the newest saved point, so [accept] would refuse it. */
    @Synchronized
    fun isBehind(loc: Location): Boolean = lastAccepted != null && loc.time < lastAcceptedTimeMs

    /**
     * Whether an out-of-order fix ([isBehind]) is worth saving: it fills a hole of its own in
     * the recent track (see [StreamRules.fillsHole]) and is physically possible next to the
     * points on both sides of it. Pure, like [accept]; follow it with [commitLate].
     */
    @Synchronized
    fun acceptLate(loc: Location): Boolean {
        if (!StreamRules.fillsHole(loc.time, recent.map { it.time }, dedupWindowMs())) {
            CaptureStats.bump(CaptureStats.Counter.DUPLICATE)
            return false
        }
        val before = recent.filter { it.time < loc.time }.maxByOrNull { it.time }
        val after = recent.filter { it.time > loc.time }.minByOrNull { it.time }
        for (near in listOfNotNull(before, after)) {
            val dtSec = kotlin.math.abs(loc.time - near.time) / 1000.0
            if (loc.distanceTo(near) / dtSec > MAX_PLAUSIBLE_SPEED_MPS) {
                CaptureStats.bump(CaptureStats.Counter.TELEPORT)
                return false
            }
        }
        return true
    }

    /** Record a late fix as saved, without moving the newest point backwards. */
    @Synchronized
    fun commitLate(loc: Location) = remember(loc)

    private fun remember(loc: Location) {
        recent.addLast(loc)
        while (recent.size > RECENT_KEPT) recent.removeFirst()
    }

    @Synchronized
    fun reset() {
        lastAcceptedTimeMs = 0L
        lastAccepted = null
        recent.clear()
    }
}
