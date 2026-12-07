package com.roamly.tracking

import android.content.Context
import android.util.Log
import androidx.work.WorkManager
import com.roamly.data.activity.PendingActivityStore
import com.roamly.data.prefs.UserPreferences
import kotlinx.coroutines.flow.first

/**
 * Finds recorded rides whose fixes are still on the phone but which nothing is
 * going to upload, and queues their save again.
 *
 * A ride's track waits in `activity_points` until its save says the server has
 * all of it. Normally a queued [ActivitySaveWorker] owns those rows. They are
 * orphaned when that save is gone: WorkManager pruned a finished job, the app
 * was killed between Stop and the enqueue in an older build, or the work was
 * cancelled. Run once per app start, off the main thread.
 */
object ActivityRecovery {
    private const val TAG = "ActivityRecovery"

    /**
     * Whether rows for [id] need a new save: not the session being recorded
     * (paused counts), no save queued or running for it, and not a ride already
     * marked failed — that one waits for the user's Retry instead of looping.
     */
    internal fun needsSave(id: String, liveId: String?, saveUnfinished: Boolean, failed: Boolean): Boolean =
        id != liveId && !saveUnfinished && !failed

    suspend fun sweep(context: Context, prefs: UserPreferences, db: TrackingDatabase, store: PendingActivityStore) {
        val dao = db.activityPointDao()
        val ids = runCatching { dao.activityIds() }.getOrElse { return }
        if (ids.isEmpty()) return
        val liveId = prefs.activitySession.first()?.id
        val wm = WorkManager.getInstance(context)
        for (id in ids) {
            val unfinished = runCatching {
                wm.getWorkInfosForUniqueWorkFlow(ActivitySaveWorker.uniqueName(id)).first().any { !it.state.isFinished }
            }.getOrDefault(true)  // can't tell: leave it alone rather than double-queue
            val entry = store.get(id)
            if (!needsSave(id, liveId, unfinished, entry?.failed == true)) continue
            val start = entry?.startMs?.takeIf { it > 0 } ?: dao.firstFixAt(id) ?: continue
            val end = entry?.endMs?.takeIf { it > 0 } ?: dao.lastFixAt(id) ?: continue
            Log.w(TAG, "Re-queuing the save of orphaned recording $id")
            ActivitySaveWorker.enqueue(context, id, entry?.kind ?: "other", start, end, entry?.pauses)
        }
    }
}
