package com.roamly.ui.auth

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.cache.DiskCache
import com.roamly.data.local.LocationStore
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.repository.AuthRepository
import com.roamly.data.repository.LoginResult
import com.roamly.data.repository.TripBlogRepository
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import javax.inject.Inject

data class LoginUiState(
    val serverUrl: String = "",
    /** The http address the user has already been warned about; a second Sign in goes ahead. */
    val insecureConfirmed: String? = null,
    val username: String = "",
    val password: String = "",
    val isLoading: Boolean = false,
    val error: String? = null,
    // New-device / signup email verification
    val needsVerification: Boolean = false,
    val verifyEmail: String = "",
    val verifyPurpose: String = "",
    val code: String = "",
    // TOTP two-factor auth (authenticator or backup code)
    val needsTotp: Boolean = false,
    val totpCode: String = "",
    // Whether the server can mail a code instead of the authenticator challenge,
    // and whether the emailed code currently showing was reached that way.
    val totpEmailAvailable: Boolean = false,
    val cameFromTotp: Boolean = false,
)

@HiltViewModel
class AuthViewModel @Inject constructor(
    private val prefs: UserPreferences,
    private val authRepository: AuthRepository,
    private val disk: DiskCache,
    private val store: LocationStore,
    private val pendingActivities: com.roamly.data.activity.PendingActivityStore,
    private val tripBlogs: TripBlogRepository,
    private val pushRegistrar: com.roamly.family.PushRegistrar,
    private val api: com.roamly.data.api.RoamlyApi,
    @dagger.hilt.android.qualifiers.ApplicationContext private val appContext: android.content.Context,
) : ViewModel() {

    private val _uiState = MutableStateFlow(LoginUiState())
    val uiState: StateFlow<LoginUiState> = _uiState

    // Logged in == we have a server + a session. Logging in is session-based and does
    // NOT need an API key — the key is only set up later for tracking. (Browsing
    // endpoints authenticate via the session cookie; the Bearer key, once created,
    // also satisfies them, so the app stays usable even if the cookie lapses.)
    val isLoggedIn: StateFlow<Boolean?> = combine(
        prefs.serverUrl,
        prefs.sessionId
    ) { url, sid -> !url.isNullOrBlank() && !sid.isNullOrBlank() }
        .stateIn(viewModelScope, SharingStarted.Eagerly, null)

    /** Drives RoamlyNavHost's bottom-nav item set. Reuses this already-created,
     *  already-prefs-holding ViewModel rather than adding a second one just for
     *  one boolean. */
    val simpleModeEnabled: StateFlow<Boolean> = prefs.simpleModeEnabled
        .stateIn(viewModelScope, SharingStarted.Eagerly, false)

    /** The featured trip blog: shows the Trip tab. Cached in prefs, refreshed
     *  from the server once signed in ([refreshFeaturedTrip]). */
    val featuredTripId: StateFlow<Int?> = prefs.featuredTripId
        .stateIn(viewModelScope, SharingStarted.Eagerly, null)

    val featuredTripName: StateFlow<String> = prefs.featuredTripName
        .stateIn(viewModelScope, SharingStarted.Eagerly, "")

    /** An activity is being recorded: the dock's record button pulses. */
    val recordingActive: StateFlow<Boolean> = prefs.activitySession
        .map { it != null }
        .stateIn(viewModelScope, SharingStarted.Eagerly, false)

    val username: StateFlow<String> = prefs.username
        .map { it.orEmpty() }
        .stateIn(viewModelScope, SharingStarted.Eagerly, "")

    /** Re-register this phone for Family Circle push (self-healing; see PushRegistrar). */
    fun registerPush() {
        viewModelScope.launch { runCatching { pushRegistrar.registerCurrent() } }
    }

    /** Pick up the unit saved on the web; silent on failure (the last one, or the phone's region, stays). */
    fun refreshUnits() {
        viewModelScope.launch {
            val unit = runCatching { api.getDistanceUnit().body()?.distanceUnit }.getOrNull() ?: return@launch
            com.roamly.ui.kit.Units.apply(appContext, unit)
        }
    }

    fun refreshFeaturedTrip() {
        viewModelScope.launch { tripBlogs.refreshFeatured() }
    }

    /** A hardware tracker is bonded over Bluetooth: shows the Tracker tab. */
    val trackerPaired: StateFlow<Boolean> = prefs.trackerBleAddress
        .map { it != null }
        .stateIn(viewModelScope, SharingStarted.Eagerly, false)

    fun onServerUrlChange(value: String) = _uiState.update { it.copy(serverUrl = value) }
    fun onUsernameChange(value: String) = _uiState.update { it.copy(username = value) }
    fun onPasswordChange(value: String) = _uiState.update { it.copy(password = value) }
    fun onCodeChange(value: String) = _uiState.update { it.copy(code = value.filter { c -> c.isDigit() }.take(6)) }
    // Digits only, up to 10 — long enough for either a 6-digit TOTP code or a 10-digit backup code.
    fun onTotpCodeChange(value: String) = _uiState.update { it.copy(totpCode = value.filter { c -> c.isDigit() }.take(10)) }

    fun login() {
        val state = _uiState.value
        if (state.serverUrl.isBlank() || state.username.isBlank() || state.password.isBlank()) {
            _uiState.update { it.copy(error = "All fields are required") }
            return
        }
        val server = when (val a = ServerAddress.parse(state.serverUrl)) {
            is ServerAddress.Invalid -> { _uiState.update { it.copy(error = a.message) }; return }
            is ServerAddress.Insecure -> if (state.insecureConfirmed != a.url) {
                _uiState.update {
                    it.copy(insecureConfirmed = a.url, error = "This address uses http://, so your password and location " +
                        "history would travel unencrypted. Use https:// if your server has it, or tap Sign in again to continue.")
                }
                return
            } else a.url
            is ServerAddress.Ok -> a.url
        }
        _uiState.update { it.copy(isLoading = true, error = null) }
        viewModelScope.launch {
            when (val result = authRepository.login(server, state.username, state.password)) {
                is LoginResult.Success -> _uiState.update { it.copy(isLoading = false) }
                is LoginResult.NeedsVerification -> _uiState.update {
                    it.copy(isLoading = false, error = null, needsVerification = true,
                        verifyEmail = result.email, verifyPurpose = result.purpose, code = "",
                        cameFromTotp = false)
                }
                is LoginResult.NeedsTotp -> _uiState.update {
                    it.copy(isLoading = false, error = null, needsTotp = true, totpCode = "",
                        totpEmailAvailable = result.emailAvailable, verifyEmail = result.email)
                }
                is LoginResult.Error -> _uiState.update { it.copy(isLoading = false, error = result.message) }
            }
        }
    }

    fun verify() {
        val state = _uiState.value
        if (state.code.length < 6) {
            _uiState.update { it.copy(error = "Enter the 6-digit code") }
            return
        }
        _uiState.update { it.copy(isLoading = true, error = null) }
        viewModelScope.launch {
            when (val result = authRepository.verifyCode(state.code)) {
                is LoginResult.Success -> _uiState.update { it.copy(isLoading = false, needsVerification = false) }
                is LoginResult.NeedsVerification -> _uiState.update { it.copy(isLoading = false) }
                is LoginResult.NeedsTotp -> _uiState.update { it.copy(isLoading = false) }
                is LoginResult.Error -> _uiState.update { it.copy(isLoading = false, error = result.message) }
            }
        }
    }

    fun cancelVerification() = _uiState.update {
        it.copy(needsVerification = false, code = "", error = null, cameFromTotp = false)
    }

    fun verifyTotp() {
        val state = _uiState.value
        if (state.totpCode.length < 6) {
            _uiState.update { it.copy(error = "Enter your authenticator or backup code") }
            return
        }
        _uiState.update { it.copy(isLoading = true, error = null) }
        viewModelScope.launch {
            when (val result = authRepository.verifyTotp(state.totpCode)) {
                is LoginResult.Success -> _uiState.update { it.copy(isLoading = false, needsTotp = false) }
                is LoginResult.NeedsVerification -> _uiState.update { it.copy(isLoading = false) }
                is LoginResult.NeedsTotp -> _uiState.update { it.copy(isLoading = false) }
                is LoginResult.Error -> _uiState.update { it.copy(isLoading = false, error = result.message) }
            }
        }
    }

    fun cancelTotp() = _uiState.update {
        it.copy(needsTotp = false, totpCode = "", error = null,
            totpEmailAvailable = false, cameFromTotp = false)
    }

    /** Ask the server to mail a code instead of the authenticator challenge. */
    fun useEmailCodeInstead() {
        _uiState.update { it.copy(isLoading = true, error = null) }
        viewModelScope.launch {
            when (val result = authRepository.switchToEmailCode()) {
                is LoginResult.NeedsVerification -> _uiState.update {
                    it.copy(isLoading = false, error = null, needsTotp = false, totpCode = "",
                        needsVerification = true, verifyEmail = result.email,
                        verifyPurpose = result.purpose, code = "", cameFromTotp = true)
                }
                is LoginResult.Error -> _uiState.update { it.copy(isLoading = false, error = result.message) }
                else -> _uiState.update { it.copy(isLoading = false) }
            }
        }
    }

    /** Go back to the authenticator challenge after switching to the emailed code. */
    fun useTotpInstead() {
        _uiState.update { it.copy(isLoading = true, error = null) }
        viewModelScope.launch {
            when (val result = authRepository.switchToTotp()) {
                // The server's reply carries no email-availability flag here; it hasn't
                // changed since login, so keep what we already know.
                is LoginResult.NeedsTotp -> _uiState.update {
                    it.copy(isLoading = false, error = null, needsVerification = false, code = "",
                        needsTotp = true, totpCode = "", cameFromTotp = false)
                }
                is LoginResult.Error -> _uiState.update { it.copy(isLoading = false, error = result.message) }
                else -> _uiState.update { it.copy(isLoading = false) }
            }
        }
    }

    fun logout() {
        viewModelScope.launch {
            disk.clearAll()
            store.clear()
            pendingActivities.clear()
            prefs.clear()
        }
    }
}
