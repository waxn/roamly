package com.roamly.tracking

import android.content.Context
import android.util.Log
import com.roamly.data.prefs.ActivitySession
import com.roamly.data.prefs.UserPreferences
import androidx.work.WorkManager
import androidx.work.await
import com.roamly.data.activity.PendingActivity
import com.roamly.data.activity.PendingActivityStore
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import java.util.UUID

/**
 * Start and stop a recorded activity — the sibling of [TrackingCoordinator], and
 * deliberately much smaller than it.
 *
 * The whole state is one DataStore session ([UserPreferences.activitySession]).
 * [LocationTrackingService] observes it and hands capture to [ActivityRecorder]
 * while it is set, so nothing here talks to the service directly beyond nudging it
 * awake.
 *
 * **Nothing is stashed, so nothing has to be put back.** The recording constants
 * live in the service; the user's own interval, priority and drift preferences are
 * never written to. That is what makes [stop] safe against a process kill halfway
 * through: clearing the session *is* the restore, and it is a single atomic edit.
 */
object ActivityCoordinator {

    private const val TAG = "ActivityCoordinator"

    /**
     * Begin recording. Requires tracking to already be running: the recorder lives
     * inside the tracking service, and requiring it means there is genuinely no
     * prior state to restore on stop.
     *
     * Returns the new session, or null if tracking is off or location is denied.
     */
    suspend fun start(context: Context, prefs: UserPreferences, kind: String): ActivitySession? {
        if (!TrackingCoordinator.canTrack(context)) {
            Log.w(TAG, "Cannot start an activity without location permission")
            return null
        }
        if (!prefs.trackingEnabled.first()) {
            Log.w(TAG, "Cannot start an activity while tracking is off")
            return null
        }
        val session = ActivitySession(UUID.randomUUID().toString(), System.currentTimeMillis(), kind)
        prefs.startActivity(session.id, session.kind, session.startedAtMs)
        // The service picks the change up from the flow on its own; this only covers
        // the case where it is not running yet (a start it would otherwise miss).
        LocationTrackingService.start(context)
        Log.i(TAG, "Recording started: ${session.kind} (${session.id})")
        return session
    }

    /**
     * Finish recording and hand the envelope and track off to be saved.
     *
     * Order matters: queue the save **first** and wait until WorkManager has it
     * persisted, then clear the session. Cleared first, a process kill between
     * the two left the recorded fixes in Room with no session and no save — an
     * orphan only [ActivityRecovery] could find. Clearing after costs nothing:
     * the worker waits for the recorder's last write (the service stops the
     * recorder when the session goes) before it reads the track.
     */
    suspend fun stop(context: Context, prefs: UserPreferences): ActivitySession? {
        val session = prefs.activitySession.first() ?: return null
        // Stopped while paused: the activity ends where the pause began. Normal
        // tracking after that is not part of it (the editor can still extend it).
        val endedAt = session.pausedAtMs ?: System.currentTimeMillis()
        runCatching { ActivitySaveWorker.enqueue(context, session, endedAt).await() }
            .onFailure { Log.e(TAG, "Could not queue the save for ${session.id}; recovery picks it up", it) }
        prefs.clearActivity()
        Log.i(TAG, "Recording stopped: ${session.kind} (${session.id})")
        return session
    }

    /**
     * Pause: the recorder stops and normal all-day tracking takes over, for as long
     * as the pause lasts (the service maps a paused session to "not recording").
     * The session stays in DataStore, so a paused activity survives the app being
     * closed, killed or the phone restarting, and can be resumed whenever.
     */
    suspend fun pause(prefs: UserPreferences) {
        prefs.pauseActivity(System.currentTimeMillis())
        Log.i(TAG, "Recording paused")
    }

    /**
     * Resume. [keepPath] decides what the paused stretch becomes on the server:
     * filled from normal tracking, or left as a gap. False, and nothing changes,
     * when tracking is off (see the body).
     */
    suspend fun resume(context: Context, prefs: UserPreferences, keepPath: Boolean): Boolean {
        // The recorder lives in the tracking service, and starting the service
        // turns all-day tracking back on. After a full Stop the user said "off";
        // resuming a ride must not quietly overrule that.
        if (!prefs.trackingEnabled.first()) {
            Log.w(TAG, "Not resuming: tracking is off")
            return false
        }
        prefs.resumeActivity(System.currentTimeMillis(), keepPath)
        LocationTrackingService.start(context)
        Log.i(TAG, "Recording resumed (keep paused path: $keepPath)")
        return true
    }

    /**
     * Abandon the recording: nothing is saved and the recorded fixes are deleted.
     *
     * The recorded track lives only in the phone's private recording buffer until
     * it uploads, and all-day tracking was suspended while it ran — so a discarded
     * ride leaves a gap in history for its duration. That is what "discard" means;
     * the confirmation dialog says so.
     */
    suspend fun discard(context: Context, prefs: UserPreferences) {
        val session = prefs.activitySession.first() ?: return
        prefs.clearActivity()
        // Give the service a moment to stop the recorder and write its buffer, so
        // the delete below catches those rows too rather than leaving orphans.
        delay(1_500L)
        TrackingDatabase.getInstance(context).activityPointDao().deleteActivity(session.id)
        Log.i(TAG, "Recording discarded: ${session.id}")
    }

    /** Retry a save that stopped, from the envelope its card kept. */
    suspend fun retrySave(context: Context, store: PendingActivityStore, p: PendingActivity) {
        store.clearFailed(p.clientId)
        runCatching { ActivitySaveWorker.enqueue(context, p.clientId, p.kind, p.startMs, p.endMs, p.pauses).await() }
            .onFailure {
                Log.e(TAG, "Could not queue the retry for ${p.clientId}", it)
                store.markFailed(p.clientId, "Couldn't queue the upload. Try again.") { p }
            }
    }

    /** Give up on a stopped save: cancel it and delete the recorded track from the phone. */
    suspend fun discardSave(context: Context, store: PendingActivityStore, clientId: String) {
        WorkManager.getInstance(context).cancelUniqueWork(ActivitySaveWorker.uniqueName(clientId)).await()
        TrackingDatabase.getInstance(context).activityPointDao().deleteActivity(clientId)
        store.remove(clientId)
        Log.i(TAG, "Unsent recording discarded: $clientId")
    }
}
