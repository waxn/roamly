package com.roamly.data.repository

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class QueueOwnerTest {

    private fun owner(url: String, user: String, key: String? = null) =
        QueueOwner(serverIdentity(url), user, key)

    @Test
    fun theSameAddressTypedDifferentlyIsOneServer() {
        assertEquals(serverIdentity("https://Example.com/roamly/"), serverIdentity("http://example.com:80/roamly"))
        assertTrue(isSameAccount(owner("https://example.com", "Sam"), owner("https://example.com:443/", "sam")))
    }

    @Test
    fun theApiKeyProvesTheAccountHoweverItSignedIn() {
        val before = owner("http://192.0.2.4:8000", "sam", "k1")
        assertTrue(isSameAccount(before, owner("https://example.com", "sam@example.com", "k1")))
    }

    @Test
    fun aReplacedKeyDoesNotChangeTheAccount() {
        assertTrue(isSameAccount(owner("https://example.com", "sam", "old"), owner("https://example.com", "sam", "new")))
    }

    @Test
    fun anotherUserOrServerIsAnotherAccount() {
        val sam = owner("https://example.com", "sam", "k1")
        assertFalse(isSameAccount(sam, owner("https://example.com", "alex", "k2")))
        assertFalse(isSameAccount(sam, owner("https://other.example", "sam", "k3")))
        assertFalse(isSameAccount(owner("https://example.com", "sam"), owner("https://example.com", "alex")))
    }
}
