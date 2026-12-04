package com.roamly.data.api

import com.google.gson.JsonParser

/**
 * Whether a push response means *this point* can never be stored.
 *
 * Only a 400 carrying the server's own JSON `{"error": …}` does. A 404 from a
 * wrong URL, a 429 from a rate limit or a 400 error page from a proxy say
 * nothing about the point, and treating them as if they did empties the queue.
 */
fun isPointRejection(code: Int, body: String?): Boolean {
    if (code != 400 || body.isNullOrBlank()) return false
    return runCatching {
        val error = JsonParser.parseString(body).asJsonObject.get("error")
        error != null && error.isJsonPrimitive && error.asJsonPrimitive.isString
    }.getOrDefault(false)
}
