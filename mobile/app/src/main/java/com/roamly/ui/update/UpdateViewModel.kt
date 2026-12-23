package com.roamly.ui.update

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.api.VersionInfo
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.repository.UpdateCheck
import com.roamly.data.repository.UpdateRepository
import com.roamly.receiver.InstallResultReceiver
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import javax.inject.Inject

data class UpdateUiState(
    val currentVersion: String = "",
    val checking: Boolean = false,
    /** Non-null when a newer build than the installed one is available. */
    val available: VersionInfo? = null,
    /** True after a manual check that found nothing newer (transient UI note). */
    val upToDate: Boolean = false,
    val downloading: Boolean = false,
    val progress: Int = 0,
    val error: String? = null,
    /** User closed the "update available" banner for this session. */
    val bannerDismissed: Boolean = false,
    /** Set when install was blocked pending the "install unknown apps" grant. */
    val needsInstallPermission: Boolean = false,
    /** The "What's new" dialog is open. */
    val showChangelog: Boolean = false,
    /** Settings → "Get test builds": test builds are offered as updates too. */
    val testBuilds: Boolean = false,
)

private const val CHECK_THROTTLE_MS = 24L * 60 * 60 * 1000  // ~once/day

@HiltViewModel
class UpdateViewModel @Inject constructor(
    private val repo: UpdateRepository,
    private val prefs: UserPreferences,
) : ViewModel() {

    private val _state = MutableStateFlow(UpdateUiState(currentVersion = repo.currentVersionName()))
    val state: StateFlow<UpdateUiState> = _state

    init {
        viewModelScope.launch {
            prefs.testBuildsEnabled.collect { on -> _state.update { it.copy(testBuilds = on) } }
        }
        // The installer reports back to a receiver, not to us; surface its failures.
        // An in-memory flow, so collecting it costs nothing while idle.
        viewModelScope.launch {
            InstallResultReceiver.failures.collect { msg ->
                if (msg != null) {
                    _state.update { it.copy(error = msg, bannerDismissed = false) }
                    InstallResultReceiver.failures.value = null
                }
            }
        }
    }

    /** On-launch check: throttled to ~24h, silent, and a no-op with no server URL. */
    fun checkOnLaunch() {
        viewModelScope.launch {
            if (prefs.serverUrl.first().isNullOrBlank()) return@launch
            val now = System.currentTimeMillis()
            if (now - prefs.lastUpdateCheck.first() < CHECK_THROTTLE_MS) return@launch
            prefs.setLastUpdateCheck(now)
            val r = repo.checkForUpdate(prefs.testBuildsEnabled.first())
            if (r is UpdateCheck.Available) {
                _state.update { it.copy(available = r.info, currentVersion = r.currentVersion) }
            }
        }
    }

    /** Manual check from Settings — always runs and reports the outcome. */
    fun checkNow() {
        viewModelScope.launch { check() }
    }

    /** Turn test builds on or off, then check again: what was offered may no longer apply. */
    fun setTestBuilds(enabled: Boolean) {
        viewModelScope.launch {
            _state.update { it.copy(testBuilds = enabled, available = null, checking = true) }
            prefs.setTestBuildsEnabled(enabled)
            check()
        }
    }

    private suspend fun check() {
        _state.update { it.copy(checking = true, upToDate = false, error = null) }
        prefs.setLastUpdateCheck(System.currentTimeMillis())
        when (val r = repo.checkForUpdate(prefs.testBuildsEnabled.first())) {
            is UpdateCheck.Available ->
                _state.update { it.copy(checking = false, available = r.info, currentVersion = r.currentVersion, bannerDismissed = false) }
            UpdateCheck.UpToDate ->
                _state.update { it.copy(checking = false, upToDate = true, available = null) }
            UpdateCheck.Failed ->
                _state.update { it.copy(checking = false, error = "Couldn't check for updates") }
        }
    }

    /** Download the available APK and launch the system installer. */
    fun downloadAndInstall() {
        val info = _state.value.available ?: return
        // Re-show the banner so download progress is visible even if it was dismissed.
        _state.update { it.copy(showChangelog = false, bannerDismissed = false) }
        if (!repo.canInstall()) {
            _state.update { it.copy(needsInstallPermission = true) }
            if (!repo.openUnknownSourcesSettings()) {
                _state.update { it.copy(error = "Allow Roamly to install apps in Android settings, then try again") }
            }
            return
        }
        viewModelScope.launch {
            _state.update { it.copy(downloading = true, progress = 0, error = null, needsInstallPermission = false) }
            val file = repo.downloadApk(info, prefs.testBuildsEnabled.first()) { pct -> _state.update { s -> s.copy(progress = pct) } }
            if (file == null) {
                _state.update { it.copy(downloading = false, error = "Download failed") }
            } else if (!repo.verifyApk(file)) {
                file.delete()
                _state.update { it.copy(downloading = false, error = "Update failed verification — not installed") }
            } else {
                _state.update { it.copy(downloading = false) }
                if (!repo.install(file)) _state.update { it.copy(error = "Couldn't open the installer") }
            }
        }
    }

    fun openChangelog() = _state.update { if (it.available != null) it.copy(showChangelog = true) else it }

    fun closeChangelog() = _state.update { it.copy(showChangelog = false) }

    fun dismissBanner() = _state.update { it.copy(bannerDismissed = true) }
}
