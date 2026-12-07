package com.roamly.data.activity

import com.google.gson.Gson
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PendingActivityStoreTest {

    private val week = PendingActivityStore.MAX_AGE_MS
    private val now = 10 * week

    private fun p(serverId: Int? = null, failed: Boolean = false, savedAt: Long = now) =
        PendingActivity("c", "ride", 1L, 2L, serverId = serverId, failed = failed, savedAtMs = savedAt)

    @Test
    fun aRideTheServerNeverGotNeverAgesOut() {
        assertTrue(PendingActivityStore.keep(p(savedAt = now - 5 * week), now))
    }

    @Test
    fun aFailedRideStaysUntilTheUserActs() {
        assertTrue(PendingActivityStore.keep(p(serverId = 7, failed = true, savedAt = now - 5 * week), now))
    }

    @Test
    fun onlyACardTheServerHasMayAgeOut() {
        assertTrue(PendingActivityStore.keep(p(serverId = 7, savedAt = now - 1), now))
        assertFalse(PendingActivityStore.keep(p(serverId = 7, savedAt = now - 2 * week), now))
    }

    @Test
    fun entriesWrittenBeforeTheRetryFieldsReadBack() {
        // Older builds stored no pauses/failed/error: Gson must leave them empty, not crash.
        val old = """[{"clientId":"c","kind":"walk","startMs":5,"endMs":9,"distanceM":1.0}]"""
        val type = object : com.google.gson.reflect.TypeToken<List<PendingActivity>>() {}.type
        val back: List<PendingActivity> = Gson().fromJson(old, type)
        assertEquals("c", back.single().clientId)
        assertFalse(back.single().failed)
        assertNull(back.single().pauses)
    }
}
