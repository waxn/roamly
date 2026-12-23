package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Test

class PendingWorkTest {
    private val events = mutableListOf<String>()
    private val work = PendingWork(onBusy = { events += "busy" }, onIdle = { events += "idle" })

    @Test
    fun aBatchIsBusyOnceAndIdleOnlyAfterItsLastRowIsWritten() {
        repeat(3) { work.begin() }                      // three fixes delivered together
        repeat(3) { work.begin(); work.end() }          // each handled, each queueing a row
        assertEquals(listOf("busy"), events)
        work.end(2)
        assertEquals(listOf("busy"), events)
        work.end()
        assertEquals(listOf("busy", "idle"), events)
    }

    @Test
    fun aFixThatIsNotSavedStillEndsTheWork() {
        work.begin()
        work.end()
        work.begin()
        work.end()
        assertEquals(listOf("busy", "idle", "busy", "idle"), events)
    }

    @Test
    fun anExtraEndIsHarmless() {
        work.end()
        work.begin()
        work.end(5)
        work.begin()
        assertEquals(listOf("busy", "idle", "busy"), events)
    }
}
