package com.roamly.data.net

import okhttp3.HttpUrl
import okhttp3.Request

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

    /**
     * One hop of a media request as it goes on the wire: credentials added for
     * the user's own server, and stripped for anything else.
     *
     * Applied per hop (a network interceptor), not once per call. A header set
     * by an application interceptor rides along on every redirect, and OkHttp
     * drops only `Authorization` on a cross-host one, never `Cookie`: a `/media/`
     * URL that redirected elsewhere would have handed the session to that host.
     */
    fun forHop(request: Request, server: HttpUrl?, sessionId: String?, apiKey: String?): Request {
        if (!isOwnServer(request.url, server)) {
            if (request.header("Cookie") == null && request.header("Authorization") == null) return request
            return request.newBuilder().removeHeader("Cookie").removeHeader("Authorization").build()
        }
        return request.newBuilder().apply {
            if (!sessionId.isNullOrBlank()) header("Cookie", "sessionid=$sessionId")
            if (!apiKey.isNullOrBlank()) header("Authorization", "Bearer $apiKey")
            header("X-Roamly-Client", "app")
        }.build()
    }
}
