package com.roamly.di

import okhttp3.HttpUrl.Companion.toHttpUrl
import org.junit.Assert.assertEquals
import org.junit.Test

class ServerUrlTest {

    private fun rewrite(request: String, server: String) =
        serverRequestUrl(request.toHttpUrl(), server.toHttpUrl()).toString()

    @Test
    fun apiCallsKeepTheServersSubpath() {
        assertEquals(
            "https://host.example/roamly/api/push/?a=1",
            rewrite("http://$PLACEHOLDER_HOST/api/push/?a=1", "https://host.example/roamly/"),
        )
    }

    @Test
    fun serverAtTheRootOnlySwapsTheOrigin() {
        assertEquals(
            "http://192.0.2.4:8000/api/push/",
            rewrite("http://$PLACEHOLDER_HOST/api/push/", "http://192.0.2.4:8000"),
        )
    }

    @Test
    fun urlsBuiltFromTheServerAreNotPrefixedTwice() {
        assertEquals(
            "https://host.example/roamly/media/a.jpg",
            rewrite("https://host.example/roamly/media/a.jpg", "https://host.example/roamly"),
        )
    }
}
