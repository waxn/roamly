package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BatchGuardTest {
    private val start = 1_000_000_000L
    private val window = StreamRules.BATCH_WINDOW_MS

    /** Feed one fix every [everyMs] for [forMs]; the time after arming when it gave up. */
    private fun BatchGuard.gaveUpAfter(intervalMs: Long, everyMs: Long, forMs: Long, from: Long = start): Long? {
        armed(from, intervalMs, window)
        for (t in everyMs..forMs step everyMs) if (onFix(from + t, from + t)) return t
        return null
    }

    @Test
    fun oneFixAMinuteIsNotAHealthyStream() {
        for (interval in listOf(5_000L, 10_000L, 20_000L, 30_000L)) {
            val at = BatchGuard().gaveUpAfter(interval, everyMs = 60_000L, forMs = 600_000L)
            assertEquals("interval $interval", 120_000L, at)
        }
    }

    @Test
    fun aFullStreamIsLeftBatching() {
        for (interval in listOf(5_000L, 10_000L, 20_000L, 30_000L)) {
            assertNull("interval $interval", BatchGuard().gaveUpAfter(interval, interval, 3_600_000L))
        }
        // A little slower than asked for, as real providers are.
        assertNull(BatchGuard().gaveUpAfter(10_000L, everyMs = 12_000L, forMs = 3_600_000L))
    }

    @Test
    fun aFewFixesAtATimeThenNothingIsStillThin() {
        val g = BatchGuard()
        g.armed(start, 10_000L, window)
        val taken = (0L..10L).flatMap { listOf(it * 60_000L + 10_000L, it * 60_000L + 20_000L) }
        assertTrue(taken.any { g.onFix(start + it, start + it) })
    }

    @Test
    fun oneOutageIsNotThinning() {
        for (outage in listOf(45_000L, 120_000L, 900_000L)) {
            val g = BatchGuard()
            g.armed(start, 10_000L, window)
            for (t in 10_000L..200_000L step 10_000L) assertFalse(g.onFix(start + t, start + t))
            val back = start + 200_000L + outage
            for (t in 0L..300_000L step 10_000L) assertFalse(g.onFix(back + t, back + t))
        }
    }

    @Test
    fun batchesDeliveredLateStillCountByWhenTheirFixesWereTaken() {
        val g = BatchGuard()
        g.armed(start, 10_000L, window)
        for (batch in 1..20) for (i in 1..6) {
            val taken = start + ((batch - 1) * 6 + i) * 10_000L
            assertFalse(g.onFix(taken, nowMs = start + batch * 65_000L))
        }
    }

    @Test
    fun aCachedFixFromBeforeTheStreamDoesNotCount() {
        val g = BatchGuard()
        g.armed(start, 10_000L, window)
        assertFalse(g.onFix(start - 600_000L, start))
        for (t in 10_000L..300_000L step 10_000L) assertFalse(g.onFix(start + t, start + t))
    }

    @Test
    fun anUnbatchedStreamIsNotJudged() {
        val g = BatchGuard()
        g.armed(start, 10_000L, 0L)
        for (t in 60_000L..600_000L step 60_000L) assertFalse(g.onFix(start + t, start + t))
    }

    @Test
    fun itWaitsLongerAfterEachFailureAndForgetsThemOnceBatchingWorks() {
        val g = BatchGuard()
        var now = start
        fun failOnce(): Long {
            val gaveUp = now + g.gaveUpAfter(10_000L, 60_000L, 600_000L, now)!!
            assertFalse(g.mayBatch(gaveUp))
            g.armed(gaveUp, 10_000L, 0L)  // per-fix again; the hold must survive this
            assertFalse(g.retryDue(gaveUp))
            var t = gaveUp
            while (!g.retryDue(t)) t += 60_000L
            now = t
            return t - gaveUp
        }
        val m = 60_000L
        assertEquals(listOf(30 * m, 60 * m, 120 * m, 240 * m, 240 * m), List(5) { failOnce() })
        assertNull(g.gaveUpAfter(10_000L, 10_000L, 300_000L, now))
        assertTrue(g.mayBatch(now))
        assertFalse(g.retryDue(now))
        now += 300_000L
        assertEquals(30 * m, failOnce())
    }
}
