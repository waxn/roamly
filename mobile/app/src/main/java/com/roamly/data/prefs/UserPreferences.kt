package com.roamly.data.prefs

import android.content.Context
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.intPreferencesKey
import androidx.datastore.preferences.core.longPreferencesKey
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import dagger.hilt.android.qualifiers.ApplicationContext
import com.roamly.data.repository.QueueOwner
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import javax.inject.Inject
import javax.inject.Singleton

private val Context.dataStore by preferencesDataStore(name = "roamly_prefs")

/** A finished pause in a recording: the recorder was off from [startMs] to
 *  [endMs]. [keep] asks the server to fill that stretch from normal tracking
 *  (which ran while paused); otherwise it is left as a gap. */
data class ActivityPause(val startMs: Long, val endMs: Long, val keep: Boolean)

/** An in-progress activity recording. [id] is the phone-minted client id the
 *  server dedupes the eventual save on.
 *
 *  While [pausedAtMs] is set the recording is paused: the recorder is off and
 *  normal all-day tracking runs, for as long as it takes — the session lives in
 *  DataStore, so a paused activity survives the app being closed or killed. */
data class ActivitySession(
    val id: String,
    val startedAtMs: Long,
    val kind: String,
    val pausedAtMs: Long? = null,
    val pauses: List<ActivityPause> = emptyList(),
) {
    val paused: Boolean get() = pausedAtMs != null

    /** Recorded (unpaused) time so far — what the 12-hour cap and the clock use. */
    fun activeMs(now: Long = System.currentTimeMillis()): Long {
        val until = pausedAtMs ?: now
        return (until - startedAtMs - pauses.sumOf { (it.endMs - it.startMs).coerceAtLeast(0L) })
            .coerceAtLeast(0L)
    }

    /** Time since the last resume (or the start): how long the current stretch has run. */
    val resumedAtMs: Long get() = pauses.maxOfOrNull { it.endMs } ?: startedAtMs
}

/** `start:end:k;…` — compact and with no JSON dependency in the prefs layer. */
internal fun encodePauses(p: List<ActivityPause>): String =
    p.joinToString(";") { "${it.startMs}:${it.endMs}:${if (it.keep) 1 else 0}" }

internal fun decodePauses(s: String?): List<ActivityPause> =
    s.orEmpty().split(';').mapNotNull { part ->
        val f = part.split(':')
        val a = f.getOrNull(0)?.toLongOrNull() ?: return@mapNotNull null
        val b = f.getOrNull(1)?.toLongOrNull() ?: return@mapNotNull null
        if (b > a) ActivityPause(a, b, f.getOrNull(2) == "1") else null
    }

