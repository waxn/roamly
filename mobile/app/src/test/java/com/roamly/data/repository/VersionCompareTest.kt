package com.roamly.data.repository

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class VersionCompareTest {

    private fun assertOrder(older: String, newer: String) {
        assertTrue("$newer should be offered over $older", isNewerVersion(newer, older))
        assertFalse("$older must not be offered over $newer", isNewerVersion(older, newer))
    }

    @Test
    fun finishedReleasesCompareByNumber() {
        assertOrder("1.54.0", "1.55.0")
        assertOrder("1.9.0", "1.10.0")
        assertOrder("1.54.0", "1.54.1")
        assertOrder("1.55", "1.55.1")
    }

    @Test
    fun aTestBuildSitsBetweenTheOldReleaseAndItsOwn() {
        assertOrder("1.54.0", "1.55.0-rc1")
        assertOrder("1.55.0-rc1", "1.55.0-rc2")
        assertOrder("1.55.0-rc9", "1.55.0-rc10")
        assertOrder("1.55.0-rc2", "1.55.0")
        assertOrder("1.55.0-rc2", "1.55.1")
    }

    @Test
    fun theSameVersionIsNotAnUpdate() {
        for (v in listOf("1.55.0", "1.55.0-rc1")) assertFalse(isNewerVersion(v, v))
        assertFalse(isNewerVersion("1.55", "1.55.0"))
    }
}
