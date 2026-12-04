package com.roamly.data.api

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class PointRejectionTest {

    @Test
    fun onlyTheServersOwnJsonErrorCondemnsAPoint() {
        assertTrue(isPointRejection(400, """{"error": "lat out of range"}"""))
    }

    @Test
    fun everythingElseKeepsThePoint() {
        assertFalse(isPointRejection(404, """{"error": "not found"}"""))
        assertFalse(isPointRejection(429, """{"error": "slow down"}"""))
        assertFalse(isPointRejection(503, """{"error": "database unavailable"}"""))
        assertFalse(isPointRejection(400, "<html><body>Bad Request</body></html>"))
        assertFalse(isPointRejection(400, """{"detail": "no"}"""))
        assertFalse(isPointRejection(400, """{"error": {"code": 1}}"""))
        assertFalse(isPointRejection(400, ""))
        assertFalse(isPointRejection(400, null))
    }
}
