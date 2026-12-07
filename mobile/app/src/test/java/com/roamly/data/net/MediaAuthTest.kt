package com.roamly.data.net

import okhttp3.HttpUrl.Companion.toHttpUrl
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class MediaAuthTest {
    private val server = "https://roamly.example.com".toHttpUrl()

    @Test fun ownServerMediaGetsCredentials() {
        assertTrue(MediaAuth.isOwnServer("https://roamly.example.com/media/journals/a.jpg".toHttpUrl(), server))
        assertTrue(MediaAuth.isOwnServer("https://ROAMLY.example.com/media/x.jpg".toHttpUrl(), server))
    }

    @Test fun otherHostsNeverGetCredentials() {
        assertFalse(MediaAuth.isOwnServer("https://tiles.example.org/a.png".toHttpUrl(), server))
        assertFalse(MediaAuth.isOwnServer("https://roamly.example.com.evil.net/x.jpg".toHttpUrl(), server))
        assertFalse(MediaAuth.isOwnServer("http://roamly.example.com/media/x.jpg".toHttpUrl(), server))
        assertFalse(MediaAuth.isOwnServer("https://roamly.example.com:8443/media/x.jpg".toHttpUrl(), server))
    }

    @Test fun noServerConfiguredMeansNoCredentials() {
        assertFalse(MediaAuth.isOwnServer("https://roamly.example.com/media/x.jpg".toHttpUrl(), null))
    }
}
