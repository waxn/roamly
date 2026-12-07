package com.roamly.tracking

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ActivitySaveAnswerTest {

    @Test
    fun onlyA401AsksForASignIn() {
        assertTrue(ActivitySaveWorker.isSignedOut(401))
        assertFalse(ActivitySaveWorker.isSignedOut(403))
    }

    @Test
    fun a403IsARefusalNotARetry() {
        assertTrue(ActivitySaveWorker.isRefused(403))
        assertTrue(ActivitySaveWorker.isRefused(400))
        assertFalse(ActivitySaveWorker.isRefused(401))
        assertFalse(ActivitySaveWorker.isRefused(408))
        assertFalse(ActivitySaveWorker.isRefused(429))
        assertFalse(ActivitySaveWorker.isRefused(500))
        assertFalse(ActivitySaveWorker.isRefused(200))
    }
}
