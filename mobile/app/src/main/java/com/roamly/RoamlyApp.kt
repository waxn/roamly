package com.roamly

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import androidx.hilt.work.HiltWorkerFactory
import androidx.work.Configuration
import coil.ImageLoader
import coil.ImageLoaderFactory
import com.roamly.data.prefs.UserPreferences
import com.roamly.notes.QuickNoteReminder
import com.roamly.tracking.CaptureStats
import com.roamly.tracking.TrackingCoordinator
import com.roamly.tracking.UploadWorker
import dagger.hilt.android.HiltAndroidApp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import javax.inject.Inject

@HiltAndroidApp
class RoamlyApp : Application(), Configuration.Provider, ImageLoaderFactory {

    @Inject lateinit var workerFactory: HiltWorkerFactory
    @Inject lateinit var prefs: UserPreferences
    // The server checks access on every /media/ file; this client signs requests to it.
    @Inject @com.roamly.di.MediaClient lateinit var mediaClient: dagger.Lazy<okhttp3.OkHttpClient>
    // Lazy: the store reads its file when built, which must not happen on the main thread.
    @Inject lateinit var pendingActivities: dagger.Lazy<com.roamly.data.activity.PendingActivityStore>
    private val appScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    override val workManagerConfiguration: Configuration
        get() = Configuration.Builder()
            .setWorkerFactory(workerFactory)
            .build()

    override fun newImageLoader(): ImageLoader =
        ImageLoader.Builder(this)
            .okHttpClient { mediaClient.get() }
            .build()

    override fun onCreate() {
        super.onCreate()
        createNotificationChannels()
        com.roamly.ui.kit.Units.init(this)
        // Capture counters must be readable in Diagnostics even when the tracking service
        // has never started this process.
        CaptureStats.init(this)
        appScope.launch {
            // Only keep background upload running when tracking is on or set to start
            // on boot. After a full Stop both are off, so we schedule nothing — there's
            // no recurring background work while the user has tracking turned off.
            val active = prefs.trackingEnabled.first() || prefs.autoStartTracking.first()
            if (active) UploadWorker.schedulePeriodic(this@RoamlyApp, prefs.syncOnMobileData.first())
            // The one recurring job that does not follow tracking: home-screen widgets,
            // refreshed every 30 min while at least one is placed (WidgetRefreshWorker).
            if (com.roamly.widget.RoamlyWidgets.anyPlaced(this@RoamlyApp)) {
                com.roamly.widget.WidgetUpdates.ensureScheduled(this@RoamlyApp)
            }
            // The process also starts for workers, alarms and receivers, with no
            // screen showing; MainActivity.onResume covers the foreground launch.
            TrackingCoordinator.resumeTrackingIfNeeded(this@RoamlyApp, prefs, fromBackground = true)
            // Re-arm the evening note reminder: an app update or a force-stop
            // drops pending alarms, and this is the one place that always runs.
            QuickNoteReminder.scheduleFromPrefs(this@RoamlyApp, prefs)
            // Recorded rides whose save is gone (pruned, cancelled, or killed between
            // Stop and enqueue in an older build) get queued again.
            runCatching {
                com.roamly.tracking.ActivityRecovery.sweep(
                    this@RoamlyApp, prefs, com.roamly.tracking.TrackingDatabase.getInstance(this@RoamlyApp),
                    pendingActivities.get(),
                )
            }.onFailure { android.util.Log.w("RoamlyApp", "Activity recovery sweep failed", it) }
        }
    }

    // Android 18 puts a soft memory limit on a process that runs a location
    // foreground service with no visible UI: over it, the process is throttled
    // and swapped rather than killed, which shows up as late fixes and ANRs.
    // The UI's caches are the easy thing to give back. (Coil trims its own.)
    @Suppress("DEPRECATION")
    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= android.content.ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW) {
            com.roamly.ui.kit.StaticBasemap.trimMemory()
        }
    }

    private fun createNotificationChannels() {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(
                CHANNEL_TRACKING,
                "Location Tracking",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Shown while Roamly is tracking your location"
                setShowBadge(false)
            }
        )
        // High importance, unlike the persistent tracking notification above --
        // "someone arrived at / left a place" is exactly the kind of alert a
        // user expects to actually notice.
        manager.createNotificationChannel(
            NotificationChannel(
                CHANNEL_FAMILY_ALERTS,
                "Family Circle Alerts",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "When someone in a Family Circle arrives at or leaves a place"
            }
        )
        QuickNoteReminder.createChannel(manager)
        com.roamly.notify.AppNotices.createChannel(manager)
        // 1.58.0–1.58.3 made a channel for unlock requests; they show in the app now.
        manager.deleteNotificationChannel("roamly_security")
    }

    companion object {
        const val CHANNEL_TRACKING = "roamly_tracking"
        const val CHANNEL_FAMILY_ALERTS = "roamly_family_alerts"
    }
}
