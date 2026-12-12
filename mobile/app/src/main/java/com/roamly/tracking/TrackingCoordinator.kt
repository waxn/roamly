package com.roamly.tracking

import android.Manifest
import android.content.Context
import android.os.Build
import android.os.PowerManager
import android.util.Log
import androidx.core.content.ContextCompat
import androidx.core.content.PermissionChecker
import com.roamly.data.prefs.UserPreferences
import com.roamly.receiver.TrackingAlarmReceiver
import kotlinx.coroutines.flow.first

object TrackingCoordinator {

    /** Enough to start tracking from the app's own screen ("while in use"). */
    fun canTrack(context: Context): Boolean {
        return ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
                PermissionChecker.PERMISSION_GRANTED
    }

    /**
     * Enough to start tracking with no screen in front of the user — the heartbeat,
     * the boot receiver, the restarter, a process started for a worker. On Android
     * 10+ a location foreground service started from the background is refused
     * without "Allow all the time"; trying anyway only produces a service that
     * cannot go foreground.
     */
    fun canTrackInBackground(context: Context): Boolean =
        canTrack(context) && (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q ||
            ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_BACKGROUND_LOCATION) ==
                PermissionChecker.PERMISSION_GRANTED)

    /**
     * Resume tracking — keyed on the durable `trackingEnabled` flag (the
     * authoritative "tracking is supposed to be running" intent), which a full
     * Stop clears. This is independent of the "start on boot" option, which only
     * governs the boot/update receiver. So: a running session resumes after a
     * process kill; a stopped one stays stopped. [fromBackground]: no screen is
     * showing, so the background permission is required (see [canTrackInBackground]).
     */
    suspend fun resumeTrackingIfNeeded(context: Context, prefs: UserPreferences, fromBackground: Boolean = false) {
        val enabled = prefs.trackingEnabled.first()
        val allowed = if (fromBackground) canTrackInBackground(context) else canTrack(context)
        if (!enabled || !allowed) return
        LocationTrackingService.start(context)
    }

    /**
     * Authoritative full stop. Turns off every piece of the survivability stack so
     * tracking is *completely* off and stays off across reboots:
     *  - clears the durable `trackingEnabled` flag (so START_STICKY/null-intent
     *    restart, the heartbeat and the restarter all bow out)
     *  - clears `autoStartTracking` so the boot/update receiver won't bring it back
     *  - cancels the Doze-piercing heartbeat alarm
     *  - cancels the recurring background upload worker (one final flush is kicked
     *    off so already-recorded points still make it to the server)
     *  - stops the foreground service
     *  - ends and saves an activity being recorded
     *
     * Safe to call whether or not the service is currently running.
     */
    suspend fun stopCompletely(context: Context, prefs: UserPreferences) {
        Log.i("TrackingCoordinator", "Full stop requested — disabling everything")
        // A ride being recorded (or paused) ends here and is saved, rather than
        // left as a live session with no service to record it — which Resume
        // could only revive by turning all-day tracking back on.
        runCatching { ActivityCoordinator.stop(context, prefs) }
            .onFailure { Log.e("TrackingCoordinator", "Could not save the recording at full stop", it) }
        prefs.setTrackingEnabled(false)
        prefs.setAutoStartTracking(false)
        prefs.setTrackingActive(false)
        prefs.setTrackingPaused(false)  // the next start begins capturing, not paused
        prefs.setBoostUntilMs(0L)       // a Boost never outlives the tracking it rode on
        TrackingAlarmReceiver.cancel(context)
        UploadWorker.cancelPeriodic(context)
        // Flush whatever is still cached so a stop never silently drops points.
        runCatching { UploadWorker.scheduleNow(context, prefs.syncOnMobileData.first()) }
        LocationTrackingService.stop(context)
    }

    fun isIgnoringBatteryOptimizations(context: Context): Boolean {
        val powerManager = context.getSystemService(PowerManager::class.java)
        return powerManager?.isIgnoringBatteryOptimizations(context.packageName) == true
    }
}
