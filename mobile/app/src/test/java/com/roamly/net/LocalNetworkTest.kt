package com.roamly.net

import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress

class LocalNetworkTest {
    @Test
    fun localNamesAndLiterals() {
        listOf("192.168.1.5", "10.0.2.2", "172.16.0.1", "172.31.255.255", "169.254.1.1", "100.64.0.1",
            "100.127.255.255", "nas.local", "roamly.lan", "box.home.arpa", "[fd12::1]", "fe80::1", "FC00::5").forEach {
            assertTrue(it, LocalNetwork.isLocalName(it))
        }
    }

    @Test
    fun publicNamesAndLoopbackAreNotLocal() {
        listOf("8.8.8.8", "172.32.0.1", "100.128.0.1", "192.169.1.1", "roamly.example.com", "192.168.1.5.evil.com",
            "localhost", "127.0.0.1", "[::1]", "2001:db8::1", "999.168.1.1").forEach {
            assertFalse(it, LocalNetwork.isLocalName(it))
        }
    }

    @Test
    fun resolvedAddresses() {
        assertTrue(LocalNetwork.isLocalAddress(InetAddress.getByName("192.168.0.10")))
        assertTrue(LocalNetwork.isLocalAddress(InetAddress.getByName("fd00::1")))
        assertTrue(LocalNetwork.isLocalAddress(InetAddress.getByName("fe80::1")))
        assertFalse(LocalNetwork.isLocalAddress(InetAddress.getByName("1.1.1.1")))
        assertFalse(LocalNetwork.isLocalAddress(InetAddress.getByName("127.0.0.1")))
        assertFalse(LocalNetwork.isLocalAddress(InetAddress.getByName("::1")))
    }

    @Test
    fun serverUrls() = runBlocking {
        assertTrue(LocalNetwork.isLocalServer("http://192.168.1.5:8104"))
        assertTrue(LocalNetwork.isLocalServer("https://user@nas.local/roamly"))
        assertTrue(LocalNetwork.isLocalServer("http://[fd12::3]:8000"))
        assertFalse(LocalNetwork.isLocalServer("https://8.8.8.8"))
        assertFalse(LocalNetwork.isLocalServer("not a url"))
    }
}
