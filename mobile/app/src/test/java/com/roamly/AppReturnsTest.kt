package com.roamly

import org.junit.Assert.assertEquals
import org.junit.Test

class AppReturnsTest {

    @Test
    fun onlyABreakOfThirtySecondsOrMoreCountsAsOpeningTheApp() {
        val start = AppReturns.count.value
        AppReturns.started(now = 1_000)                 // first start: nothing to return from
        assertEquals(start, AppReturns.count.value)

        AppReturns.stopped(now = 10_000)                // a file picker, back in 5 s
        AppReturns.started(now = 15_000)
        assertEquals(start, AppReturns.count.value)

        AppReturns.stopped(now = 20_000)                // away for a minute
        AppReturns.started(now = 80_000)
        assertEquals(start + 1, AppReturns.count.value)

        AppReturns.started(now = 200_000)               // a second start without a stop
        assertEquals(start + 1, AppReturns.count.value)
    }
}
