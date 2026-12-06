package com.roamly.data.repository

import com.roamly.data.api.RoamlyApi
import com.roamly.data.prefs.UserPreferences
import com.roamly.di.DirectRequest
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import okhttp3.FormBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import org.json.JSONObject
import javax.inject.Inject
import javax.inject.Singleton

/** Outcome of a login attempt. */
sealed class LoginResult {
    object Success : LoginResult()
    /** Server emailed a code (new device / unverified signup); call [AuthRepository.verifyCode]. */
    data class NeedsVerification(val email: String, val purpose: String) : LoginResult()
    /**
     * Account has TOTP 2FA enabled; call [AuthRepository.verifyTotp] with an authenticator
     * or backup code. When [emailAvailable] the server can also mail a code instead —
     * see [AuthRepository.switchToEmailCode].
     */
    data class NeedsTotp(val emailAvailable: Boolean = false, val email: String = "") : LoginResult()
    data class Error(val message: String) : LoginResult()
}

@Singleton
class AuthRepository @Inject constructor(
    private val api: RoamlyApi,
    private val prefs: UserPreferences,
    private val okHttpClient: OkHttpClient,
    private val accountData: com.roamly.data.AccountData,
) {
    // Held between a NeedsVerification login and the follow-up verifyCode() call.
    // Kept in memory (not prefs.sessionId) so "logged in" doesn't flip true early.
    private var pendingSessionId: String? = null
    private var pendingBase: String? = null

    suspend fun login(serverUrl: String, username: String, password: String): LoginResult {
        return try {
            val base = serverUrl.trimEnd('/')
            rememberQueueOwner()  // before the stored account is overwritten
            // Nothing is stored until the server accepts the sign-in (finishLogin):
            // the requests below are DirectRequests, so they need no stored URL, and
            // a failed or abandoned attempt leaves the working account — its session
            // and the API key uploads run on — exactly as it was.

            val noRedirect = okHttpClient.newBuilder().followRedirects(false).build()

            val csrfToken = withContext(Dispatchers.IO) {
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/login/").get()
                    .header("X-Roamly-Client", "app").build()
                extractCookie(noRedirect.newCall(req).execute(), "csrftoken")
            } ?: return LoginResult.Error("Could not get CSRF token from server")

            val deviceCookie = prefs.deviceCookie.first()
            val loginResponse = withContext(Dispatchers.IO) {
                val body = FormBody.Builder()
                    .add("username", username).add("password", password)
                    .add("csrfmiddlewaretoken", csrfToken).build()
                val cookie = buildString {
                    append("csrftoken=").append(csrfToken)
                    if (!deviceCookie.isNullOrBlank()) append("; roamly_device=").append(deviceCookie)
                }
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/login/").post(body)
                    .header("X-Roamly-Client", "app")
                    .header("Cookie", cookie).build()
                noRedirect.newCall(req).execute()
            }

            // Any new device-trust token the server hands back, remember it.
            extractCookie(loginResponse, "roamly_device")?.let { prefs.setDeviceCookie(it) }

            when {
                loginResponse.code == 302 -> {
                    val sessionId = extractCookie(loginResponse, "sessionid")
                        ?: return LoginResult.Error("Invalid username or password")
                    finishLogin(base, username, sessionId)
                    LoginResult.Success
                }
                loginResponse.code == 200 -> {
                    // JSON signal from the app-aware login view.
                    val json = JSONObject(loginResponse.body?.string() ?: "{}")
                    when (json.optString("status")) {
                        "verify" -> {
                            pendingSessionId = extractCookie(loginResponse, "sessionid")
                            pendingBase = base
                            LoginResult.NeedsVerification(
                                email = json.optString("email"),
                                purpose = json.optString("purpose", "login"),
                            )
                        }
                        "totp_required" -> {
                            pendingSessionId = extractCookie(loginResponse, "sessionid")
                            pendingBase = base
                            LoginResult.NeedsTotp(
                                emailAvailable = json.optBoolean("email_available", false),
                                email = json.optString("email"),
                            )
                        }
                        else -> LoginResult.Error(json.optString("message", "Login failed"))
                    }
                }
                else -> LoginResult.Error(errorMessage(loginResponse))
            }
        } catch (e: Exception) {
            LoginResult.Error("${e.javaClass.simpleName}: ${e.message ?: "no message"}")
        }
    }

    /** Submit the emailed code to finish a NeedsVerification login. */
    suspend fun verifyCode(code: String): LoginResult {
        val base = pendingBase ?: return LoginResult.Error("Nothing to verify")
        val pending = pendingSessionId
        return try {
            val noRedirect = okHttpClient.newBuilder().followRedirects(false).build()
            // A fresh CSRF token (double-submit — any matching cookie+field value works).
            val csrfToken = withContext(Dispatchers.IO) {
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/login/").get()
                    .header("X-Roamly-Client", "app").build()
                extractCookie(noRedirect.newCall(req).execute(), "csrftoken")
            } ?: return LoginResult.Error("Could not get CSRF token")

            val deviceCookie = prefs.deviceCookie.first()
            val resp = withContext(Dispatchers.IO) {
                val body = FormBody.Builder()
                    .add("code", code).add("csrfmiddlewaretoken", csrfToken).build()
                val cookie = buildString {
                    append("csrftoken=").append(csrfToken)
                    if (!pending.isNullOrBlank()) append("; sessionid=").append(pending)
                    if (!deviceCookie.isNullOrBlank()) append("; roamly_device=").append(deviceCookie)
                }
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/verify/").post(body)
                    .header("X-Roamly-Client", "app")
                    .header("Cookie", cookie).build()
                noRedirect.newCall(req).execute()
            }

            extractCookie(resp, "roamly_device")?.let { prefs.setDeviceCookie(it) }

            if (resp.code == 200 && JSONObject(resp.body?.string() ?: "{}").optString("status") == "ok") {
                val sessionId = extractCookie(resp, "sessionid")
                    ?: return LoginResult.Error("Verified, but no session was returned")
                val username = prefs.username.first() ?: ""
                finishLogin(base, username, sessionId)
                pendingSessionId = null; pendingBase = null
                LoginResult.Success
            } else {
                LoginResult.Error(errorMessage(resp))
            }
        } catch (e: Exception) {
            LoginResult.Error("${e.javaClass.simpleName}: ${e.message ?: "no message"}")
        }
    }

    /** Submit an authenticator (or backup) code to finish a NeedsTotp login. */
    suspend fun verifyTotp(code: String): LoginResult {
        val base = pendingBase ?: return LoginResult.Error("Nothing to verify")
        val pending = pendingSessionId
        return try {
            val noRedirect = okHttpClient.newBuilder().followRedirects(false).build()
            val csrfToken = withContext(Dispatchers.IO) {
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/login/").get()
                    .header("X-Roamly-Client", "app").build()
                extractCookie(noRedirect.newCall(req).execute(), "csrftoken")
            } ?: return LoginResult.Error("Could not get CSRF token")

            val deviceCookie = prefs.deviceCookie.first()
            val resp = withContext(Dispatchers.IO) {
                val body = FormBody.Builder()
                    .add("code", code).add("csrfmiddlewaretoken", csrfToken).build()
                val cookie = buildString {
                    append("csrftoken=").append(csrfToken)
                    if (!pending.isNullOrBlank()) append("; sessionid=").append(pending)
                    if (!deviceCookie.isNullOrBlank()) append("; roamly_device=").append(deviceCookie)
                }
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/totp/").post(body)
                    .header("X-Roamly-Client", "app")
                    .header("Cookie", cookie).build()
                noRedirect.newCall(req).execute()
            }

            extractCookie(resp, "roamly_device")?.let { prefs.setDeviceCookie(it) }

            if (resp.code == 200 && JSONObject(resp.body?.string() ?: "{}").optString("status") == "ok") {
                val sessionId = extractCookie(resp, "sessionid")
                    ?: return LoginResult.Error("Verified, but no session was returned")
                val username = prefs.username.first() ?: ""
                finishLogin(base, username, sessionId)
                pendingSessionId = null; pendingBase = null
                LoginResult.Success
            } else {
                LoginResult.Error(errorMessage(resp))
            }
        } catch (e: Exception) {
            LoginResult.Error("${e.javaClass.simpleName}: ${e.message ?: "no message"}")
        }
    }

    /**
     * Swap the pending authenticator challenge for an emailed code (server route
     * `/totp/email/`), for a user who can't reach their authenticator app.
     * Only meaningful after a [LoginResult.NeedsTotp] carrying `emailAvailable`.
     */
    suspend fun switchToEmailCode(): LoginResult = switchChallenge("/totp/email/")

    /** Go back to the authenticator challenge after [switchToEmailCode] (`/verify/totp/`). */
    suspend fun switchToTotp(): LoginResult = switchChallenge("/verify/totp/")

    /**
     * POST an empty form to a challenge-switching endpoint, carrying the pending
     * session so the server can move its own pending state, and map the JSON back
     * onto a LoginResult. Neither endpoint can complete a login, so a `Success`
     * is never a valid answer here.
     */
    private suspend fun switchChallenge(path: String): LoginResult {
        val base = pendingBase ?: return LoginResult.Error("Nothing to verify")
        val pending = pendingSessionId
        return try {
            val noRedirect = okHttpClient.newBuilder().followRedirects(false).build()
            val csrfToken = withContext(Dispatchers.IO) {
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/login/").get()
                    .header("X-Roamly-Client", "app").build()
                extractCookie(noRedirect.newCall(req).execute(), "csrftoken")
            } ?: return LoginResult.Error("Could not get CSRF token")

            val resp = withContext(Dispatchers.IO) {
                val body = FormBody.Builder().add("csrfmiddlewaretoken", csrfToken).build()
                val cookie = buildString {
                    append("csrftoken=").append(csrfToken)
                    if (!pending.isNullOrBlank()) append("; sessionid=").append(pending)
                }
                val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base$path").post(body)
                    .header("X-Roamly-Client", "app")
                    .header("Cookie", cookie).build()
                noRedirect.newCall(req).execute()
            }
            extractCookie(resp, "sessionid")?.let { pendingSessionId = it }

            val json = JSONObject(resp.body?.string() ?: "{}")
            when (json.optString("status")) {
                "verify" -> LoginResult.NeedsVerification(
                    email = json.optString("email"),
                    purpose = json.optString("purpose", "login"),
                )
                "totp_required" -> LoginResult.NeedsTotp()
                else -> LoginResult.Error(json.optString("message", "Could not switch method"))
            }
        } catch (e: Exception) {
            LoginResult.Error("${e.javaClass.simpleName}: ${e.message ?: "no message"}")
        }
    }

    /**
     * Record who the queue belongs to before a sign-in overwrites the stored
     * account. Also covers installs from before the queue had an owner.
     */
    private suspend fun rememberQueueOwner() {
        val key = prefs.apiKey.first()?.takeIf { it.isNotBlank() }
        val stored = prefs.queueOwner()
        if (stored != null) {
            // A stored key belongs to the last successful sign-in.
            if (key != null) prefs.setQueueOwner(stored.copy(apiKey = key))
            return
        }
        val base = prefs.serverUrl.first()?.takeIf { it.isNotBlank() } ?: return
        val user = prefs.username.first()?.takeIf { it.isNotBlank() } ?: return
        prefs.setQueueOwner(QueueOwner(serverIdentity(base), user, key))
    }

    private suspend fun finishLogin(base: String, username: String, sessionId: String) {
        // A session that expired leaves the queue in place for the same account
        // to deliver. Anyone else signing in must not receive it.
        val key = fetchApiKey(base, sessionId)
        val owner = QueueOwner(serverIdentity(base), username, key)
        val previous = prefs.queueOwner()
        val same = previous != null && isSameAccount(previous, owner)
        if (previous != null && !same) accountData.discardQueued()
        // The key fetch can fail on a flaky connection; the same account's stored
        // key is still good, so keep it rather than stop uploads until next sign-in.
        val keep = if (key == null && same) prefs.apiKey.first()?.takeIf { it.isNotBlank() } else null
        prefs.save(base, sessionId, key ?: keep ?: "", username)
        prefs.setQueueOwner(owner)
        prefs.setDeviceIdIfUnset(defaultDeviceId())
        accountData.signedIn()
    }

    /**
     * The account's tracking key, asked for with the new session before it is
     * stored, so nothing can upload until the queue's owner has been checked.
     */
    private suspend fun fetchApiKey(base: String, sessionId: String): String? = runCatching {
        withContext(Dispatchers.IO) {
            val req = Request.Builder().tag(DirectRequest::class.java, DirectRequest).url("$base/api/keys/app/").post(FormBody.Builder().build())
                .header("X-Roamly-Client", "app")
                .header("Cookie", "sessionid=$sessionId").build()
            okHttpClient.newBuilder().followRedirects(false).build().newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) null
                else JSONObject(resp.body?.string() ?: "{}").optString("key").takeIf { it.isNotBlank() }
            }
        }
    }.getOrNull()

    private fun extractCookie(resp: Response, name: String): String? =
        resp.headers("Set-Cookie")
            .firstOrNull { it.startsWith("$name=") }
            ?.substringAfter("$name=")?.substringBefore(";")
            ?.takeIf { it.isNotBlank() }

    private fun errorMessage(resp: Response): String = try {
        val body = resp.body?.string() ?: ""
        if (body.startsWith("{")) JSONObject(body).optString("message", "Login failed (${resp.code})")
        else "Login failed (${resp.code})"
    } catch (e: Exception) { "Login failed (${resp.code})" }

    /**
     * Obtain the account's single durable tracking key, creating it once if absent.
     * Idempotent on the server (`/api/keys/app/`). Saves it locally.
     */
    suspend fun ensureApiKey(): Result<String> {
        return try {
            val resp = api.ensureAppApiKey()
            if (!resp.isSuccessful) return Result.Error("Could not get API key (${resp.code()})")
            val key = resp.body()?.key ?: return Result.Error("API key response was empty")
            prefs.setApiKey(key)
            Result.Success(key)
        } catch (e: Exception) {
            Result.Error("${e.javaClass.simpleName}: ${e.message ?: "no message"}")
        }
    }

    /** A friendly, URL-safe id derived from the phone model, e.g. "pixel-8-pro". */
    private fun defaultDeviceId(): String {
        val raw = "${android.os.Build.MODEL}".trim().ifBlank { "android" }
        val slug = raw.lowercase().replace(Regex("[^a-z0-9]+"), "-").trim('-').ifBlank { "android" }
        val suffix = (1000..9999).random()
        return "$slug-$suffix"
    }
}
