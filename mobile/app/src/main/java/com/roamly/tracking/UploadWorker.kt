package com.roamly.tracking

import android.content.Context
import android.os.Build
import android.util.Log
import androidx.hilt.work.HiltWorker
import androidx.work.*
import com.roamly.data.api.CellPushRequest
import com.roamly.data.api.CellSamplePayload
import com.roamly.data.api.LocationPushPayload
import com.roamly.data.api.RoamlyApi
import com.roamly.data.api.isPointRejection
import com.roamly.data.prefs.UserPreferences
import com.roamly.net.LocalNetwork
import com.roamly.notify.AppNotices
import dagger.assisted.Assisted
import dagger.assisted.AssistedInject
import kotlinx.coroutines.flow.first
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.concurrent.TimeUnit

private const val TAG = "UploadWorker"
private const val BATCH = 100
private const val CELL_BATCH = 300
private val ISO = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss'Z'").withZone(ZoneOffset.UTC)

/**
 * Uploads cached points to the server. Tries the batch endpoint first (100 points
 * per HTTP call), falling back to single-point push if the server returns 404/405
 * (older instance without /api/push/batch/). Auth is injected by AppModule interceptors.
 */
@HiltWorker
class UploadWorker @AssistedInject constructor(
    @Assisted appContext: Context,
    @Assisted params: WorkerParameters,
    private val db: TrackingDatabase,
    private val api: RoamlyApi,
    private val prefs: UserPreferences,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val deviceId = prefs.deviceId.first()?.trim().orEmpty()
        if (deviceId.isBlank()) {
            writeSyncResult(false, 0, "Device ID not set")
            return Result.success()
        }

        // Battery logging (off unless switched on): a snapshot before this run's
        // uploads wake the radio. Its own try, so it can never affect the points.
        runCatching {
            if (prefs.batteryLoggingEnabled.first()) CaptureStats.bump(CaptureStats.Counter.UPLOAD_RUNS)
            BatteryLog.sampleIfDue(applicationContext, prefs, deviceId)
        }.onFailure { Log.w(TAG, "Battery snapshot failed", it) }

        var uploaded = 0
        var authFailed = false
        var pointsOutcome: Result? = null

        while (true) {
            val batch = db.pointDao().getUnsynced(BATCH)
            if (batch.isEmpty()) break

            when (val result = uploadBatch(batch, deviceId)) {
                is UploadResult.Success    -> uploaded += result.count
                is UploadResult.AuthFailed -> {
                    writeSyncResult(false, uploaded, result.message)
                    authFailed = true
                    pointsOutcome = Result.success()
                }
                is UploadResult.RetriableError -> {
                    writeSyncResult(false, uploaded, result.message)
                    pointsOutcome = Result.retry()
                }
            }
            if (pointsOutcome != null) break
            if (batch.size < BATCH) break
        }

        if (pointsOutcome == null) {
            db.pointDao().pruneOldSynced(System.currentTimeMillis() - 7 * 86_400_000L)
        }

        // Cell samples ride the same worker, and therefore the same radio
        // wake-up, rather than getting a second periodic job of their own.
        // Failures here never fail the points upload: points are the product,
        // cell coverage is an extra.
        //
        // Reached even when the points drain bailed out, which it did not used
        // to be: both early returns sat above this line, so one transient point
        // error also skipped every cell batch and the backlog just grew. Auth
        // is the exception — nothing will upload without it, so there is no
        // point burning a request to prove it.
        if (!authFailed) {
            // "No such endpoint" is only believable when this server just took
            // points; a wrong URL answers 404 to everything.
            runCatching { uploadCellSamples(deviceId, serverConfirmed = pointsOutcome == null && uploaded > 0) }
                .onFailure { Log.w(TAG, "Cell upload failed", it) }
            // Battery snapshots ride the same wake-up too, and the same rule: never
            // the points' problem.
            runCatching { BatteryLog.upload(applicationContext, api) }
                .onFailure { Log.w(TAG, "Battery upload failed", it) }
        }

        // A revoked key or expired session stops every upload: say so where it can't
        // be missed (notification + the You tab), rather than only in the sync line.
        if (authFailed) AppNotices.signInNeeded(applicationContext)
        else if (uploaded > 0) AppNotices.clearSignIn(applicationContext)

        // Android 17+ blocks a local-network server without the permission, and
        // the blocked connection only times out, so the sync line alone would
        // read as "server down". Checked only after a failure: it may do a DNS lookup.
        if (uploaded > 0) AppNotices.clearLocalNetwork(applicationContext)
        else if (pointsOutcome != null && !authFailed &&
            LocalNetwork.blocks(applicationContext, prefs.serverUrl.first())
        ) AppNotices.localNetworkNeeded(applicationContext)

        pointsOutcome?.let { return it }

        Log.i(TAG, "Uploaded $uploaded points")
        writeSyncResult(true, uploaded, "")
        return Result.success()
    }

    /**
     * Drain the cell-sample queue.
     *
     * There is no single-sample fallback, so a 404/405 — an older server with no
     * such endpoint — marks the batch synced **without uploading it**. Dropping
     * the data is deliberate: the alternative is a table on the phone that grows
     * forever against a server that will never accept it. The loss is counted so
     * Diagnostics shows it rather than it looking like a clean upload. A 404 is
     * only believed when [serverConfirmed] (the same server just took points);
     * otherwise the samples are kept.
     */
    private suspend fun uploadCellSamples(deviceId: String, serverConfirmed: Boolean) {
        while (true) {
            val batch = db.cellDao().getUnsynced(CELL_BATCH)
            if (batch.isEmpty()) break

            val resp = api.pushCellSamples(
                CellPushRequest(batch.map { it.toCellPayload(deviceId) })
            )
            when {
                resp.isSuccessful -> {
                    // A 2xx is NOT proof the rows landed. The server skips rows
                    // it cannot parse and still answers 200, so marking the
                    // batch synced on the status code alone deleted readings it
                    // had silently dropped — which is how a phone holding
                    // thousands ended up facing a server holding hundreds.
                    val accepted = resp.body()?.accepted ?: batch.size
                    val lost = batch.size - accepted
                    if (lost > 0) {
                        CaptureStats.bump(CaptureStats.Counter.CELL_UPLOAD_REJECTED, lost)
                        Log.w(TAG, "Server kept $accepted of ${batch.size} cell samples")
                    }
                    // Still marked synced even when some were rejected: the
                    // server rejected them for being malformed, so re-sending
                    // the same bytes forever would wedge the queue behind rows
                    // that can never land. The counter is what makes the loss
                    // visible instead of silent.
                    db.cellDao().markSynced(batch.map { it.id })
                    CaptureStats.lastCellUploadError = ""
                }
                serverConfirmed && (resp.code() == 404 || resp.code() == 405) -> {
                    CaptureStats.bump(CaptureStats.Counter.CELL_UPLOAD_UNSUPPORTED, batch.size)
                    CaptureStats.lastCellUploadError = "server has no /api/cells/push/"
                    db.cellDao().markSynced(batch.map { it.id })
                    Log.w(TAG, "Server has no cell endpoint; dropping ${batch.size} samples")
                }
                // Anything else — auth, a malformed batch, a 5xx — leaves the rows
                // unsynced for the next run. They are small and the queue is
                // bounded by the capture gate, so there is nothing to protect
                // against by dropping them here.
                else -> {
                    // Left unsynced on purpose — a 5xx, an auth failure or a
                    // rejected batch all mean "try again", never "throw away".
                    CaptureStats.bump(CaptureStats.Counter.CELL_UPLOAD_FAILED)
                    CaptureStats.lastCellUploadError = "HTTP ${resp.code()}"
                    Log.w(TAG, "Cell upload rejected (${resp.code()})")
                    return
                }
            }
            if (batch.size < CELL_BATCH) break
        }
        db.cellDao().pruneOldSynced(System.currentTimeMillis() - 7 * 86_400_000L)
    }

    /**
     * Upload one batch (≤100 points). Tries the batch endpoint first; if it is
     * absent (404/405), too big for a proxy (413), refused by the server's own
     * validation, or unreachable, falls through to single-point. A point leaves
     * the queue only when stored, or when the server says it never can be
     * ([isPointRejection]); every other answer keeps it for a retry.
     */
    private suspend fun uploadBatch(batch: List<CachedPoint>, deviceId: String): UploadResult {
        // ── Batch path ────────────────────────────────────────────────────────
        try {
            val resp = api.pushLocationBatch(batch.map { it.toPayload(deviceId) })
            val code = resp.code()
            when {
                resp.isSuccessful -> {
                    // The server skips points it can never store and says how many.
                    val rejected = (resp.body()?.rejected ?: 0).coerceIn(0, batch.size)
                    if (rejected > 0) CaptureStats.bump(CaptureStats.Counter.UPLOAD_DROPPED, rejected)
                    db.pointDao().markSynced(batch.map { it.id })
                    return UploadResult.Success(batch.size - rejected)
                }
                code == 401 || code == 403 ->
                    return UploadResult.AuthFailed("Auth failed ($code) — check API key")
                code == 404 || code == 405 || code == 413 -> Unit
                isPointRejection(code, resp.errorBody()?.string()) ->
                    Log.w(TAG, "Batch rejected by server, retrying point by point")
                else -> return UploadResult.RetriableError("Server error $code")
            }
        } catch (_: Exception) {
            // Network error — fall through to single-point
        }

        // ── Single-point fallback ─────────────────────────────────────────────
        val syncedIds = mutableListOf<Long>()
        val rejectedIds = mutableListOf<Long>()
        var failure: UploadResult? = null
        for (point in batch) {
            try {
                val resp = api.pushLocation(point.toPayload(deviceId))
                val code = resp.code()
                when {
                    resp.isSuccessful -> syncedIds.add(point.id)
                    code == 401 || code == 403 ->
                        failure = UploadResult.AuthFailed("Auth failed ($code) — check API key")
                    isPointRejection(code, resp.errorBody()?.string()) -> rejectedIds.add(point.id)
                    else -> failure = UploadResult.RetriableError("Server error $code")
                }
            } catch (e: Exception) {
                failure = UploadResult.RetriableError(e.message ?: "Network error")
            }
            if (failure != null) break
        }
        db.pointDao().markSynced(syncedIds)
        if (rejectedIds.isNotEmpty()) {
            // Set aside, not deleted, and counted so Diagnostics shows it.
            db.pointDao().quarantine(rejectedIds)
            Log.w(TAG, "${rejectedIds.size} point(s) rejected by the server and set aside")
            CaptureStats.bump(CaptureStats.Counter.UPLOAD_DROPPED, rejectedIds.size)
        }
        return failure ?: UploadResult.Success(syncedIds.size)
    }

    private suspend fun writeSyncResult(success: Boolean, count: Int, error: String) {
        prefs.setSyncResult(System.currentTimeMillis(), success, count, error)
    }

    private sealed class UploadResult {
        data class Success(val count: Int) : UploadResult()
        data class AuthFailed(val message: String) : UploadResult()
        data class RetriableError(val message: String) : UploadResult()
    }

    companion object {
        const val ONETIME_TAG  = "roamly_upload_now"
        private const val PERIODIC_TAG = "roamly_upload_periodic"

        fun scheduleNow(context: Context, syncOnMobileData: Boolean = true, replace: Boolean = false) {
            WorkManager.getInstance(context).enqueueUniqueWork(
                ONETIME_TAG, if (replace) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP,
                OneTimeWorkRequestBuilder<UploadWorker>()
                    .setConstraints(
                        Constraints.Builder()
                            .setRequiredNetworkType(
                                if (syncOnMobileData) NetworkType.CONNECTED else NetworkType.UNMETERED
                            )
                            .build()
                    )
                    // Below Android 12 expedited work runs as a foreground
                    // service, which would need getForegroundInfo().
                    .apply {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                            setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                        }
                    }
                    .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                    .addTag(ONETIME_TAG)
                    .build()
            )
        }

        fun schedulePeriodic(context: Context, syncOnMobileData: Boolean = true) {
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(
                PERIODIC_TAG, ExistingPeriodicWorkPolicy.KEEP,
                PeriodicWorkRequestBuilder<UploadWorker>(15, TimeUnit.MINUTES)
                    .setConstraints(
                        Constraints.Builder()
                            .setRequiredNetworkType(
                                if (syncOnMobileData) NetworkType.CONNECTED else NetworkType.UNMETERED
                            )
                            .build()
                    )
                    .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 1, TimeUnit.MINUTES)
                    .addTag(PERIODIC_TAG)
                    .build()
            )
        }

        fun reschedulePeriodic(context: Context, syncOnMobileData: Boolean) {
            WorkManager.getInstance(context).cancelUniqueWork(PERIODIC_TAG)
            schedulePeriodic(context, syncOnMobileData)
        }

        /** Stop both the periodic drain and any one-time run. */
        fun cancelAll(context: Context) {
            cancelPeriodic(context)
            WorkManager.getInstance(context).cancelUniqueWork(ONETIME_TAG)
        }

        fun cancelPeriodic(context: Context) {
            WorkManager.getInstance(context).cancelUniqueWork(PERIODIC_TAG)
        }
    }
}

private fun CellSample.toCellPayload(deviceId: String) = CellSamplePayload(
    clientId  = clientId,
    deviceId  = deviceId,
    timestamp = ISO.format(Instant.ofEpochMilli(timestamp)),
    latitude  = latitude,
    longitude = longitude,
    accuracy  = accuracy,
    rat       = rat,
    role      = role,
    simSlot   = simSlot,
    carrier   = carrier,
    mcc       = mcc,
    mnc       = mnc,
    tac       = tac,
    cid       = cid,
    pci       = pci,
    earfcn    = earfcn,
    band      = band,
    dbm       = dbm,
    asu       = asu,
    level     = level,
    rsrq      = rsrq,
)

private fun CachedPoint.toPayload(deviceId: String) = LocationPushPayload(
    deviceId  = deviceId,
    latitude  = latitude,
    longitude = longitude,
    timestamp = ISO.format(Instant.ofEpochMilli(timestamp)),
    altitude  = altitude,
    accuracy  = accuracy,
    speed     = speed,
    battery   = battery,
)
