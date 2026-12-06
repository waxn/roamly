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
        db.activityPointDao().deleteAll()
        TripPostOutbox.clear(context)
        drafts.clearAll()
    }

    /** A sign-in went through: drop the "sign in again" flag and restart what it held up. */
    fun signedIn() {
        com.roamly.notify.AppNotices.clearSignIn(context)
        TripPostWorker.schedule(context)
    }
}
