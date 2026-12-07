package com.roamly.di

import okhttp3.HttpUrl

/** Retrofit's stand-in host; requests addressed to it are re-pointed at runtime. */
const val PLACEHOLDER_HOST = "roamly.placeholder"

/**
 * Request tag for sign-in calls, which carry their own absolute URL and cookies:
 * the interceptors leave them alone. Without it they were re-pointed at the
 * *stored* server and given the stored account's session and key, which is why
 * sign-in used to wipe those before it had even started.
 */
object DirectRequest

/**
 * [request] aimed at [server]. Retrofit requests also gain the server's path, so
 * an instance hosted under `https://host/roamly` works; requests already built
 * from the server URL carry that path and only have their origin refreshed.
 */
fun serverRequestUrl(request: HttpUrl, server: HttpUrl): HttpUrl {
    val url = request.newBuilder().scheme(server.scheme).host(server.host).port(server.port)
    val prefix = server.encodedPath.trimEnd('/')
    if (request.host == PLACEHOLDER_HOST && prefix.isNotEmpty()) {
        url.encodedPath(prefix + request.encodedPath)
    }
    return url.build()
}