@Singleton
class UserPreferences @Inject constructor(
    @ApplicationContext private val context: Context
) {
    companion object {
        // Auth / connection
        private val KEY_SERVER_URL = stringPreferencesKey("server_url")
        private val KEY_SESSION_ID = stringPreferencesKey("session_id")
        private val KEY_API_KEY    = stringPreferencesKey("api_key")
        private val KEY_USERNAME   = stringPreferencesKey("username")
        // The account the upload queue belongs to (see data/repository/QueueOwner.kt).
        private val KEY_QUEUE_SERVER = stringPreferencesKey("queue_server")
        private val KEY_QUEUE_USER   = stringPreferencesKey("queue_user")
        private val KEY_QUEUE_KEY    = stringPreferencesKey("queue_key")
        private val KEY_DEVICE_ID  = stringPreferencesKey("device_id")
        private val KEY_DEVICE_COOKIE = stringPreferencesKey("device_cookie")  // roamly_device trust token
        private val KEY_DARK_MODE  = booleanPreferencesKey("dark_mode")
        // In-app haptic feedback (on by default). The system's own touch-feedback
        // switch still applies on top of this.
        private val KEY_HAPTICS    = booleanPreferencesKey("haptics_enabled")
        // Optional Mapbox token, mirrored from the server so the map can use the
        // same Mapbox basemap the user configured on the web. Cached here so the
        // map still gets it offline / before the refresh completes.
        private val KEY_MAPBOX_TOKEN = stringPreferencesKey("mapbox_token")
        // Selected map basemap (label shared with the web map, e.g. "Streets",
        // "Satellite", "Dark", "Mapbox Streets"). Per-device UI choice.
        private val KEY_MAP_BASEMAP = stringPreferencesKey("map_basemap_v2")
        // Map options sheet toggles (fog, filled gaps, outliers, transport…), MapLayers.encode().
        private val KEY_MAP_LAYERS = stringPreferencesKey("map_layers")
        // Cached "is AI Ask configured on the server" flag, so the bottom nav
        // can decide whether to show the Ask tab before the refresh completes.
        private val KEY_ASK_ENABLED = booleanPreferencesKey("ask_enabled")

        // Tracking state
        private val KEY_TRACKING_ACTIVE        = booleanPreferencesKey("tracking_active")
        private val KEY_TRACKING_ENABLED       = booleanPreferencesKey("tracking_enabled")
        // The notification's Pause: survives the service (and the process) being
        // restarted, which used to resume capture the user had paused.
        private val KEY_TRACKING_PAUSED        = booleanPreferencesKey("tracking_paused")
        private val KEY_TRACKING_INTERVAL_SECS = intPreferencesKey("tracking_interval_secs")
        private val KEY_MAX_ACCURACY_M         = intPreferencesKey("max_accuracy_m")
        private val KEY_MIN_DISTANCE_M         = intPreferencesKey("min_distance_m")
        private val KEY_LOCATION_PRIORITY      = stringPreferencesKey("location_priority")
        private val KEY_AUTO_START_TRACKING    = booleanPreferencesKey("auto_start_tracking")
        private val KEY_SYNC_ON_MOBILE_DATA    = booleanPreferencesKey("sync_on_mobile_data")
        private val KEY_SUPPRESS_DRIFT         = booleanPreferencesKey("suppress_stationary_drift")
        // Adaptive interval: swap between a "moving" and a "stationary" cadence
        // based on recent Doppler speed, instead of one fixed interval. General
        // capability (any account can opt in), but Simple Mode forces it on with
        // fixed bounds -- see LocationTrackingService.
        private val KEY_ADAPTIVE_INTERVAL       = booleanPreferencesKey("adaptive_interval_enabled")
        private val KEY_CELL_LOGGING            = booleanPreferencesKey("cell_logging_enabled")
        // Battery logging (tracking/BatteryLog): a snapshot per upload run, for Diagnostics → Battery.
        private val KEY_BATTERY_LOGGING         = booleanPreferencesKey("battery_logging_enabled")
        // Drop to one point a minute after a few minutes parked; see LocationTrackingService.
        private val KEY_SLOW_WHEN_STILL         = booleanPreferencesKey("slow_when_still")
        // Boost: 1 Hz capture until this epoch-ms (0 = off, com.roamly.tracking.Boost.UNTIL_STOPPED = no end).
        private val KEY_BOOST_UNTIL_MS          = longPreferencesKey("boost_until_ms")

        // Simple Mode: a reduced bottom nav (Map / Family / Settings) for a
        // non-technical family member. Local-only, per device -- not synced to
        // the server, so a reinstall resets it, same tier as darkMode.
        private val KEY_SIMPLE_MODE             = booleanPreferencesKey("simple_mode_enabled")
        // Journal lock (security/JournalLock.kt): how this phone unlocks
        // ("phone" or "pin"), and, for "phone", the token the server gave at
        // enrollment, only ever sent after a BiometricPrompt passed.
        private val KEY_JOURNAL_UNLOCK_METHOD   = stringPreferencesKey("journal_unlock_method")
        private val KEY_JOURNAL_DEVICE_TOKEN    = stringPreferencesKey("journal_device_token")
        private val KEY_JOURNAL_DEVICE_ID       = intPreferencesKey("journal_device_id")
        // Settings → Privacy, mirrored from the account so the map knows at once.
        private val KEY_HIDE_QUICK_NOTES        = booleanPreferencesKey("hide_quick_notes")

        // Main map layout (MapLayout.key): classic, or the beta one-handed layout.
        // Per device, kept across sign-out like the theme.
        private val KEY_MAP_LAYOUT              = stringPreferencesKey("map_layout")

        // The Roamly hardware tracker this phone is bonded with over Bluetooth.
        // Per phone (a bond is a pairing between two radios), so deliberately
        // kept across sign-out, like the device cookie. Its presence is what
        // shows the Tracker tab.
        private val KEY_TRACKER_BLE_ADDRESS     = stringPreferencesKey("tracker_ble_address")
        private val KEY_TRACKER_BLE_NAME        = stringPreferencesKey("tracker_ble_name")

        // The trip blog featured in the bottom nav (TripBlogScreen). Cached so
        // the tab paints at launch without waiting on the network.
        private val KEY_FEATURED_TRIP_ID        = intPreferencesKey("featured_trip_id")
        private val KEY_FEATURED_TRIP_NAME      = stringPreferencesKey("featured_trip_name")

        // Activity recording. A non-blank id IS the "recording right now" state.
        // It lives in DataStore so it survives a process kill — the service resumes
        // the recording rather than stranding a high-frequency override — and
        // clearing it *is* the restore: normal capture is rebuilt from the user's
        // own untouched prefs, so there is nothing stashed that could be left behind.
        private val KEY_ACTIVITY_ID            = stringPreferencesKey("activity_id")
        private val KEY_ACTIVITY_STARTED_AT    = longPreferencesKey("activity_started_at")
        private val KEY_ACTIVITY_KIND          = stringPreferencesKey("activity_kind")
        private val KEY_ACTIVITY_PAUSED_AT     = longPreferencesKey("activity_paused_at")
        private val KEY_ACTIVITY_PAUSES        = stringPreferencesKey("activity_pauses")

        // The evening "what did you do today?" reminder (notes/QuickNoteReminder).
        // Per device; on by default, since the reminder is the point of the feature.
        private val KEY_NOTE_REMINDER_ENABLED = booleanPreferencesKey("note_reminder_enabled")
        private val KEY_NOTE_REMINDER_MINUTE  = intPreferencesKey("note_reminder_minute")

        // Last sync result (written by UploadWorker after every run)
        private val KEY_LAST_SYNC_TIME    = longPreferencesKey("last_sync_time")
        private val KEY_LAST_SYNC_SUCCESS = booleanPreferencesKey("last_sync_success")
        private val KEY_LAST_SYNC_COUNT   = intPreferencesKey("last_sync_count")
        private val KEY_LAST_SYNC_ERROR   = stringPreferencesKey("last_sync_error")

        // In-app update: epoch millis of the last on-launch update check (throttle).
        private val KEY_LAST_UPDATE_CHECK = longPreferencesKey("last_update_check")
        private val KEY_TEST_BUILDS = booleanPreferencesKey("test_builds_enabled")

        // Health Connect sync. The changes token is Health Connect's own cursor
        // for "what changed since last time"; the backfill cursor is how far back
        // the initial historical read has got, so a worker killed mid-backfill
        // resumes rather than starting over.
        private val KEY_HEALTH_ENABLED         = booleanPreferencesKey("health_enabled")
        private val KEY_HEALTH_CHANGES_TOKEN   = stringPreferencesKey("health_changes_token")
        private val KEY_HEALTH_BACKFILL_CURSOR = longPreferencesKey("health_backfill_cursor")
        private val KEY_HEALTH_BACKFILL_DONE   = booleanPreferencesKey("health_backfill_done")
        private val KEY_HEALTH_BACKFILL_DAYS   = intPreferencesKey("health_backfill_days")
        private val KEY_HEALTH_LAST_SYNC_TIME    = longPreferencesKey("health_last_sync_time")
        private val KEY_HEALTH_LAST_SYNC_SUCCESS = booleanPreferencesKey("health_last_sync_success")
        private val KEY_HEALTH_LAST_SYNC_COUNT   = intPreferencesKey("health_last_sync_count")
        private val KEY_HEALTH_LAST_SYNC_ERROR   = stringPreferencesKey("health_last_sync_error")

        /**
         * Everything [clear] forgets at sign-out: whatever belongs to the account
         * rather than to the phone. Declared last so every key above exists.
         *
         * Health state is account-scoped — the changes token in particular is
         * bound to a (package, account) pairing that no longer applies, so
         * carrying it across a sign-out would silently skip the new account's
         * history. Deliberate contrast with KEY_DEVICE_COOKIE, kept on purpose.
         * The activity session is too: left behind, the next account would find
         * the previous one's ride still "recording" and save it as its own.
         */
        internal val SIGN_OUT_KEYS = listOf(
            KEY_FEATURED_TRIP_ID, KEY_FEATURED_TRIP_NAME,
            KEY_SERVER_URL, KEY_SESSION_ID, KEY_API_KEY, KEY_USERNAME,
            KEY_QUEUE_SERVER, KEY_QUEUE_USER, KEY_QUEUE_KEY,
            KEY_MAPBOX_TOKEN, KEY_ASK_ENABLED,
            KEY_HEALTH_ENABLED, KEY_HEALTH_CHANGES_TOKEN, KEY_HEALTH_BACKFILL_CURSOR,
            KEY_HEALTH_BACKFILL_DONE, KEY_HEALTH_BACKFILL_DAYS, KEY_HEALTH_LAST_SYNC_TIME,
            KEY_HEALTH_LAST_SYNC_SUCCESS, KEY_HEALTH_LAST_SYNC_COUNT, KEY_HEALTH_LAST_SYNC_ERROR,
            KEY_ACTIVITY_ID, KEY_ACTIVITY_STARTED_AT, KEY_ACTIVITY_KIND,
            KEY_ACTIVITY_PAUSED_AT, KEY_ACTIVITY_PAUSES,
            KEY_BOOST_UNTIL_MS,
            KEY_JOURNAL_UNLOCK_METHOD, KEY_JOURNAL_DEVICE_TOKEN, KEY_JOURNAL_DEVICE_ID,
            KEY_HIDE_QUICK_NOTES,
        )
    }

    // ── Auth / connection ──────────────────────────────────────────────────

    val serverUrl:  Flow<String?>  = context.dataStore.data.map { it[KEY_SERVER_URL] }
    val sessionId:  Flow<String?>  = context.dataStore.data.map { it[KEY_SESSION_ID] }
    val apiKey:     Flow<String?>  = context.dataStore.data.map { it[KEY_API_KEY] }
    val username:   Flow<String?>  = context.dataStore.data.map { it[KEY_USERNAME] }
    val deviceId:   Flow<String?>  = context.dataStore.data.map { it[KEY_DEVICE_ID] }
    val deviceCookie: Flow<String?> = context.dataStore.data.map { it[KEY_DEVICE_COOKIE] }
    val darkMode:   Flow<Boolean?> = context.dataStore.data.map { it[KEY_DARK_MODE] }
    val hapticsEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_HAPTICS] ?: true }
    val mapboxToken: Flow<String>  = context.dataStore.data.map { it[KEY_MAPBOX_TOKEN] ?: "" }
    val mapBasemap:  Flow<String>  = context.dataStore.data.map { it[KEY_MAP_BASEMAP] ?: "Dark" }
    val mapLayers:   Flow<MapLayers> = context.dataStore.data.map { MapLayers.decode(it[KEY_MAP_LAYERS]) }
    val askEnabled:  Flow<Boolean> = context.dataStore.data.map { it[KEY_ASK_ENABLED] ?: false }

    // ── Tracking ───────────────────────────────────────────────────────────

    /** Runtime status — is the foreground service currently running. */
    val isTrackingActive:      Flow<Boolean> = context.dataStore.data.map { it[KEY_TRACKING_ACTIVE] ?: false }
    /** User intent — tracking should be on (survives reboots and OS kills). */
    val trackingEnabled:       Flow<Boolean> = context.dataStore.data.map { it[KEY_TRACKING_ENABLED] ?: false }
    /** The user paused tracking from the notification; capture stays off until Resume. */
    val trackingPaused:        Flow<Boolean> = context.dataStore.data.map { it[KEY_TRACKING_PAUSED] ?: false }
    val trackingIntervalSecs:  Flow<Int>     = context.dataStore.data.map { it[KEY_TRACKING_INTERVAL_SECS] ?: 30 }
    val maxAccuracyM:          Flow<Int>     = context.dataStore.data.map { it[KEY_MAX_ACCURACY_M] ?: 100 }
    /** Minimum metres of movement before a new point is recorded (0 = record every fix). */
    val minDistanceM:          Flow<Int>     = context.dataStore.data.map { it[KEY_MIN_DISTANCE_M] ?: 10 }
    /** "auto" | "high" | "balanced" | "low" — GPS power/accuracy tradeoff. */
    val locationPriority:      Flow<String>  = context.dataStore.data.map { it[KEY_LOCATION_PRIORITY] ?: "auto" }
    val autoStartTracking:     Flow<Boolean> = context.dataStore.data.map { it[KEY_AUTO_START_TRACKING] ?: true }
    val syncOnMobileData:      Flow<Boolean> = context.dataStore.data.map { it[KEY_SYNC_ON_MOBILE_DATA] ?: true }
    /** Snap wandering GPS fixes to a stable anchor while parked (suppresses stationary drift). */
    val suppressStationaryDrift: Flow<Boolean> = context.dataStore.data.map { it[KEY_SUPPRESS_DRIFT] ?: true }
    /** Swap interval by recent Doppler speed instead of one fixed value. Simple Mode forces this on. */
    val adaptiveIntervalEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_ADAPTIVE_INTERVAL] ?: false }
    /** Log which cell towers each SIM sees alongside each fix. Off by default —
     *  it is an extra data stream most people have no use for, and the multi-SIM
     *  half of it wants a permission tracking does not otherwise need. */
    val cellLoggingEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_CELL_LOGGING] ?: false }
    /** Record battery and settings snapshots for the web Diagnostics → Battery tab. Off by default. */
    val batteryLoggingEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_BATTERY_LOGGING] ?: false }
    /** Record once a minute after ~5 minutes parked, back to the normal interval on moving. */
    val slowWhenStill: Flow<Boolean> = context.dataStore.data.map { it[KEY_SLOW_WHEN_STILL] ?: false }
    /** When Boost ends, as epoch ms: 0 = off, [com.roamly.tracking.Boost.UNTIL_STOPPED] = until the user ends it.
     *  A value in the past also means off (the service clears it when it notices). */
    val boostUntilMs: Flow<Long> = context.dataStore.data.map { it[KEY_BOOST_UNTIL_MS] ?: 0L }

    // ── Simple Mode ────────────────────────────────────────────────────────

    val simpleModeEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_SIMPLE_MODE] ?: false }

    // ── Journal lock ───────────────────────────────────────────────────────

    /** "phone", "pin", or null when this phone has not chosen yet. */
    val journalUnlockMethod: Flow<String?> = context.dataStore.data.map { it[KEY_JOURNAL_UNLOCK_METHOD] }
    val journalDeviceToken: Flow<String?> = context.dataStore.data.map { it[KEY_JOURNAL_DEVICE_TOKEN] }
    val journalDeviceId: Flow<Int?> = context.dataStore.data.map { it[KEY_JOURNAL_DEVICE_ID] }
    val hideQuickNotes: Flow<Boolean> = context.dataStore.data.map { it[KEY_HIDE_QUICK_NOTES] ?: false }

    suspend fun setJournalUnlock(method: String?, deviceToken: String? = null, deviceId: Int? = null) {
        context.dataStore.edit {
            if (method == null) it.remove(KEY_JOURNAL_UNLOCK_METHOD) else it[KEY_JOURNAL_UNLOCK_METHOD] = method
            if (deviceToken == null) it.remove(KEY_JOURNAL_DEVICE_TOKEN) else it[KEY_JOURNAL_DEVICE_TOKEN] = deviceToken
            if (deviceId == null) it.remove(KEY_JOURNAL_DEVICE_ID) else it[KEY_JOURNAL_DEVICE_ID] = deviceId
        }
    }

    suspend fun setHideQuickNotes(hide: Boolean) {
        context.dataStore.edit { it[KEY_HIDE_QUICK_NOTES] = hide }
    }

    // ── Map layout (beta one-handed map) ───────────────────────────────────

    val mapLayout: Flow<MapLayout> = context.dataStore.data.map { MapLayout.from(it[KEY_MAP_LAYOUT]) }

    suspend fun setMapLayout(layout: MapLayout) {
        context.dataStore.edit { it[KEY_MAP_LAYOUT] = layout.key }
    }

    // ── Hardware tracker (Bluetooth) ───────────────────────────────────────

    val trackerBleAddress: Flow<String?> = context.dataStore.data.map { it[KEY_TRACKER_BLE_ADDRESS] }
    val trackerBleName: Flow<String?> = context.dataStore.data.map { it[KEY_TRACKER_BLE_NAME] }

    // ── Trip blog ──────────────────────────────────────────────────────────

    /** The featured trip blog's id, or null when there is none (no Trip tab). */
    val featuredTripId: Flow<Int?> = context.dataStore.data.map { it[KEY_FEATURED_TRIP_ID] }
    val featuredTripName: Flow<String> = context.dataStore.data.map { it[KEY_FEATURED_TRIP_NAME] ?: "" }

    suspend fun setFeaturedTrip(id: Int?, name: String?) {
        context.dataStore.edit { prefs ->
            if (id == null) prefs.remove(KEY_FEATURED_TRIP_ID) else prefs[KEY_FEATURED_TRIP_ID] = id
            if (name == null) prefs.remove(KEY_FEATURED_TRIP_NAME) else prefs[KEY_FEATURED_TRIP_NAME] = name
        }
    }

    /** Pass nulls to forget the tracker. */
    suspend fun setTrackerBle(address: String?, name: String?) {
        context.dataStore.edit { prefs ->
            if (address == null) prefs.remove(KEY_TRACKER_BLE_ADDRESS) else prefs[KEY_TRACKER_BLE_ADDRESS] = address
            if (name == null) prefs.remove(KEY_TRACKER_BLE_NAME) else prefs[KEY_TRACKER_BLE_NAME] = name
        }
    }

    /** The activity being recorded, or null when not recording.
     *
     *  One flow rather than three so the service can combine it with the four
     *  capture prefs: `combine` has a five-arity overload and a sixth argument
     *  would force the vararg form. */
    val activitySession: Flow<ActivitySession?> = context.dataStore.data.map { p ->
        val id = p[KEY_ACTIVITY_ID] ?: ""
        val startedAt = p[KEY_ACTIVITY_STARTED_AT] ?: 0L
        if (id.isBlank() || startedAt <= 0L) null
        else ActivitySession(
            id, startedAt, p[KEY_ACTIVITY_KIND] ?: "other",
            pausedAtMs = p[KEY_ACTIVITY_PAUSED_AT]?.takeIf { it > 0L },
            pauses = decodePauses(p[KEY_ACTIVITY_PAUSES]),
        )
    }

    // ── Last sync result ───────────────────────────────────────────────────

    val lastSyncTime:    Flow<Long>    = context.dataStore.data.map { it[KEY_LAST_SYNC_TIME] ?: 0L }
    val lastSyncSuccess: Flow<Boolean> = context.dataStore.data.map { it[KEY_LAST_SYNC_SUCCESS] ?: false }
    val lastSyncCount:   Flow<Int>     = context.dataStore.data.map { it[KEY_LAST_SYNC_COUNT] ?: 0 }
    val lastSyncError:   Flow<String>  = context.dataStore.data.map { it[KEY_LAST_SYNC_ERROR] ?: "" }

    // ── In-app update ──────────────────────────────────────────────────────

    /** Epoch millis of the last on-launch update check (used to throttle to ~24h). */
    val lastUpdateCheck: Flow<Long> = context.dataStore.data.map { it[KEY_LAST_UPDATE_CHECK] ?: 0L }

    /** Opt-in: also offer test builds (`-rc`) as updates. Per phone, so sign-out keeps it. */
    val testBuildsEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_TEST_BUILDS] ?: false }

    // ── Health Connect ─────────────────────────────────────────────────────

    val healthEnabled:        Flow<Boolean> = context.dataStore.data.map { it[KEY_HEALTH_ENABLED] ?: false }
    val healthChangesToken:   Flow<String>  = context.dataStore.data.map { it[KEY_HEALTH_CHANGES_TOKEN] ?: "" }
    val healthBackfillCursor: Flow<Long>    = context.dataStore.data.map { it[KEY_HEALTH_BACKFILL_CURSOR] ?: 0L }
    val healthBackfillDone:   Flow<Boolean> = context.dataStore.data.map { it[KEY_HEALTH_BACKFILL_DONE] ?: false }
    /** How far back the initial backfill reaches. 30 unless the history permission was granted. */
    val healthBackfillDays:   Flow<Int>     = context.dataStore.data.map { it[KEY_HEALTH_BACKFILL_DAYS] ?: 30 }
    val healthLastSyncTime:    Flow<Long>    = context.dataStore.data.map { it[KEY_HEALTH_LAST_SYNC_TIME] ?: 0L }
    val healthLastSyncSuccess: Flow<Boolean> = context.dataStore.data.map { it[KEY_HEALTH_LAST_SYNC_SUCCESS] ?: false }
    val healthLastSyncCount:   Flow<Int>     = context.dataStore.data.map { it[KEY_HEALTH_LAST_SYNC_COUNT] ?: 0 }
    val healthLastSyncError:   Flow<String>  = context.dataStore.data.map { it[KEY_HEALTH_LAST_SYNC_ERROR] ?: "" }

    // ── Writers ────────────────────────────────────────────────────────────

    suspend fun save(serverUrl: String, sessionId: String, apiKey: String, username: String) {
        context.dataStore.edit { prefs ->
            prefs[KEY_SERVER_URL] = serverUrl
            prefs[KEY_SESSION_ID] = sessionId
            prefs[KEY_API_KEY]    = apiKey
            prefs[KEY_USERNAME]   = username
        }
    }

    suspend fun queueOwner(): QueueOwner? {
        val stored = context.dataStore.data.first()
        return QueueOwner(
            server = stored[KEY_QUEUE_SERVER] ?: return null,
            username = stored[KEY_QUEUE_USER] ?: return null,
            apiKey = stored[KEY_QUEUE_KEY],
        )
    }

    suspend fun setQueueOwner(owner: QueueOwner) {
        context.dataStore.edit {
            it[KEY_QUEUE_SERVER] = owner.server
            it[KEY_QUEUE_USER] = owner.username
            if (owner.apiKey.isNullOrBlank()) it.remove(KEY_QUEUE_KEY) else it[KEY_QUEUE_KEY] = owner.apiKey
        }
    }

    suspend fun setDeviceId(deviceId: String) {
        context.dataStore.edit { it[KEY_DEVICE_ID] = deviceId }
    }

    /** The roamly_device trust token — sent on login so a verified device skips
     *  the new-device email code. Persisted across logout so re-login stays trusted. */
    suspend fun setDeviceCookie(token: String) {
        context.dataStore.edit { it[KEY_DEVICE_COOKIE] = token }
    }

    /** Set a device id only if one isn't already stored. Used to make the
     *  tracker work out of the box right after login (uploads need a device id). */
    suspend fun setDeviceIdIfUnset(deviceId: String) {
        context.dataStore.edit { prefs ->
            if (prefs[KEY_DEVICE_ID].isNullOrBlank()) prefs[KEY_DEVICE_ID] = deviceId
        }
    }

    val noteReminderEnabled: Flow<Boolean> = context.dataStore.data.map { it[KEY_NOTE_REMINDER_ENABLED] ?: true }
    /** Minutes after local midnight. */
    val noteReminderMinute: Flow<Int> = context.dataStore.data.map {
        it[KEY_NOTE_REMINDER_MINUTE] ?: com.roamly.notes.QuickNoteReminder.DEFAULT_MINUTE_OF_DAY
    }

    suspend fun setNoteReminder(enabled: Boolean, minuteOfDay: Int) {
        context.dataStore.edit {
            it[KEY_NOTE_REMINDER_ENABLED] = enabled
            it[KEY_NOTE_REMINDER_MINUTE] = minuteOfDay.coerceIn(0, 24 * 60 - 1)
        }
    }

    suspend fun setHapticsEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_HAPTICS] = enabled }
    }

    /** Back to following the system theme. */
    suspend fun clearDarkMode() {
        context.dataStore.edit { it.remove(KEY_DARK_MODE) }
    }

    suspend fun setDarkMode(enabled: Boolean) {
        context.dataStore.edit { it[KEY_DARK_MODE] = enabled }
    }

    suspend fun setMapboxToken(token: String) {
        context.dataStore.edit { it[KEY_MAPBOX_TOKEN] = token }
    }

    suspend fun setMapBasemap(name: String) {
        context.dataStore.edit { it[KEY_MAP_BASEMAP] = name }
    }

    suspend fun setMapLayers(layers: MapLayers) {
        context.dataStore.edit { it[KEY_MAP_LAYERS] = layers.encode() }
    }

    suspend fun setAskEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_ASK_ENABLED] = enabled }
    }

    suspend fun setApiKey(key: String) {
        context.dataStore.edit { it[KEY_API_KEY] = key }
    }

    suspend fun setTrackingPaused(paused: Boolean) {
        context.dataStore.edit { it[KEY_TRACKING_PAUSED] = paused }
    }

    suspend fun setTrackingActive(active: Boolean) {
        context.dataStore.edit { it[KEY_TRACKING_ACTIVE] = active }
    }

    suspend fun setTrackingEnabled(enabled: Boolean) {
        TrackingEnabledMirror.set(context, enabled)
        context.dataStore.edit { it[KEY_TRACKING_ENABLED] = enabled }
    }

    suspend fun setTrackingIntervalSecs(secs: Int) {
        context.dataStore.edit { it[KEY_TRACKING_INTERVAL_SECS] = secs }
    }

    suspend fun setMaxAccuracyM(metres: Int) {
        context.dataStore.edit { it[KEY_MAX_ACCURACY_M] = metres }
    }

    suspend fun setMinDistanceM(metres: Int) {
        context.dataStore.edit { it[KEY_MIN_DISTANCE_M] = metres }
    }

    suspend fun setLocationPriority(priority: String) {
        context.dataStore.edit { it[KEY_LOCATION_PRIORITY] = priority }
    }

    suspend fun setAutoStartTracking(enabled: Boolean) {
        context.dataStore.edit { it[KEY_AUTO_START_TRACKING] = enabled }
    }

    suspend fun setSyncOnMobileData(enabled: Boolean) {
        context.dataStore.edit { it[KEY_SYNC_ON_MOBILE_DATA] = enabled }
    }

    suspend fun setSuppressStationaryDrift(enabled: Boolean) {
        context.dataStore.edit { it[KEY_SUPPRESS_DRIFT] = enabled }
    }

    suspend fun setAdaptiveIntervalEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_ADAPTIVE_INTERVAL] = enabled }
    }

    suspend fun setSlowWhenStill(enabled: Boolean) {
        context.dataStore.edit { it[KEY_SLOW_WHEN_STILL] = enabled }
    }

    /** Start Boost until [untilMs] (epoch ms, or [com.roamly.tracking.Boost.UNTIL_STOPPED]); 0 ends it. */
    suspend fun setBoostUntilMs(untilMs: Long) {
        context.dataStore.edit { it[KEY_BOOST_UNTIL_MS] = untilMs.coerceAtLeast(0L) }
    }

    /** End Boost only if it is still the one that [expectedUntilMs] described, so a
     *  stale expiry alarm can never cut short a Boost the user started afterwards. */
    suspend fun clearBoostIfUntil(expectedUntilMs: Long) {
        context.dataStore.edit { if ((it[KEY_BOOST_UNTIL_MS] ?: 0L) == expectedUntilMs) it[KEY_BOOST_UNTIL_MS] = 0L }
    }

    suspend fun setCellLoggingEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_CELL_LOGGING] = enabled }
    }

    suspend fun setBatteryLoggingEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_BATTERY_LOGGING] = enabled }
    }

    /** Turning Simple Mode on also forces adaptive interval on at its fixed
     *  bounds in the same edit -- not a second checkbox the target user has
     *  to separately discover. Turning it back off leaves adaptive interval
     *  as the user last set it, since that's a genuinely independent choice. */
    suspend fun setSimpleModeEnabled(enabled: Boolean) {
        context.dataStore.edit { prefs ->
            prefs[KEY_SIMPLE_MODE] = enabled
            if (enabled) prefs[KEY_ADAPTIVE_INTERVAL] = true
        }
    }

    suspend fun startActivity(id: String, kind: String, startedAtMs: Long) {
        context.dataStore.edit {
            it[KEY_ACTIVITY_ID] = id
            it[KEY_ACTIVITY_KIND] = kind
            it[KEY_ACTIVITY_STARTED_AT] = startedAtMs
            it.remove(KEY_ACTIVITY_PAUSED_AT)
            it.remove(KEY_ACTIVITY_PAUSES)
        }
    }

    /** Pause the recording at [atMs]. No-op if nothing is recording or it is already paused. */
    suspend fun pauseActivity(atMs: Long) {
        context.dataStore.edit {
            if (it[KEY_ACTIVITY_ID].isNullOrBlank() || (it[KEY_ACTIVITY_PAUSED_AT] ?: 0L) > 0L) return@edit
            it[KEY_ACTIVITY_PAUSED_AT] = atMs
        }
    }

    /** Resume: the pause becomes a finished one, kept or dropped. One atomic edit. */
    suspend fun resumeActivity(atMs: Long, keep: Boolean) {
        context.dataStore.edit {
            val from = it[KEY_ACTIVITY_PAUSED_AT] ?: 0L
            if (from <= 0L) return@edit
            val list = decodePauses(it[KEY_ACTIVITY_PAUSES]) + ActivityPause(from, atMs.coerceAtLeast(from + 1), keep)
            it[KEY_ACTIVITY_PAUSES] = encodePauses(list)
            it.remove(KEY_ACTIVITY_PAUSED_AT)
        }
    }

    /** End the recording: one atomic edit that cannot half-apply. */
    suspend fun clearActivity() {
        context.dataStore.edit {
            it.remove(KEY_ACTIVITY_ID)
            it.remove(KEY_ACTIVITY_KIND)
            it.remove(KEY_ACTIVITY_STARTED_AT)
            it.remove(KEY_ACTIVITY_PAUSED_AT)
            it.remove(KEY_ACTIVITY_PAUSES)
        }
    }

    suspend fun setLastUpdateCheck(time: Long) {
        context.dataStore.edit { it[KEY_LAST_UPDATE_CHECK] = time }
    }

    suspend fun setTestBuildsEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_TEST_BUILDS] = enabled }
    }

    suspend fun setSyncResult(time: Long, success: Boolean, count: Int, error: String) {
        context.dataStore.edit { prefs ->
            prefs[KEY_LAST_SYNC_TIME]    = time
            prefs[KEY_LAST_SYNC_SUCCESS] = success
            prefs[KEY_LAST_SYNC_COUNT]   = count
            prefs[KEY_LAST_SYNC_ERROR]   = error
        }
    }

    /**
     * Clear only the session cookie, keeping the server URL and username so the
     * login screen stays pre-filled. Used when the server bounces a `@login_required`
     * API call to the HTML login page (expired/invalid session and no working
     * Bearer key): flipping `sessionId` to blank makes `isLoggedIn` false so the
     * app routes back to login instead of trying to parse the login page as JSON.
     */
    suspend fun clearSession() {
        context.dataStore.edit { it.remove(KEY_SESSION_ID) }
    }

    /**
     * Full sign-out. Removes the credentials that gate "logged in" — including the
     * API key, which is now the durable credential (the session cookie is optional
     * because the server authenticates the Bearer key on every endpoint). Tracking
     * preferences, device id and dark mode are kept so a re-login feels seamless.
     */
    suspend fun setHealthEnabled(enabled: Boolean) {
        context.dataStore.edit { it[KEY_HEALTH_ENABLED] = enabled }
    }

    suspend fun setHealthChangesToken(token: String) {
        context.dataStore.edit { it[KEY_HEALTH_CHANGES_TOKEN] = token }
    }

    suspend fun setHealthBackfillCursor(epochMs: Long) {
        context.dataStore.edit { it[KEY_HEALTH_BACKFILL_CURSOR] = epochMs }
    }

    suspend fun setHealthBackfillDone(done: Boolean) {
        context.dataStore.edit { it[KEY_HEALTH_BACKFILL_DONE] = done }
    }

    suspend fun setHealthBackfillDays(days: Int) {
        context.dataStore.edit { it[KEY_HEALTH_BACKFILL_DAYS] = days }
    }

    suspend fun setHealthSyncResult(success: Boolean, count: Int, error: String) {
        context.dataStore.edit { prefs ->
            prefs[KEY_HEALTH_LAST_SYNC_TIME]    = System.currentTimeMillis()
            prefs[KEY_HEALTH_LAST_SYNC_SUCCESS] = success
            prefs[KEY_HEALTH_LAST_SYNC_COUNT]   = count
            prefs[KEY_HEALTH_LAST_SYNC_ERROR]   = error
        }
    }

    /** Forget the sync cursors so the next run re-backfills from scratch. */
    suspend fun resetHealthSyncState() {
        context.dataStore.edit { prefs ->
            prefs.remove(KEY_HEALTH_CHANGES_TOKEN)
            prefs.remove(KEY_HEALTH_BACKFILL_CURSOR)
            prefs.remove(KEY_HEALTH_BACKFILL_DONE)
        }
    }

    suspend fun clear() {
        context.dataStore.edit { prefs -> SIGN_OUT_KEYS.forEach { prefs.remove(it) } }
    }
}
