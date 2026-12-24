package com.roamly.tracking

/** One of Android's usage events, reduced to what [AppUse.tally] needs. */
data class UseEvent(val time: Long, val type: Int, val pkg: String, val cls: String)

/** What was open when the last stretch ended, so the next one starts where it
 *  stopped. Entries are "package/class". */
data class UseState(
    val front: Set<String> = emptySet(),
    val services: Set<String> = emptySet(),
    /** Paused but not yet stopped: their late STOPPED must not close a newer
     *  activity of the same class. */
    val paused: Set<String> = emptySet(),
    val screenOn: Boolean = true,
)

data class AppTime(val screenMs: Long, val serviceMs: Long)

data class UseTally(val apps: Map<String, AppTime>, val end: UseState)

/**
 * Turns Android's usage events into time per app (battery logging's "Include
 * other apps"). Pure, so it is tested without a phone.
 */
object AppUse {
    // UsageEvents.Event constants, spelled out: some are newer than minSdk.
    const val RESUMED = 1
    const val PAUSED = 2
    const val SCREEN_ON = 15
    const val SCREEN_OFF = 16
    const val SERVICE_START = 19
    const val SERVICE_STOP = 20
    const val STOPPED = 23
    const val SHUTDOWN = 26
    const val STARTUP = 27

    /** Android keeps events for only a few days, so an older stretch can not be read back in full. */
    const val MAX_LOOKBACK_MS = 3 * 86_400_000L

    private fun pkgOf(key: String) = key.substringBefore('/')

    /**
     * Time per app from [from] to [to], given what was open at [from]. An app
     * counts as on screen while any of its activities is resumed and the screen
     * is on; two apps side by side both count. Something still open at [to] is
     * counted up to there and carried on in [UseTally.end].
     */
    fun tally(events: List<UseEvent>, start: UseState, from: Long, to: Long): UseTally {
        val front = start.front.toMutableSet()
        val services = start.services.toMutableSet()
        val paused = start.paused.toMutableSet()
        var screenOn = start.screenOn
        val screenMs = HashMap<String, Long>()
        val serviceMs = HashMap<String, Long>()
        var at = from

        fun advance(t: Long) {
            val next = t.coerceIn(at, maxOf(at, to))
            val ms = next - at
            at = next
            if (ms <= 0L) return
            if (screenOn) front.mapTo(HashSet(), ::pkgOf).forEach { screenMs[it] = (screenMs[it] ?: 0L) + ms }
            services.mapTo(HashSet(), ::pkgOf).forEach { serviceMs[it] = (serviceMs[it] ?: 0L) + ms }
        }

        for (e in events.sortedBy { it.time }) {
            if (e.time < from || e.time >= to) continue
            advance(e.time)
            val key = "${e.pkg}/${e.cls}"
            when (e.type) {
                RESUMED -> { front += key; screenOn = true }
                PAUSED -> { front -= key; paused += key }
                // Normally follows PAUSED, and is then only a late echo of it.
                STOPPED -> if (!paused.remove(key)) front -= key
                SCREEN_ON -> screenOn = true
                SCREEN_OFF -> screenOn = false
                SERVICE_START -> services += key
                SERVICE_STOP -> services -= key
                SHUTDOWN, STARTUP -> { front.clear(); services.clear(); paused.clear() }
            }
        }
        advance(to)

        val apps = (screenMs.keys + serviceMs.keys).associateWith { AppTime(screenMs[it] ?: 0L, serviceMs[it] ?: 0L) }
        return UseTally(apps, UseState(front, services, paused, screenOn))
    }

    /** The package to put a uid's data under. Play Services shares its uid with a
     *  small helper package; any other shared uid names no single app. */
    fun ownerOf(packages: List<String>): String? =
        packages.singleOrNull() ?: PLAY_SERVICES.takeIf { it in packages }

    private const val PLAY_SERVICES = "com.google.android.gms"

    /**
     * Whether the phone's clock was set since the last snapshot. Android then moves
     * every event it has kept by the same amount, so reading on from the old time
     * would count earlier use a second time. [offset] is wall clock minus time since
     * boot, so it only compares within one boot; small corrections are ignored.
     */
    fun clockMoved(lastOffset: Long, offset: Long, sameBoot: Boolean): Boolean =
        sameBoot && kotlin.math.abs(offset - lastOffset) > CLOCK_TOLERANCE_MS

    private const val CLOCK_TOLERANCE_MS = 60_000L

    /** The finished data blocks after [since]: Android counts data per app in blocks
     *  of [NET_BLOCK_MS], and leaves an unfinished one out of a query. Null when none
     *  is due yet. Also bounded, like the events. */
    fun netSpan(since: Long, now: Long): LongRange? {
        val end = Math.floorDiv(now - NET_SETTLE_MS, NET_BLOCK_MS) * NET_BLOCK_MS
        val begin = maxOf(since, Math.floorDiv(now - MAX_LOOKBACK_MS, NET_BLOCK_MS) * NET_BLOCK_MS)
        return if (begin < end) begin..end else null
    }

    /** The first block boundary at or after [now]: data from before consent is never read. */
    fun nextBlock(now: Long): Long = -Math.floorDiv(-now, NET_BLOCK_MS) * NET_BLOCK_MS

    const val NET_BLOCK_MS = 2 * 3_600_000L
    /** Android writes a finished block out a little later. */
    private const val NET_SETTLE_MS = 15 * 60_000L
}
