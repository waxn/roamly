package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CounterTallyTest {

    private val t0 = 1_700_000_000_000L

    @Test
    fun aBatchIsOneWriteAndNothingIsLost() {
        val tally = CounterTally<String>(60_000L)
        assertTrue(tally.add("saved", 1, t0))
        assertEquals(mapOf("saved" to 1L), tally.take(t0))
        repeat(5) { assertFalse(tally.add("saved", 1, t0 + 10_000L * it)) }
        assertFalse(tally.add("snap", 3, t0 + 50_000L))
        assertEquals(5L, tally.pending("saved"))
        assertTrue(tally.add("saved", 1, t0 + 60_000L))
        assertEquals(mapOf("saved" to 6L, "snap" to 3L), tally.take(t0 + 60_000L))
        assertEquals(0L, tally.pending("saved"))
        assertTrue(tally.take(t0 + 60_000L).isEmpty())
    }

    @Test
    fun aClockSetBackDoesNotHoldCountsBack() {
        val tally = CounterTally<String>(60_000L)
        tally.take(t0)
        assertTrue(tally.add("saved", 1, t0 - 3_600_000L))
    }
}
