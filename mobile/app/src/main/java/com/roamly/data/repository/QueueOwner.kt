package com.roamly.data.repository

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull

/** The account whose unsent data is on this phone. */
data class QueueOwner(val server: String, val username: String, val apiKey: String?)

/** A server URL reduced to what names the instance: host, unusual port and path. */
fun serverIdentity(url: String): String {
    val parsed = url.trim().toHttpUrlOrNull() ?: return url.trim().trimEnd('/').lowercase()
    val port = if (parsed.port == HttpUrl.defaultPort(parsed.scheme)) "" else ":${parsed.port}"
    return parsed.host + port + parsed.encodedPath.trimEnd('/')
}

/**
 * Whether [next] is the same account as [previous]. The account's API key is
 * proof on its own, however the address or the login (username or email) was
 * typed; without it, the server and username must both match.
 */
fun isSameAccount(previous: QueueOwner, next: QueueOwner): Boolean {
    if (!previous.apiKey.isNullOrBlank() && previous.apiKey == next.apiKey) return true
    return previous.server == next.server && previous.username.equals(next.username, ignoreCase = true)
}
