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

class MediaAuthHopTest {
    private val server = "https://roamly.example.com".toHttpUrl()

    private fun get(url: String, vararg headers: Pair<String, String>) =
        okhttp3.Request.Builder().url(url).apply { headers.forEach { (k, v) -> header(k, v) } }.build()

    @Test fun ownServerHopCarriesTheSessionAndKey() {
        val r = MediaAuth.forHop(get("https://roamly.example.com/media/a.jpg"), server, "sid1", "key1")
        org.junit.Assert.assertEquals("sessionid=sid1", r.header("Cookie"))
        org.junit.Assert.assertEquals("Bearer key1", r.header("Authorization"))
        org.junit.Assert.assertEquals("app", r.header("X-Roamly-Client"))
    }

    @Test fun aRedirectToAnotherHostLosesBothCredentials() {
        // What a follow-up hop would look like had the headers ridden along.
        val hop = get("https://cdn.other.net/a.jpg", "Cookie" to "sessionid=sid1", "Authorization" to "Bearer key1")
        val r = MediaAuth.forHop(hop, server, "sid1", "key1")
        org.junit.Assert.assertNull(r.header("Cookie"))
        org.junit.Assert.assertNull(r.header("Authorization"))
    }

    @Test fun otherHostsAndNoServerAreLeftPlain() {
        val plain = get("https://tiles.example.org/a.png")
        org.junit.Assert.assertSame(plain, MediaAuth.forHop(plain, server, "sid1", "key1"))
        val r = MediaAuth.forHop(get("https://roamly.example.com/media/a.jpg"), null, "sid1", "key1")
        org.junit.Assert.assertNull(r.header("Cookie"))
    }
}
