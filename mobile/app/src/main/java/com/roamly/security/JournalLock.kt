package com.roamly.security

import android.os.Build
import androidx.fragment.app.FragmentActivity
import com.roamly.data.api.JournalLockBody
import com.roamly.data.api.JournalLockState
import com.roamly.data.api.JournalSettingsBody
import com.roamly.data.api.JournalUnlockRequestDto
import com.roamly.data.api.RoamlyApi
import com.roamly.data.prefs.UserPreferences
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject
import retrofit2.Response
import javax.inject.Inject
import javax.inject.Singleton

/**
 * The journal lock on this phone (server rules: tracker/journal_lock.py).
 *
 * The account turns the lock on; each phone picks how it unlocks:
 * [METHOD_PHONE] (its own fingerprint/face/screen lock, then a device token
 * the server gave it at enrollment) or [METHOD_PIN] (the account's Roamly PIN,
 * checked by the server). An unlock lives in this app's server session, so the
 * server is the source of truth. The app locks again when it is closed (see
 * [appClosed] and the first [refresh] of a new run), not when it merely goes to
 * the background; the server still forgets an unlock after 15 idle minutes.
 */
@Singleton
class JournalLock @Inject constructor(
    private val api: RoamlyApi,
    private val prefs: UserPreferences,
) {
    enum class Status { UNKNOWN, OFF, LOCKED, UNLOCKED }

    /** A failed step, with what the server says is needed next ("password", "totp_code", "enroll", "pin"). */
    data class Failure(val message: String, val need: String? = null)

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private val _status = MutableStateFlow(Status.UNKNOWN)
    val status: StateFlow<Status> = _status

    private val _server = MutableStateFlow<JournalLockState?>(null)
    val server: StateFlow<JournalLockState?> = _server

    /** Counts relocks, so screens holding journal text can drop it. */
    private val _relocks = MutableStateFlow(0)
    val relocks: StateFlow<Int> = _relocks

    init {
        JournalLockSession.onServerLocked = { markLocked() }
    }

    /** The app was closed (swiped away, backed out of) while the process lives
     *  on, e.g. for the tracking service, so [refresh]'s new-run relock won't
     *  come. Lock here instead. */
    fun appClosed() {
        if (_status.value == Status.UNLOCKED) lock()
    }

    // ── State ──────────────────────────────────────────────────────────────

    /** True until the first refresh of this app run (see [refresh]). */
    private var freshRun = true
    private val refreshMutex = Mutex()

    suspend fun refresh(): JournalLockState? = refreshMutex.withLock {
        if (freshRun) {
            // A new app run: the server may still hold the unlock from before
            // the app was swiped away or killed. Opening the app is coming
            // back to it, so lock first.
            freshRun = false
            runCatching { api.journalRelock() }
        }
        val r = runCatching { api.journalLockState() }.getOrNull() ?: return _server.value
        val s = r.body().takeIf { r.isSuccessful } ?: return _server.value
        apply(s)
        s
    }

    private suspend fun apply(s: JournalLockState) {
        _server.value = s
        prefs.setHideQuickNotes(s.hideQuickNotes)
        if (!s.enabled) {
            JournalLockSession.silentToken = null
            _status.value = Status.OFF
        } else if (s.unlocked) {
            onUnlocked()
        } else {
            markLocked()
        }
    }

    private suspend fun onUnlocked() {
        JournalLockSession.silentToken =
            if (prefs.journalUnlockMethod.first() == METHOD_PHONE) prefs.journalDeviceToken.first() else null
        _status.value = Status.UNLOCKED
    }

    private fun markLocked() {
        JournalLockSession.silentToken = null
        if (_status.value == Status.UNLOCKED) _relocks.value += 1
        if (_status.value != Status.OFF) _status.value = Status.LOCKED
    }

    /** Lock now, here and in this app's server session. */
    fun lock() {
        markLocked()
        relockJob = scope.launch { runCatching { api.journalRelock() } }
    }

    /** The relock still on its way to the server. An unlock waits for it, or
     *  the relock could land after the unlock and undo it. */
    @Volatile private var relockJob: kotlinx.coroutines.Job? = null

    private suspend fun relockSent() {
        relockJob?.join()
    }

    // ── Unlocking ──────────────────────────────────────────────────────────

    suspend fun unlockWithPhone(activity: FragmentActivity): Failure? {
        val token = prefs.journalDeviceToken.first()
            ?: return Failure("This phone isn't set up to unlock journals.", "enroll")
        when (val o = BiometricGate.authenticate(activity, "Unlock journals")) {
            BiometricGate.Outcome.Passed -> Unit
            BiometricGate.Outcome.Cancelled -> return Failure("")
            is BiometricGate.Outcome.Failed -> return Failure(o.message)
        }
        relockSent()
        val fail = post { api.journalUnlock(JournalLockBody(deviceToken = token)) }
        if (fail?.need == "enroll") prefs.setJournalUnlock(null)
        return fail ?: run { refresh(); null }
    }

    suspend fun unlockWithPin(pin: String): Failure? {
        relockSent()
        return post { api.journalUnlock(JournalLockBody(pin = pin)) } ?: run { refresh(); null }
    }

    suspend fun unlockWithPassword(password: String, totp: String?): Failure? {
        relockSent()
        return post { api.journalUnlock(JournalLockBody(password = password, totpCode = totp?.ifBlank { null })) }
            ?: run { refresh(); null }
    }

    suspend fun emailPinReset(): Failure? = post { api.journalPinReset() }

    // ── Setting up ─────────────────────────────────────────────────────────

    /**
     * Use this phone's own lock. With the account lock off this turns it on and
     * needs [password]; with it on, journals must already be unlocked here.
     */
    suspend fun enrollPhone(activity: FragmentActivity, password: String?): Failure? {
        when (val o = BiometricGate.authenticate(activity, "Use this phone to unlock journals")) {
            BiometricGate.Outcome.Passed -> Unit
            BiometricGate.Outcome.Cancelled -> return Failure("")
            is BiometricGate.Outcome.Failed -> return Failure(o.message)
        }
        val label = "${Build.MANUFACTURER.replaceFirstChar { it.uppercase() }} ${Build.MODEL}".trim()
        val r = runCatching { api.journalLockEnroll(JournalLockBody(password = password, label = label)) }
            .getOrElse { return Failure(it.message ?: "Couldn't reach the server.") }
        val raw = if (r.isSuccessful) r.body()?.string() else null
        if (raw == null) return failureOf(r)
        val json = JSONObject(raw)
        prefs.setJournalUnlock(METHOD_PHONE, json.optString("device_token"), json.optInt("device_id"))
        refresh()
        return null
    }

    /** Use the account PIN on this phone, setting or changing it (needs the password). */
    suspend fun usePin(pin: String, password: String): Failure? {
        val fail = post { api.journalLockSetup(JournalLockBody(pin = pin, password = password)) }
        if (fail != null) return fail
        prefs.setJournalUnlock(METHOD_PIN)
        refresh()
        return null
    }

    /** Use the PIN the account already has, after it unlocked journals here. */
    suspend fun chooseExistingPin() {
        prefs.setJournalUnlock(METHOD_PIN)
    }

    suspend fun disable(password: String, totp: String?): Failure? {
        val fail = post { api.journalLockDisable(JournalLockBody(password = password, totpCode = totp?.ifBlank { null })) }
        if (fail == null) {
            prefs.setJournalUnlock(null)
            refresh()
        }
        return fail
    }

    suspend fun setHideQuickNotes(hide: Boolean): Failure? {
        prefs.setHideQuickNotes(hide)
        return post { api.journalSettings(JournalSettingsBody(hideQuickNotes = hide)) }
    }

    // ── Approving a browser ────────────────────────────────────────────────

    suspend fun pendingRequests(): List<JournalUnlockRequestDto> =
        runCatching { api.journalUnlockRequests().body()?.requests }.getOrNull().orEmpty()

    suspend fun approveWithPhone(activity: FragmentActivity, id: Int, label: String): Failure? {
        val token = prefs.journalDeviceToken.first()
            ?: return Failure("This phone isn't set up to unlock journals.", "enroll")
        when (val o = BiometricGate.authenticate(activity, "Unlock journals on $label?")) {
            BiometricGate.Outcome.Passed -> Unit
            BiometricGate.Outcome.Cancelled -> return Failure("")
            is BiometricGate.Outcome.Failed -> return Failure(o.message)
        }
        return post { api.journalUnlockApprove(id, JournalLockBody(deviceToken = token)) }
    }

    suspend fun approveWithPin(id: Int, pin: String): Failure? =
        post { api.journalUnlockApprove(id, JournalLockBody(pin = pin)) }

    suspend fun deny(id: Int) {
        runCatching { api.journalUnlockDeny(id) }
    }

    // ── Helpers ────────────────────────────────────────────────────────────

    private suspend fun post(call: suspend () -> Response<okhttp3.ResponseBody>): Failure? {
        val r = runCatching { call() }.getOrElse { return Failure(it.message ?: "Couldn't reach the server.") }
        if (r.isSuccessful) {
            r.body()?.close()
            return null
        }
        return failureOf(r)
    }

    private fun failureOf(r: Response<*>): Failure {
        val json = runCatching { JSONObject(r.errorBody()?.string().orEmpty()) }.getOrNull()
        val msg = json?.optString("error")?.takeIf { it.isNotBlank() && it != "journal_locked" }
            ?: if (r.code() == 423) "Unlock journals first." else "Something went wrong (${r.code()})."
        return Failure(msg, json?.optString("need")?.takeIf { it.isNotBlank() })
    }

    companion object {
        const val METHOD_PHONE = "phone"
        const val METHOD_PIN = "pin"
    }
}
