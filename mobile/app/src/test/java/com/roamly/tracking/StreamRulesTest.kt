package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class StreamRulesTest {

    private val t0 = 1_700_000_000_000L
    private val floor = 15_000L

    private fun state(
        nowMs: Long,
        batchMs: Long,
        intervalMs: Long = 10_000L,
        armed: Boolean = true,
        armedAtMs: Long = t0,
        lastFixMs: Long = 0L,
        lastStreamSaveMs: Long = 0L,
        lastSaveMs: Long = 0L,
    ) = StreamRules.state(nowMs, armed, armedAtMs, lastFixMs, lastStreamSaveMs, lastSaveMs, intervalMs, batchMs)

    @Test
    fun aDeliveringStreamIsCoveredBetweenBatches() {
        val batchAt = t0 + 600_000L
        assertEquals(StreamState.COVERED, state(batchAt + 65_000L, 60_000L, lastFixMs = batchAt, lastStreamSaveMs = batchAt))
        assertEquals(StreamState.SILENT, state(batchAt + 70_000L, 60_000L, lastFixMs = batchAt, lastStreamSaveMs = batchAt))
    }

    /** The bug behind "one point a minute": backup points kept a dead stream looking alive. */
    @Test
    fun backupPointsNeverMakeASilentStreamLookAlive() {
        val lastBatch = t0 + 600_000L
        // The alarm has saved a point every 15 s since the stream went quiet.
        for (step in 5..40) {
            val now = lastBatch + step * floor
            assertEquals(
                "at +${step * 15}s",
                StreamState.SILENT,
                state(now, 60_000L, lastFixMs = lastBatch, lastStreamSaveMs = lastBatch, lastSaveMs = now - floor),
            )
        }
    }

    @Test
    fun aJustArmedStreamIsCoveredByARecentPointForOneWindowOnly() {
        for (batch in listOf(0L, 60_000L)) {
            val window = StreamRules.freshWindowMs(10_000L, batch)
            assertEquals(StreamState.COVERED, state(t0 + 5_000L, batch, lastSaveMs = t0 - 2_000L))
            // Points keep coming from elsewhere, but the stream has had its window.
            assertEquals(StreamState.SILENT, state(t0 + window, batch, lastSaveMs = t0 + window - 1_000L))
        }
    }

    @Test
    fun aFreshStartWithNoPointYetIsNotCovered() {
        assertEquals(StreamState.SILENT, state(t0 + 1L, 0L))
    }

    @Test
    fun fixesThatCannotBeSavedReadAsInaccurateNotSilent() {
        assertEquals(StreamState.INACCURATE, state(t0 + 900_000L, 0L, lastFixMs = t0 + 895_000L, lastStreamSaveMs = t0))
    }

    @Test
    fun noStreamIsSilentHoweverFreshThePoints() {
        val now = t0 + 1_000L
        assertEquals(StreamState.SILENT, state(now, 0L, armed = false, lastFixMs = now, lastStreamSaveMs = now, lastSaveMs = now))
    }

    /** Whatever the cadence (the opt-in 60 s "still" and 60/300 s adaptive ones included),
     *  the alarm must look after the stream is stale, never while it still reads as covered. */
    @Test
    fun theDeadlineAlwaysLandsJustPastTheFreshWindow() {
        for (interval in listOf(5_000L, 10_000L, 30_000L, 60_000L, 120_000L, 300_000L)) {
            for (batch in listOf(0L, 60_000L)) {
                val floorMs = maxOf(interval, floor)
                val deadline = StreamRules.deadlineMs(floorMs, interval, batch)
                val window = StreamRules.freshWindowMs(interval, batch)
                assertTrue("interval=$interval batch=$batch", deadline > window)
                assertTrue(deadline >= floorMs)
                assertEquals(
                    StreamState.SILENT,
                    state(t0 + deadline, batch, interval, lastFixMs = t0, lastStreamSaveMs = t0, lastSaveMs = t0),
                )
            }
        }
    }

    @Test
    fun unbatchedDeadlinesAreWhatTheyWere() {
        assertEquals(15_000L, StreamRules.deadlineMs(15_000L, 10_000L, 0L))
        assertEquals(30_500L, StreamRules.deadlineMs(30_000L, 30_000L, 0L))
        assertEquals(70_500L, StreamRules.deadlineMs(15_000L, 10_000L, 60_000L))
    }

    /** A stream fix skipped as "too soon" after a backup point must not look like bad accuracy. */
    @Test
    fun aPointFromElsewhereCoversOnlyItsOwnIntervalWhileTheStreamDelivers() {
        val now = t0 + 900_000L
        for (batch in listOf(0L, 60_000L)) {
            assertEquals(StreamState.COVERED, state(now, batch, lastFixMs = now - 1_000L, lastSaveMs = now - 9_000L))
            assertEquals(StreamState.INACCURATE, state(now, batch, lastFixMs = now - 1_000L, lastSaveMs = now - 10_000L))
        }
    }

    @Test
    fun staleEvidenceFallsBackToTheCadenceInsteadOfSpinning() {
        assertEquals(12_000L, StreamRules.delayUntilDeadline(t0 + 3_000L, t0, 15_000L, floor))
        assertEquals(floor, StreamRules.delayUntilDeadline(t0 + 15_000L, t0, 15_000L, floor))
        assertEquals(floor, StreamRules.delayUntilDeadline(t0 + 900_000L, t0, 15_000L, floor))
    }

    // ── late fixes ───────────────────────────────────────────────────────────

    /** Dedup window at an interval, as [LocationFilter.dedupWindowMs] has it. */
    private fun gapFor(intervalMs: Long) = intervalMs * 60 / 100

    /** A held batch lands after a backup point: every slot but the one it took is filled. */
    @Test
    fun aLateBatchFillsEveryEmptySlot() {
        for (interval in listOf(5_000L, 10_000L, 30_000L, 120_000L)) {
            val saved = mutableListOf(t0, t0 + 7 * interval)
            for (i in 1..6) {
                val time = t0 + i * interval
                assertTrue("interval=$interval slot=$i", StreamRules.fillsHole(time, saved, gapFor(interval)))
                saved += time
            }
            assertEquals((0..7).map { t0 + it * interval }, saved.sorted())
        }
    }

    @Test
    fun aSlotIsNeverFilledTwice() {
        val saved = listOf(t0, t0 + 10_000L, t0 + 20_000L)
        assertFalse(StreamRules.fillsHole(t0 + 10_000L, saved, gapFor(10_000L)))
        assertFalse(StreamRules.fillsHole(t0 + 12_000L, saved, gapFor(10_000L)))
        // With de-dup off (Boost), only the very same instant is a duplicate.
        assertFalse(StreamRules.fillsHole(t0 + 10_000L, saved, 0L))
        assertTrue(StreamRules.fillsHole(t0 + 10_001L, saved, 0L))
    }

    @Test
    fun aCachedFixFromBeforeThisTrackIsRefused() {
        assertFalse(StreamRules.fillsHole(t0 - 60_000L, listOf(t0, t0 + 10_000L), gapFor(10_000L)))
        assertFalse(StreamRules.fillsHole(t0, emptyList(), gapFor(10_000L)))
    }

    // ── batching ─────────────────────────────────────────────────────────────

    @Test
    fun fixesAreHeldOnlyWithTheScreenOffAndWhenSeveralFitAWindow() {
        for (interval in listOf(5_000L, 10_000L, 30_000L, 60_000L, 120_000L)) {
            assertEquals(0L, StreamRules.batchMs(screenOn = true, intervalMs = interval))
        }
        for (interval in listOf(5_000L, 10_000L, 30_000L)) {
            assertEquals(60_000L, StreamRules.batchMs(screenOn = false, intervalMs = interval))
        }
        // 60 s is also what "Slow down while still" runs at once parked: delivered one by one, as before.
        for (interval in listOf(31_000L, 60_000L, 120_000L)) {
            assertEquals(0L, StreamRules.batchMs(screenOn = false, intervalMs = interval))
        }
    }

    // ── bursts ───────────────────────────────────────────────────────────────

    @Test
    fun aFruitlessBurstIsNotRepeatedForAMinuteWhileTheStreamDelivers() {
        fun hold(sinceMs: Long, state: StreamState = StreamState.INACCURATE, saved: Boolean = false) =
            StreamRules.holdBurst(state, t0 + sinceMs, t0, saved)
        assertTrue(hold(15_000L))
        assertTrue(hold(59_999L))
        assertFalse(hold(60_000L))
        // It found a usable fix: keep trying at the full cadence, as before.
        assertFalse(hold(15_000L, saved = true))
        // A silent stream is never left waiting.
        assertFalse(hold(15_000L, state = StreamState.SILENT))
        // The first burst always runs, and a clock set back cannot hold one for hours.
        assertFalse(StreamRules.holdBurst(StreamState.INACCURATE, t0, 0L, false))
        assertFalse(hold(-3_600_000L))
    }

    @Test
    fun aBatchCountsAsOneDelivery() {
        val arrivals = List(6) { t0 + it } + List(6) { t0 + 60_000L + it } + listOf(t0 + 65_000L)
        var last = 0L
        assertEquals(3, arrivals.count { now -> StreamRules.isNewDelivery(now, last).also { last = now } })
    }
}
