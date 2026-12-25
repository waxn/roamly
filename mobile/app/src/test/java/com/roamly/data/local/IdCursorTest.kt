package com.roamly.data.local

import org.junit.Assert.assertEquals
import org.junit.Test

class IdCursorTest {

    private val min = 60_000L

    @Test
    fun aFreshCursorStartsFromTheBeginning() {
        val c = IdCursor().settled(now = 100 * min)
        assertEquals(0L, c.safe)
        val after = c.after(maxId = 500, now = 100 * min)
        assertEquals(500L, after.latest)
        assertEquals(100 * min, after.latestAt)
    }

    @Test
    fun recentIdsAreReadAgainUntilTheySettle() {
        // Synced up to 500 at t=100; a sync five minutes later still starts
        // before 500, so rows committed late with lower ids are picked up.
        val c = IdCursor().after(maxId = 500, now = 100 * min)
        val soon = c.settled(now = 105 * min)
        assertEquals(0L, soon.safe)
        // ...and doesn't restart the clock on `latest`.
        assertEquals(c, soon.after(maxId = 520, now = 105 * min))
    }

    @Test
    fun anIdThatHasBeenNewestForTenMinutesBecomesTheStart() {
        val c = IdCursor().after(maxId = 500, now = 100 * min)
        val later = c.settled(now = 111 * min)
        assertEquals(500L, later.safe)
        val next = later.after(maxId = 640, now = 111 * min)
        assertEquals(640L, next.latest)
        assertEquals(111 * min, next.latestAt)
        assertEquals(500L, next.safe)
    }

    @Test
    fun aSyncThatFoundNothingNewKeepsTheCursor() {
        val c = IdCursor(safe = 500, latest = 640, latestAt = 100 * min).settled(now = 120 * min)
        val next = c.after(maxId = 640, now = 120 * min)
        assertEquals(640L, next.safe)
        assertEquals(640L, next.latest)
    }
}
