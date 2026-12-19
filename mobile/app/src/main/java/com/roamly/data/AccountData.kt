package com.roamly.data

import android.content.Context
import androidx.work.WorkManager
import com.roamly.data.cache.JournalDrafts
import com.roamly.data.prefs.UserPreferences
import com.roamly.health.HealthSyncWorker
import com.roamly.tracking.ActivitySaveWorker
import com.roamly.tracking.TrackingDatabase
import com.roamly.tracking.UploadWorker
import com.roamly.tripblog.TripPostOutbox
import com.roamly.tripblog.TripPostWorker
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import javax.inject.Inject
import javax.inject.Singleton

/**
 * Everything this phone has queued for upload on behalf of the signed-in account.
 *
 * None of it is tagged with an owner, so it has to go when the account does:
 * whoever signs in next would otherwise receive it.
 */
/** What sign-out would delete, by kind. */
data class Unsent(val points: Int, val recordings: Int, val posts: Int, val drafts: Int) {
    val any: Boolean get() = points + recordings + posts + drafts > 0
}

@Singleton
class AccountData @Inject constructor(
    @ApplicationContext private val context: Context,
    private val db: TrackingDatabase,
    private val drafts: JournalDrafts,
    private val prefs: UserPreferences,
) {
    suspend fun discardQueued() = withContext(Dispatchers.IO) {
        val work = WorkManager.getInstance(context)
        UploadWorker.cancelAll(context)
        HealthSyncWorker.cancelPeriodic(context)
        work.cancelUniqueWork(HealthSyncWorker.ONETIME_TAG)
        work.cancelAllWorkByTag(ActivitySaveWorker.TAG_SAVE)
        TripPostWorker.cancel(context)
        // A ride being recorded belongs to the account too: left set, the service
        // would keep recording it and the next account would save it as its own.
        prefs.clearActivity()
        db.pointDao().deleteAll()
        db.cellDao().deleteAll()
        runCatching { com.roamly.tracking.BatteryLog.clear(context) }
        db.activityPointDao().deleteAll()
        TripPostOutbox.clear(context)
        drafts.clearAll()
    }

    /** Count everything still waiting on this phone, for the sign-out warning. */
    suspend fun unsent(): Unsent = withContext(Dispatchers.IO) {
        Unsent(
            points = runCatching { db.pointDao().unsyncedCount() }.getOrDefault(0),
            recordings = runCatching { db.activityPointDao().activityIds().size }.getOrDefault(0),
            posts = runCatching { TripPostOutbox.summaries(context).size }.getOrDefault(0),
            drafts = runCatching { drafts.dates().size }.getOrDefault(0),
        )
    }

    /** A sign-in went through: drop the "sign in again" flag and restart what it held up. */
    fun signedIn() {
        com.roamly.notify.AppNotices.clearSignIn(context)
        TripPostWorker.schedule(context)
    }
}
