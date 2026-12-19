package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BatteryLogTest {

    private val now = 1_700_000_000_000L

    @Test
    fun dueAtMostEveryFiveMinutes() {
        assertTrue(BatteryLog.isDue(0L, now))
        assertFalse(BatteryLog.isDue(now - 60_000L, now))
        assertFalse(BatteryLog.isDue(now - BatteryLog.MIN_INTERVAL_MS + 1, now))
        assertTrue(BatteryLog.isDue(now - BatteryLog.MIN_INTERVAL_MS, now))
        // The clock was set back: sample rather than wait out the difference.
        assertTrue(BatteryLog.isDue(now + 3_600_000L, now))
    }

    @Test
    fun trimKeepsTheNewestLinesInOrder() {
        val lines = (1..10).map { "line-$it" }       // 6 or 7 chars, plus a newline each
        assertEquals(listOf("line-8", "line-9", "line-10"), BatteryLog.keepNewest(lines, 22))
        assertEquals(lines, BatteryLog.keepNewest(lines, 10_000))
        assertEquals(emptyList<String>(), BatteryLog.keepNewest(lines, 3))
    }
}
