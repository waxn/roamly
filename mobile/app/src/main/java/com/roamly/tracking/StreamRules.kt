package com.roamly.tracking

/** What the all-day stream is doing, as the backup alarm sees it. */
enum class StreamState {
    /** The stream is supplying this interval's points: the alarm has nothing to do. */
    COVERED,

    /** The stream delivers fixes, but none that could be saved (all worse than the
     *  user's accuracy limit, with no recent good one to dwell on). */
    INACCURATE,

    /** Nothing from the stream for a whole window: it is suspended or dead, and the
     *  alarm cadence has to produce the points itself. */
    SILENT,
}

/**
 * The timing rules that decide between the all-day location stream and the backup
 * alarm. Pure, so they can be tested without a device; `LocationTrackingService`
 * supplies the clock readings.
 */
object StreamRules {

    /** Screen off, the provider may hold fixes this long and deliver them together. */
    const val BATCH_WINDOW_MS = 60_000L

    /**
     * How long the provider may hold fixes back; 0 = deliver each as produced.
     *
     * Screen off only. The fixes are still taken and time-stamped every [intervalMs], so the
     * track is the same; this app is just woken once per window to collect them instead of
     * once per fix (at 10 s: about 1,400 times a day instead of 8,600). Whether the phone's
     * processor also sleeps in between depends on the GPS chip doing the holding; otherwise
     * the location service still wakes for each fix. [BatchGuard] steps in if a phone thins
     * the fixes out instead of holding them. With the screen on
     * the processor is awake anyway and the live map wants each fix at once. An interval
     * that fits less than twice into the window gains nothing from waiting.
     */
    fun batchMs(screenOn: Boolean, intervalMs: Long): Long =
        if (!screenOn && intervalMs * 2 <= BATCH_WINDOW_MS) BATCH_WINDOW_MS else 0L

    /** Fixes handed over together arrive milliseconds apart; the shortest interval is 5 s. */
    fun isNewDelivery(nowMs: Long, previousFixMs: Long): Boolean =
        nowMs - previousFixMs >= 2_000L || nowMs < previousFixMs

    /** Added to the batch window for the backup alarm, so it lands just after a batch. */
    const val BATCH_SLACK_MS = 5_000L

    /** Keeps the backup alarm clear of the freshness boundary itself. */
    const val DEADLINE_SLACK_MS = 500L

    /** How old the stream's newest evidence may be. A batching provider delivers once per
     *  [batchMs], so between deliveries the newest fix is legitimately up to that much older. */
    fun freshWindowMs(intervalMs: Long, batchMs: Long): Long = intervalMs + batchMs

    /**
     * Judge the stream by **its own** deliveries.
     *
     * This used to ask only "was any point saved within the window". Backup, seed and dwell
     * points answer yes to that too, and once batching stretches the window to a minute or
     * more, each backup point silenced the alarm for that long: a dead stream produced one
     * point per window instead of one per alarm period.
     *
     * [lastSaveMs] (a point from anywhere) counts in two narrow cases. While the stream is
     * delivering, a point saved within the last *interval* covers that interval (the stream's
     * own fix was then rightly skipped as too soon). And for one window after [armedAtMs] the
     * stream is still warming up: a screen switch re-arms it, and a point saved moments before
     * does cover the interval in progress.
     */
    fun state(
        nowMs: Long,
        armed: Boolean,
        armedAtMs: Long,
        lastFixMs: Long,
        lastStreamSaveMs: Long,
        lastSaveMs: Long,
        intervalMs: Long,
        batchMs: Long,
    ): StreamState {
        val windowMs = freshWindowMs(intervalMs, batchMs)
        fun within(atMs: Long, ms: Long) = atMs != 0L && nowMs - atMs < ms
        fun recent(atMs: Long) = within(atMs, windowMs)
        return when {
            !armed -> StreamState.SILENT
            recent(lastStreamSaveMs) -> StreamState.COVERED
            recent(armedAtMs) && recent(lastSaveMs) -> StreamState.COVERED
            recent(lastFixMs) && within(lastSaveMs, intervalMs) -> StreamState.COVERED
            recent(lastFixMs) -> StreamState.INACCURATE
            else -> StreamState.SILENT
        }
    }

    /** How long after the stream's newest evidence the backup alarm should look: just past
     *  the point where [state] would stop calling it covered, and never sooner than the
     *  plain alarm cadence ([floorMs]) or, while batching, the next batch. */
    fun deadlineMs(floorMs: Long, intervalMs: Long, batchMs: Long): Long = maxOf(
        if (batchMs > 0L) batchMs + BATCH_SLACK_MS else floorMs,
        freshWindowMs(intervalMs, batchMs) + DEADLINE_SLACK_MS,
    )

    /** Time from [nowMs] until evidence from [evidenceMs] is [deadlineMs] old. Evidence that
     *  is already older falls back to the plain cadence, so a covered interval can never
     *  re-arm the alarm for right now and spin. */
    fun delayUntilDeadline(nowMs: Long, evidenceMs: Long, deadlineMs: Long, floorMs: Long): Long {
        val delay = evidenceMs + deadlineMs - nowMs
        return if (delay > 0L) delay else floorMs
    }

    /** How long to leave it after a burst that found nothing better than the stream. */
    const val BURST_RETRY_MS = 60_000L

    /**
     * Whether to hold back a full-rate GPS burst for now.
     *
     * Indoors the stream can keep delivering fixes that are all worse than the user's limit.
     * The alarm read that as "no points" and ran a burst of up to 10 s, CPU held awake, every
     * 15 s for as long as it lasted, asking the same chip under the same roof. Once a burst
     * has come back without a usable fix, the next waits [BURST_RETRY_MS]. A burst that *did*
     * find one is worth repeating, so then nothing is held back; nor is it ever when the
     * stream has gone silent. The stream itself runs on throughout, and the first fix it
     * delivers within the limit is saved as always.
     */
    fun holdBurst(state: StreamState, nowMs: Long, lastBurstMs: Long, lastBurstSaved: Boolean): Boolean =
        state == StreamState.INACCURATE && !lastBurstSaved &&
            lastBurstMs != 0L && nowMs - lastBurstMs in 0L until BURST_RETRY_MS

    /**
     * Whether a stream fix that arrived out of order still fills a hole in the track.
     *
     * [savedMs] are the times of recent saved points. The fix is wanted when it lies inside
     * the stretch they span and no saved point is within [minGapMs] of it. A time before the
     * oldest of them is refused: that is a cached fix from before tracking (re)started, not
     * part of this track. Its age does not matter otherwise. A batch can be held up for
     * minutes, and its fixes are no less real for that.
     */
    fun fillsHole(timeMs: Long, savedMs: List<Long>, minGapMs: Long): Boolean {
        val oldest = savedMs.minOrNull() ?: return false
        if (timeMs <= oldest) return false
        val gap = maxOf(minGapMs, 1L)
        return savedMs.none { kotlin.math.abs(it - timeMs) < gap }
    }
}
