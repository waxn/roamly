package com.roamly.security

import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject

/**
 * Watches for the server's journal lock (HTTP 423 from a journal API).
 *
 * The server forgets an unlock after 15 minutes without a journal request,
 * which can happen while the app is open and unlocked (a long entry being
 * typed). A phone set up for "phone lock" then quietly unlocks again with its
 * device token and retries, since the user already passed BiometricPrompt for
 * this visit; [JournalLockSession.silentToken] is only set while unlocked.
 * Anything else relocks the app's journals ([JournalLockSession.serverLocked]).
 */
class JournalLockInterceptor : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val response = chain.proceed(request)
        if (response.code != 423 || "/api/journals/" !in request.url.encodedPath) return response

        val token = JournalLockSession.silentToken
        if (token != null) {
            val unlockUrl = request.url.newBuilder()
                .encodedPath(request.url.encodedPath.substringBefore("/api/journals/") + "/api/journals/lock/unlock/")
                .query(null)
                .build()
            val body = JSONObject().put("device_token", token).toString()
                .toRequestBody("application/json".toMediaType())
            val unlock = request.newBuilder().url(unlockUrl).post(body).build()
            val ok = runCatching { chain.proceed(unlock).use { it.isSuccessful } }.getOrDefault(false)
            if (ok) {
                response.close()
                return chain.proceed(request)
            }
        }
        JournalLockSession.serverLocked()
        return response
    }
}

/** What the interceptor (no DI) shares with [JournalLock]. */
object JournalLockSession {
    /** The enrolled phone's token while the app is unlocked in phone mode, else null. */
    @Volatile var silentToken: String? = null

    @Volatile var onServerLocked: (() -> Unit)? = null

    fun serverLocked() {
        silentToken = null
        onServerLocked?.invoke()
    }
}
