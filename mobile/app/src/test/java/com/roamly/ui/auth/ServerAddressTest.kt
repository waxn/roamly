package com.roamly.ui.auth

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerAddressTest {
    @Test
    fun aSchemeIsRequired() {
        assertTrue(ServerAddress.parse("roamly.example.com") is ServerAddress.Invalid)
        assertTrue(ServerAddress.parse("ftp://roamly.example.com") is ServerAddress.Invalid)
        assertTrue(ServerAddress.parse("https://") is ServerAddress.Invalid)
    }

    @Test
    fun httpsIsFineAndTrimmed() {
        assertEquals(ServerAddress.Ok("https://roamly.example.com"), ServerAddress.parse("  https://roamly.example.com/ "))
        assertEquals(ServerAddress.Ok("HTTPS://x.io/sub"), ServerAddress.parse("HTTPS://x.io/sub/"))
    }

    @Test
    fun httpNeedsConfirmingOnlyOffTheLocalNetwork() {
        listOf("http://10.0.2.2:8104", "http://192.168.1.5", "http://172.20.0.1:8000", "http://localhost:8000",
            "http://nas.local", "http://user@192.168.0.2:80/roamly", "http://100.101.1.2", "http://[::1]:8000").forEach {
            assertTrue(it, ServerAddress.parse(it) is ServerAddress.Ok)
        }
        listOf("http://roamly.example.com", "http://8.8.8.8", "http://172.32.0.1", "http://192.168.1.5.evil.com").forEach {
            assertTrue(it, ServerAddress.parse(it) is ServerAddress.Insecure)
        }
    }
}
