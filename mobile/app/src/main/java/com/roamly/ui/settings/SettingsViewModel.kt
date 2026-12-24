package com.roamly.ui.settings

import android.content.Context
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import androidx.work.WorkInfo
import androidx.work.WorkManager
import com.roamly.data.api.DiagnosticsResponse
import com.roamly.data.cache.DiskCache
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.repository.LocationRepository
import com.roamly.tracking.CsvPointLogger
import com.roamly.tracking.LocationTrackingService
import com.roamly.tracking.TrackingCoordinator
import com.roamly.tracking.UploadWorker
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.flow.*
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import javax.inject.Inject

data class SettingsUiState(
    // Connection
    val serverUrl: String = "",
    val username: String = "",
    val deviceId: String = "",
    val apiKey: String = "",
    /** null = follow system; the switch falls back to the system theme for display. */
    val darkModeOverride: Boolean? = null,
    val hapticsEnabled: Boolean = true,
    // Evening "what did you do today?" reminder
    val noteReminderEnabled: Boolean = true,
    val noteReminderMinute: Int = com.roamly.notes.QuickNoteReminder.DEFAULT_MINUTE_OF_DAY,
    // Tracking
    val isTracking: Boolean = false,
    val trackingIntervalSecs: Int = 30,
    val maxAccuracyM: Int = 100,
    val locationPriority: String = "auto",
    val autoStartTracking: Boolean = true,
    val syncOnMobileData: Boolean = true,
    val suppressStationaryDrift: Boolean = true,
    val adaptiveIntervalEnabled: Boolean = false,
    val slowWhenStill: Boolean = false,
    /** Stored Boost end (epoch ms); 0 = off. See [com.roamly.tracking.Boost]. */
    val boostUntilMs: Long = 0L,
    /** An activity is being recorded; it outranks Boost while it runs. */
    val activityRecording: Boolean = false,
    /** Tracking is paused from the notification; Boost records nothing until Resume. */
    val trackingPaused: Boolean = false,
    val cellLoggingEnabled: Boolean = false,
    val batteryLoggingEnabled: Boolean = false,
    val appUseLoggingEnabled: Boolean = false,
    /** Android's Usage access, which only its own settings screen can grant. */
    val usageAccess: Boolean = false,
    val simpleModeEnabled: Boolean = false,
    val mapLayout: com.roamly.data.prefs.MapLayout = com.roamly.data.prefs.MapLayout.CLASSIC,
    val batteryOptimizationDisabled: Boolean = false,
    val csvPath: String = "",
    // Sync status
    val lastSyncTime: Long = 0L,
    val lastSyncSuccess: Boolean = false,
    val lastSyncCount: Int = 0,
    val lastSyncError: String = "",
    val isSyncing: Boolean = false,
    val isRefreshing: Boolean = false,
    /** Points logged locally but not yet uploaded. */
    val cachedPointCount: Int = 0,
    /** Everything sign-out would delete; read when the sign-out dialog opens. */
    val unsent: com.roamly.data.Unsent? = null,
    // API key (mandatory for tracking) — prompt shown when starting without one
    val apiKeyRequired: Boolean = false,
    val apiKeyBusy: Boolean = false,
    val apiKeyError: String? = null,
)

