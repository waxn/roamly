package com.roamly.data.net

import okhttp3.HttpUrl

/**
 * Decides whether an image request goes to the user's own Roamly server, and so
 * may carry the session cookie and API key.
 *
 * The server checks access on every `/media/` file, so the image loader has to
 * authenticate. It must not send those credentials anywhere else: images can come
 * from other hosts (map thumbnails, remote avatars), and a Bearer key sent there
 * would leak the account.
 */
object MediaAuth {
    fun isOwnServer(url: HttpUrl, server: HttpUrl?): Boolean {
        if (server == null) return false
        return url.scheme == server.scheme &&
            url.host.equals(server.host, ignoreCase = true) &&
            url.port == server.port
    }
}
