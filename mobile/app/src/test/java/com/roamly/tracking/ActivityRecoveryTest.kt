package com.roamly.tracking

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ActivityRecoveryTest {

    @Test
    fun rowsWithNoSaveBehindThemAreQueuedAgain() {
        assertTrue(ActivityRecovery.needsSave("a", liveId = null, saveUnfinished = false, failed = false))
        assertTrue(ActivityRecovery.needsSave("a", liveId = "b", saveUnfinished = false, failed = false))
    }

    @Test
    fun theRideBeingRecordedIsNeverTouched() {
        // Paused or not, its rows belong to the live session.
        assertFalse(ActivityRecovery.needsSave("a", liveId = "a", saveUnfinished = false, failed = false))
    }

    @Test
    fun aQueuedOrFailedSaveIsLeftAlone() {
        assertFalse(ActivityRecovery.needsSave("a", liveId = null, saveUnfinished = true, failed = false))
        // Failed waits for the user's Retry rather than looping on every start.
        assertFalse(ActivityRecovery.needsSave("a", liveId = null, saveUnfinished = false, failed = true))
    }
}
