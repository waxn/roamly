package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BoostTest {

    private val now = 1_700_000_000_000L

    @Test
    fun offWhenUnsetOrInThePast() {
        assertFalse(Boost.isActive(0L, now))
        assertFalse(Boost.isActive(now, now))
        // A phone that slept through the end must not resume a finished Boost.
        assertFalse(Boost.isActive(now - 1, now))
    }

    @Test
    fun onUntilItsEnd() {
        val until = Boost.untilFor(15, now)
        assertEquals(now + 15 * 60_000L, until)
        assertTrue(Boost.isActive(until, now))
        assertTrue(Boost.isActive(until, until - 1))
        assertFalse(Boost.isActive(until, until))
    }

    @Test
    fun untilStoppedNeverExpires() {
        val until = Boost.untilFor(null, now)
        assertEquals(Boost.UNTIL_STOPPED, until)
        assertTrue(Boost.isActive(until, now + 365L * 24 * 3_600_000L))
        assertNull(Boost.remainingMs(until, now))
        assertNull(Boost.remainingLabel(until, now))
    }

    @Test
    fun remainingNeverGoesNegative() {
        assertEquals(0L, Boost.remainingMs(now - 5_000L, now))
    }

    @Test
    fun remainingLabelRoundsUp() {
        // A minute and a bit left reads as two minutes, never "0 min".
        assertEquals("2 min left", Boost.remainingLabel(now + 61_000L, now))
        assertEquals("1 min left", Boost.remainingLabel(now + 60_000L, now))
        assertEquals("45 s left", Boost.remainingLabel(now + 44_500L, now))
        assertEquals("1 h 00 min left", Boost.remainingLabel(now + 3_600_000L, now))
        assertEquals("2 h 05 min left", Boost.remainingLabel(now + 125 * 60_000L, now))
    }

    @Test
    fun presetLabels() {
        assertEquals(listOf("15 min", "30 min", "1 h", "2 h", "4 h", "Until I stop"),
            Boost.PRESET_MINUTES.map(Boost::presetLabel))
    }
}
