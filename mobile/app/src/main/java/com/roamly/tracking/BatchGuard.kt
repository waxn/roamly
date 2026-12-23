package com.roamly.tracking

/**
 * Notices when asking for batches costs points, and stops asking for a while.
 *
 * With a batch window the backup alarm waits a whole window before it calls the stream
 * silent. That is right when each window brings a full set of fixes, and wrong when a phone
 * thins them out instead: one fix a minute keeps the stream looking alive and leaves one point
 * a minute. So the fixes' own times are counted. Too few over [WINDOWS] windows, with more
 * than one long gap among them, and the stream goes back to per-fix delivery, where the alarm
 * steps in after 15 s. A single gap is an ordinary outage (a lift, a tunnel) and is left alone.
 *
 * Counts every fix the stream delivers, saved or not: an inaccurate fix is no sign of thinning.
 * Pure; the caller supplies the clock.
 */
class BatchGuard {
    private var armedAtMs = 0L
    private var intervalMs = 0L
    private var batchMs = 0L
    private var lastFixMs = 0L

    private class Fix(val atMs: Long, val afterLongGap: Boolean)
    private val fixes = ArrayDeque<Fix>()

    private var holdUntilMs = 0L
    private var nextHoldMs = FIRST_HOLD_MS

    /** A stream was armed: start counting afresh. [batchMs] is what it will really hold. */
    @Synchronized
    fun armed(nowMs: Long, intervalMs: Long, batchMs: Long) {
        armedAtMs = nowMs
        this.intervalMs = intervalMs
        this.batchMs = batchMs
        lastFixMs = nowMs
        fixes.clear()
        if (nowMs >= holdUntilMs) holdUntilMs = 0L
    }

    @Synchronized
    fun mayBatch(nowMs: Long): Boolean = nowMs >= holdUntilMs

    /** The stream runs unbatched because of this guard, and it is time to try again. */
    @Synchronized
    fun retryDue(nowMs: Long): Boolean = holdUntilMs != 0L && nowMs >= holdUntilMs

    /**
     * Count one fix by the time it was taken. True when the stream has just proved too thin:
     * re-arm it without a batch window. Fixes come in order, so everything before [fixMs] has
     * already been counted and a batch still being held never looks like a gap.
     */
    @Synchronized
    fun onFix(fixMs: Long, nowMs: Long): Boolean {
        if (batchMs <= 0L || intervalMs <= 0L || !mayBatch(nowMs)) return false
        if (fixMs <= lastFixMs) return false  // a repeat, or cached from before this stream
        fixes.addLast(Fix(fixMs, afterLongGap = (fixMs - lastFixMs) * 2 > intervalMs * 3))
        lastFixMs = fixMs
        val spanMs = batchMs * WINDOWS
        while (fixes.first().atMs <= fixMs - spanMs) fixes.removeFirst()
        if (fixMs - armedAtMs < spanMs) return false
        val thin = fixes.size * 3 < spanMs / intervalMs * 2 && fixes.count { it.afterLongGap } >= 2
        if (!thin) {
            nextHoldMs = FIRST_HOLD_MS
            return false
        }
        holdUntilMs = nowMs + nextHoldMs
        nextHoldMs = minOf(nextHoldMs * 2, MAX_HOLD_MS)
        return true
    }

    companion object {
        const val WINDOWS = 2
        /** Each new try can cost a couple of sparse minutes, so repeated failures wait longer. */
        const val FIRST_HOLD_MS = 30 * 60_000L
        const val MAX_HOLD_MS = 4 * 60 * 60_000L
    }
}