@HiltViewModel
class SettingsViewModel @Inject constructor(
    private val prefs: UserPreferences,
    private val disk: DiskCache,
    private val store: com.roamly.data.local.LocationStore,
    private val authRepository: com.roamly.data.repository.AuthRepository,
    private val locationRepository: LocationRepository,
    private val db: com.roamly.tracking.TrackingDatabase,
    private val statsCache: com.roamly.ui.stats.StatsCache,
    private val pendingActivities: com.roamly.data.activity.PendingActivityStore,
    private val accountData: com.roamly.data.AccountData,
    @ApplicationContext private val context: Context,
) : ViewModel() {

    private val _state = MutableStateFlow(SettingsUiState())
    val uiState: StateFlow<SettingsUiState> = _state.asStateFlow()

    init {
        collect(prefs.serverUrl)             { v -> _state.update { it.copy(serverUrl = v ?: "") } }
        collect(prefs.username)              { v -> _state.update { it.copy(username = v ?: "") } }
        collect(prefs.deviceId)              { v -> _state.update { it.copy(deviceId = v ?: "") } }
        collect(prefs.apiKey)                { v -> _state.update { it.copy(apiKey = v ?: "") } }
        collect(prefs.darkMode)              { v -> _state.update { it.copy(darkModeOverride = v) } }
        collect(prefs.hapticsEnabled)        { v -> _state.update { it.copy(hapticsEnabled = v) } }
        collect(prefs.isTrackingActive)      { v -> _state.update { it.copy(isTracking = v) } }
        collect(prefs.trackingIntervalSecs)  { v -> _state.update { it.copy(trackingIntervalSecs = v) } }
        collect(prefs.maxAccuracyM)          { v -> _state.update { it.copy(maxAccuracyM = v) } }
        collect(prefs.locationPriority)      { v -> _state.update { it.copy(locationPriority = v) } }
        collect(prefs.autoStartTracking)     { v -> _state.update { it.copy(autoStartTracking = v) } }
        collect(prefs.syncOnMobileData)      { v -> _state.update { it.copy(syncOnMobileData = v) } }
        collect(prefs.suppressStationaryDrift) { v -> _state.update { it.copy(suppressStationaryDrift = v) } }
        collect(prefs.adaptiveIntervalEnabled) { v -> _state.update { it.copy(adaptiveIntervalEnabled = v) } }
        collect(prefs.slowWhenStill) { v -> _state.update { it.copy(slowWhenStill = v) } }
        collect(prefs.boostUntilMs) { v -> _state.update { it.copy(boostUntilMs = v) } }
        collect(prefs.trackingPaused) { v -> _state.update { it.copy(trackingPaused = v) } }
        collect(prefs.activitySession) { v -> _state.update { it.copy(activityRecording = v != null && !v.paused) } }
        collect(prefs.cellLoggingEnabled) { v -> _state.update { it.copy(cellLoggingEnabled = v) } }
        collect(prefs.batteryLoggingEnabled) { v -> _state.update { it.copy(batteryLoggingEnabled = v) } }
        collect(prefs.appUseLoggingEnabled) { v -> _state.update { it.copy(appUseLoggingEnabled = v) } }
        collect(prefs.simpleModeEnabled)       { v -> _state.update { it.copy(simpleModeEnabled = v) } }
        collect(prefs.mapLayout)               { v -> _state.update { it.copy(mapLayout = v) } }
        collect(prefs.noteReminderEnabled)     { v -> _state.update { it.copy(noteReminderEnabled = v) } }
        collect(prefs.noteReminderMinute)      { v -> _state.update { it.copy(noteReminderMinute = v) } }
        collect(prefs.lastSyncTime)          { v -> _state.update { it.copy(lastSyncTime = v) } }
        collect(prefs.lastSyncSuccess)       { v -> _state.update { it.copy(lastSyncSuccess = v) } }
        collect(prefs.lastSyncCount)         { v -> _state.update { it.copy(lastSyncCount = v) } }
        collect(prefs.lastSyncError)         { v -> _state.update { it.copy(lastSyncError = v) } }
        _state.update {
            it.copy(
                batteryOptimizationDisabled = TrackingCoordinator.isIgnoringBatteryOptimizations(context),
                csvPath = CsvPointLogger.csvPath(context),
            )
        }

        viewModelScope.launch {
            WorkManager.getInstance(context)
                .getWorkInfosByTagFlow(UploadWorker.ONETIME_TAG)
                .collect { infos ->
                    // Only RUNNING is actually syncing. An ENQUEUED one-time worker is
                    // just waiting (network constraint, or backoff after a failed try),
                    // which previously made the indicator stick on "Syncing…" forever.
                    val syncing = infos.any { it.state == WorkInfo.State.RUNNING }
                    _state.update { it.copy(isSyncing = syncing) }
                }
        }

        collect(db.pointDao().unsyncedCountFlow()) { n ->
            _state.update { it.copy(cachedPointCount = n) }
        }
    }

    private fun <T> collect(flow: Flow<T>, update: (T) -> Unit) {
        viewModelScope.launch { flow.collect { update(it) } }
    }

    // ── Actions ────────────────────────────────────────────────────────────

    fun toggleTracking() {
        if (_state.value.isTracking) stopTrackingCompletely()
        else startTracking()
    }

    private fun startTracking() {
        // An API key is mandatory for tracking (it authenticates location uploads).
        // If none is set, prompt the user to create one in-app or enter their own
        // instead of silently starting a tracker that can never sync.
        if (_state.value.apiKey.isBlank()) {
            _state.update { it.copy(apiKeyRequired = true, apiKeyError = null) }
            return
        }
        doStartTracking()
    }

    private fun doStartTracking() {
        // Starting tracking implies it should survive reboots by default; the user
        // can still turn "start on boot" off afterward for a start-now-only session.
        // The Doze battery-optimization exemption is gated *before* this in the UI
        // (the block-until-granted screen), so by here it's either granted or the user
        // has explicitly chosen the degraded path.
        viewModelScope.launch {
            prefs.setAutoStartTracking(true)
            // An explicit Start means capture now, whatever a past Pause left stored.
            prefs.setTrackingPaused(false)
            LocationTrackingService.start(context)
        }
    }

    /** Create (or reuse) the account's single durable tracking key, then continue
     *  starting tracking. Idempotent — never spawns duplicate keys. */
    fun createApiKey() {
        viewModelScope.launch {
            _state.update { it.copy(apiKeyBusy = true, apiKeyError = null) }
            when (val result = authRepository.ensureApiKey()) {
                is com.roamly.data.repository.Result.Success -> {
                    _state.update { it.copy(apiKeyBusy = false, apiKeyRequired = false) }
                    doStartTracking()
                }
                is com.roamly.data.repository.Result.Error ->
                    _state.update { it.copy(apiKeyBusy = false, apiKeyError = result.message) }
            }
        }
    }

    fun dismissApiKeyRequired() {
        _state.update { it.copy(apiKeyRequired = false, apiKeyError = null) }
    }

    /** The Stop button (after its confirmation). Tears the whole stack down so
     *  tracking is completely off and stays off across reboot. */
    fun stopTrackingCompletely() {
        viewModelScope.launch { TrackingCoordinator.stopCompletely(context, prefs) }
    }

    /** "Sign in again" from the You tab: only the session goes, so the login screen
     *  opens and the same account keeps everything still waiting to upload. */
    fun signInAgain() {
        viewModelScope.launch { prefs.clearSession() }
    }

    fun checkUnsent() {
        viewModelScope.launch { _state.update { it.copy(unsent = accountData.unsent()) } }
    }

    /** Sign-out's "Upload now": push points and trip posts, then count again. */
    fun uploadBeforeSignOut() {
        syncNow()
        com.roamly.tripblog.TripPostWorker.schedule(context)
    }

    fun syncNow() {
        viewModelScope.launch {
            UploadWorker.scheduleNow(context, prefs.syncOnMobileData.first(), replace = true)
        }
    }

    /** Pull-to-refresh: kick a sync and re-read live state, holding the spinner until
     *  the upload actually finishes (or 8s elapse so it can never stick). */
    fun refresh() {
        viewModelScope.launch {
            _state.update { it.copy(isRefreshing = true) }
            refreshBatteryOptimizationState()
            UploadWorker.scheduleNow(context, prefs.syncOnMobileData.first(), replace = true)
            withTimeoutOrNull(8_000) {
                WorkManager.getInstance(context)
                    .getWorkInfosByTagFlow(UploadWorker.ONETIME_TAG)
                    // Skip the current snapshot so a lingering already-finished WorkInfo
                    // can't end the refresh instantly; wait for the fresh run to finish.
                    .drop(1)
                    .first { infos -> infos.isNotEmpty() && infos.all { it.state.isFinished } }
            }
            _state.update { it.copy(isRefreshing = false) }
        }
    }

    fun setDeviceId(id: String) {
        viewModelScope.launch { prefs.setDeviceId(id.trim()) }
    }

    fun setApiKey(key: String) {
        viewModelScope.launch { prefs.setApiKey(key.trim()) }
    }

    fun setTrackingIntervalSecs(secs: Int) {
        viewModelScope.launch { prefs.setTrackingIntervalSecs(secs.coerceIn(5, 120)) }
    }

    fun setMaxAccuracyM(metres: Int) {
        viewModelScope.launch { prefs.setMaxAccuracyM(metres.coerceAtLeast(1)) }
    }

    fun setLocationPriority(priority: String) {
        viewModelScope.launch { prefs.setLocationPriority(priority) }
    }

    fun setAutoStartTracking(enabled: Boolean) {
        viewModelScope.launch {
            prefs.setAutoStartTracking(enabled)
            if (enabled) TrackingCoordinator.resumeTrackingIfNeeded(context, prefs)
        }
    }

    fun setSyncOnMobileData(enabled: Boolean) {
        viewModelScope.launch {
            prefs.setSyncOnMobileData(enabled)
            UploadWorker.reschedulePeriodic(context, enabled)
            if (_state.value.isTracking) UploadWorker.scheduleNow(context, enabled)
        }
    }

    fun setCellLoggingEnabled(enabled: Boolean) {
        viewModelScope.launch { prefs.setCellLoggingEnabled(enabled) }
    }

    fun setBatteryLoggingEnabled(enabled: Boolean) {
        // Time while the log is off is not recorded later either.
        com.roamly.tracking.AppUseLog.clear(context)
        viewModelScope.launch { prefs.setBatteryLoggingEnabled(enabled) }
    }

    fun setAppUseLoggingEnabled(enabled: Boolean) {
        com.roamly.tracking.AppUseLog.clear(context)
        viewModelScope.launch { prefs.setAppUseLoggingEnabled(enabled) }
    }

    fun refreshUsageAccess() {
        _state.update { it.copy(usageAccess = com.roamly.tracking.AppUseLog.hasAccess(context)) }
    }

    fun setSuppressStationaryDrift(enabled: Boolean) {
        viewModelScope.launch { prefs.setSuppressStationaryDrift(enabled) }
    }

    fun setSlowWhenStill(enabled: Boolean) {
        viewModelScope.launch { prefs.setSlowWhenStill(enabled) }
    }

    /** Start Boost for [minutes] from now, or until ended when null. Replaces any running Boost. */
    fun startBoost(minutes: Int?) {
        val until = com.roamly.tracking.Boost.untilFor(minutes, System.currentTimeMillis())
        viewModelScope.launch { prefs.setBoostUntilMs(until) }
    }

    fun endBoost() {
        viewModelScope.launch { prefs.setBoostUntilMs(0L) }
    }

    fun setAdaptiveIntervalEnabled(enabled: Boolean) {
        viewModelScope.launch { prefs.setAdaptiveIntervalEnabled(enabled) }
    }

    /** Turning Simple Mode on also forces adaptive interval on (prefs.setSimpleModeEnabled
     *  does both in one edit) -- refresh both here so the two switches agree immediately
     *  rather than waiting for the adaptive-interval collector's next emission. */
    /** The beta one-handed map: on picks the right-hand layout (a left / right choice comes later). */
    fun setOneHandedMap(on: Boolean) {
        val layout = if (on) com.roamly.data.prefs.MapLayout.ONE_HAND_RIGHT else com.roamly.data.prefs.MapLayout.CLASSIC
        _state.update { it.copy(mapLayout = layout) }
        viewModelScope.launch { prefs.setMapLayout(layout) }
    }

    fun setSimpleModeEnabled(enabled: Boolean) {
        viewModelScope.launch {
            prefs.setSimpleModeEnabled(enabled)
            _state.update {
                it.copy(simpleModeEnabled = enabled, adaptiveIntervalEnabled = it.adaptiveIntervalEnabled || enabled)
            }
        }
    }

    fun refreshBatteryOptimizationState() {
        _state.update {
            it.copy(batteryOptimizationDisabled = TrackingCoordinator.isIgnoringBatteryOptimizations(context))
        }
    }

    fun setHapticsEnabled(enabled: Boolean) {
        com.roamly.ui.kit.HapticSettings.enabled = enabled
        viewModelScope.launch { prefs.setHapticsEnabled(enabled) }
    }

    /** null = follow the system; true/false = always dark/light. */
    fun setThemeOverride(dark: Boolean?) {
        viewModelScope.launch {
            if (dark == null) prefs.clearDarkMode() else prefs.setDarkMode(dark)
            // Home-screen widgets follow the app's theme switch; redraw them (maps included).
            com.roamly.widget.WidgetUpdates.refreshNow(context, mapsOnly = true)
        }
    }

    fun setDarkMode(enabled: Boolean) {
        viewModelScope.launch {
            prefs.setDarkMode(enabled)
            com.roamly.widget.WidgetUpdates.refreshNow(context, mapsOnly = true)
        }
    }

    /** Save the evening reminder and re-arm (or cancel) its alarm to match. */
    fun setNoteReminder(enabled: Boolean, minuteOfDay: Int) {
        viewModelScope.launch {
            prefs.setNoteReminder(enabled, minuteOfDay)
            com.roamly.notes.QuickNoteReminder.scheduleFromPrefs(context, prefs)
        }
    }

    fun fetchDiagnostics(
        deviceId: String?,
        hours: Int,
        onResult: (DiagnosticsResponse?, String?) -> Unit,
    ) {
        viewModelScope.launch {
            try {
                val result = locationRepository.getDiagnostics(deviceId, hours)
                onResult(result, null)
            } catch (e: Exception) {
                onResult(null, e.message ?: "Failed to load diagnostics")
            }
        }
    }

    fun logout(onLoggedOut: () -> Unit) {
        viewModelScope.launch {
            LocationTrackingService.stop(context)
            // Let the service write out its buffer first, so the wipe catches it.
            kotlinx.coroutines.delay(1_500L)
            accountData.discardQueued()
            disk.clearAll()
            store.clear()
            // Process-lived and therefore NOT covered by disk.clearAll() — without
            // this the next account to sign in on this device sees the previous
            // one's figures until its first refresh lands.
            statsCache.clear()
            // The opening animation's outlines say where this account has been.
            com.roamly.data.intro.IntroStore.clear(context)
            pendingActivities.clear()
            prefs.clear()
            // Home-screen widgets: drop the drawn maps (they show where this account
            // has been) and repaint into the signed-out state. The figures they read
            // are in DiskCache, which clearAll() above already wiped.
            com.roamly.widget.RoamlyWidgets.clearForSignOut(context)
            onLoggedOut()
        }
    }
}
