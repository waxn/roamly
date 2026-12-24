package com.roamly.data.prefs

import org.junit.Assert.assertTrue
import org.junit.Test

class SignOutKeysTest {

    @Test
    fun signOutForgetsTheRecordingSessionAndCredentials() {
        val names = UserPreferences.SIGN_OUT_KEYS.map { it.name }.toSet()
        for (k in listOf("activity_id", "activity_started_at", "activity_kind", "activity_paused_at",
                         "activity_pauses", "boost_until_ms", "app_use_logging_enabled", "api_key", "session_id", "server_url", "username")) {
            assertTrue("sign-out must clear $k", k in names)
        }
    }

    @Test
    fun signOutKeepsWhatBelongsToThePhone() {
        val names = UserPreferences.SIGN_OUT_KEYS.map { it.name }.toSet()
        for (k in listOf("device_cookie", "tracker_ble_address", "dark_mode", "test_builds_enabled")) {
            assertTrue("$k is per phone, not per account", k !in names)
        }
    }
}
