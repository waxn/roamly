package com.roamly.tracking

import android.content.Context
import android.util.Log
import androidx.hilt.work.HiltWorker
import androidx.work.*
import com.roamly.data.activity.PendingActivity
import com.roamly.data.activity.PendingActivityStore
import com.roamly.data.api.ActivityCreateRequest
import com.roamly.data.api.ActivityRangeDto
import com.roamly.data.api.ActivityTrackChunkRequest
import com.roamly.data.api.RoamlyApi
import com.roamly.data.prefs.ActivitySession
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.prefs.decodePauses
import com.roamly.data.prefs.encodePauses
import com.roamly.notify.AppNotices
import dagger.assisted.Assisted
import dagger.assisted.AssistedInject
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.concurrent.TimeUnit

private const val TAG = "ActivitySaveWorker"
private val ISO = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss'Z'").withZone(ZoneOffset.UTC)

/**
 * Saves a finished recording: the envelope, then the raw track in chunks.
 *
 * The track comes from [ActivityPoint] rows the recorder wrote privately during the
 * ride — it never went through the all-day upload queue. It is sent once, at the
 * end, in order, in chunks of [CHUNK_SIZE]; the server stores it, smooths it, scores
 * it and mirrors a thinned copy into normal history when the final chunk lands.
 *
 * Everything is idempotent, so a retry after any partial success is harmless:
 * `client_id` dedupes the envelope, chunk indices dedupe the track (a chunk the
 * server already holds is acknowledged; one from the future is refused with the
 * index it expects, which is where this resumes). Local rows are deleted only once
 * a response says the track is complete.
 *
 * WorkManager persists the input [Data], so the envelope survives a process kill;
 * the track survives in Room.
 */
@HiltWorker
class ActivitySaveWorker @AssistedInject constructor(
    @Assisted appContext: Context,
    @Assisted params: WorkerParameters,
    private val api: RoamlyApi,
    private val prefs: UserPreferences,
    private val db: TrackingDatabase,
    private val pending: PendingActivityStore,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val clientId = inputData.getString(KEY_CLIENT_ID).orEmpty()
        val startedAt = inputData.getLong(KEY_STARTED_AT, 0L)
        val endedAt = inputData.getLong(KEY_ENDED_AT, 0L)
        if (clientId.isBlank() || startedAt <= 0L || endedAt <= 0L) {
            Log.e(TAG, "Incomplete activity envelope — nothing to save")
            return Result.failure()
        }

        val deviceId = prefs.deviceId.first()?.trim().orEmpty()
        if (deviceId.isBlank()) {
            // A recording can only start while tracking is enabled, which needs a
            // registered device, so this means the device was reset since. Asking
            // again would not help; the card says so and offers Retry.
            Log.e(TAG, "Device ID not set — cannot save activity $clientId")
            return fail(clientId, "This phone has no tracking device set up. Start tracking once, then retry.")
        }

        val dao = db.activityPointDao()
        // Post the envelope first — the overview after Stop is waiting for the
        // server id — and only wait for the recorder's last write before the
        // *track*. Rows already on disk mean a track follows; with none yet (a
        // ride of a second or two) wait to find out.
        val pointCount = dao.count(clientId).takeIf { it > 0 } ?: awaitSettledCount(dao, clientId)
        val pauses = decodePauses(inputData.getString(KEY_PAUSES)).map {
            ActivityRangeDto(ISO.format(Instant.ofEpochMilli(it.startMs)),
                             ISO.format(Instant.ofEpochMilli(it.endMs)), keep = it.keep)
        }

        val body = ActivityCreateRequest(
            clientId = clientId,
            deviceId = deviceId,
            kind = inputData.getString(KEY_KIND) ?: "other",
            title = inputData.getString(KEY_TITLE).orEmpty(),
            notes = inputData.getString(KEY_NOTES).orEmpty(),
            start = ISO.format(Instant.ofEpochMilli(startedAt)),
            end = ISO.format(Instant.ofEpochMilli(endedAt)),
            hasTrack = pointCount > 0,
            pauses = pauses,
        )

        return try {
            val resp = api.createActivity(body)
            when {
                resp.isSuccessful -> {
                    Log.i(TAG, "Saved activity $clientId (created=${resp.body()?.created})")
                    resp.body()?.activity?.id?.takeIf { it > 0 }?.let { pending.setServerId(clientId, it) }
                    if (pointCount > 0) {
                        awaitSettledCount(dao, clientId)
                        uploadTrack(dao, clientId)
                    } else Result.success()
                }
                // Signed out on the server: keep trying (it resumes after a sign-in)
                // and say why the ride is not appearing.
                isSignedOut(resp.code()) -> {
                    Log.w(TAG, "Activity save unauthorised (${resp.code()}) — will retry")
                    AppNotices.signInNeeded(applicationContext)
                    Result.retry()
                }
                // A malformed envelope does not fix itself by being asked again; the
                // card turns into "Not saved" with Retry, and the track stays on disk.
                isRefused(resp.code()) -> {
                    Log.e(TAG, "Activity save rejected (${resp.code()}) — stopping for $clientId")
                    fail(clientId, "The server refused this activity (${resp.code()}).")
                }
                else -> {
                    Log.w(TAG, "Activity save failed (${resp.code()}) — will retry")
                    Result.retry()
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Activity save error — will retry", e)
            Result.retry()
        }
    }

    /** Stop for good and leave a "Not saved" card with Retry; the track stays in Room. */
    private suspend fun fail(clientId: String, error: String): Result {
        pending.markFailed(clientId, error) {
            PendingActivity(
                clientId = clientId,
                kind = inputData.getString(KEY_KIND) ?: "other",
                startMs = inputData.getLong(KEY_STARTED_AT, 0L),
                endMs = inputData.getLong(KEY_ENDED_AT, 0L),
                pauses = inputData.getString(KEY_PAUSES),
            )
        }
        return Result.failure()
    }

    /**
     * Wait for the recorder's last buffered write to land. Stop clears the session
     * and enqueues this worker in the same breath, and the service's final flush
     * runs moments later; reading the track before it would cut off the end of the
     * ride and shift every chunk boundary on a retry.
     */
    private suspend fun awaitSettledCount(dao: ActivityPointDao, clientId: String): Int {
        var last = dao.count(clientId)
        repeat(SETTLE_MAX_CHECKS) {
            delay(SETTLE_CHECK_MS)
            val now = dao.count(clientId)
            if (now == last) return now
            last = now
        }
        return last
    }

    private suspend fun uploadTrack(dao: ActivityPointDao, clientId: String): Result {
        val total = dao.count(clientId)
        val chunks = (total + CHUNK_SIZE - 1) / CHUNK_SIZE
        var chunk = 0
        var cursor = 0L
        var skipTo = -1
        while (chunk < chunks) {
            val rows = dao.after(clientId, cursor, CHUNK_SIZE)
            if (rows.isEmpty()) break
            cursor = rows.last().id
            if (chunk < skipTo) { chunk++; continue }
            val req = ActivityTrackChunkRequest(
                clientId = clientId,
                chunk = chunk,
                final = chunk == chunks - 1,
                points = rows.map { listOf(it.t, it.lat, it.lon, it.alt, it.acc, it.spd) },
            )
            val resp = api.uploadActivityTrack(req)
            val out = resp.body()
            when {
                resp.isSuccessful && out != null -> {
                    if (out.complete) {
                        dao.deleteActivity(clientId)
                        Log.i(TAG, "Track for $clientId uploaded (${out.total} fixes)")
                        return Result.success()
                    }
                    // A duplicate means an earlier attempt got further — jump ahead.
                    if (out.duplicate && out.nextChunk > chunk + 1) skipTo = out.nextChunk
                    chunk++
                }
                resp.code() == 409 -> {
                    // The server is missing an earlier chunk. A retry starts again at
                    // chunk 0, which comes back as a duplicate carrying the index the
                    // server wants — so it resumes exactly there.
                    Log.w(TAG, "Track chunk $chunk out of order — retrying from the server's position")
                    return Result.retry()
                }
                resp.code() == 404 -> return Result.retry()  // envelope not there yet
                isSignedOut(resp.code()) -> {
                    AppNotices.signInNeeded(applicationContext)
                    return Result.retry()
                }
                isRefused(resp.code()) -> {
                    // Keep the local rows: losing a recorded ride over a server
                    // complaint is worse than a buffer that lingers.
                    Log.e(TAG, "Track upload rejected (${resp.code()}) — keeping local copy of $clientId")
                    CaptureStats.bump(CaptureStats.Counter.ACTIVITY_UPLOAD_FAILED)
                    return fail(clientId, "The server refused this activity's track (${resp.code()}).")
                }
                else -> {
                    CaptureStats.bump(CaptureStats.Counter.ACTIVITY_UPLOAD_FAILED)
                    return Result.retry()
                }
            }
        }
        // Every chunk sent without a "complete" — the final one must have been lost.
        return Result.retry()
    }

    companion object {
        private const val KEY_CLIENT_ID  = "client_id"
        private const val KEY_KIND       = "kind"
        private const val KEY_STARTED_AT = "started_at"
        private const val KEY_ENDED_AT   = "ended_at"
        private const val KEY_TITLE      = "title"
        private const val KEY_NOTES      = "notes"
        private const val KEY_PAUSES     = "pauses"

        const val TAG_SAVE = "roamly_activity_save"

        fun uniqueName(clientId: String) = "$TAG_SAVE:$clientId"

        /** Only 401 means "sign in again". The server's 403 on these endpoints is
         *  a permanent refusal (a request without the app's headers, say), which a
         *  sign-in does not change: retried as AUTH it looped forever behind a
         *  bogus sign-in notice. Pure, so it is unit-tested. */
        internal fun isSignedOut(code: Int): Boolean = code == 401

        /** A 4xx that asking again will not fix: stop with "Not saved" and Retry.
         *  408/429 are "later"; 401 is [isSignedOut]. Callers handle their own
         *  special codes (409, 404 on the track) before this. */
        internal fun isRefused(code: Int): Boolean =
            code in 400..499 && code != 401 && code != 408 && code != 429

        /** Rows per upload request: ~100 KB of JSON, well under the server's cap. */
        private const val CHUNK_SIZE = 2000
        private const val SETTLE_CHECK_MS = 1_500L
        private const val SETTLE_MAX_CHECKS = 8

        /**
         * Queue one activity for saving.
         *
         * The unique work name carries the client id on purpose: a single fixed name
         * would make two rides finished back to back collide, and KEEP would silently
         * drop the second envelope.
         */
        fun enqueue(context: Context, session: ActivitySession, endedAtMs: Long): Operation =
            enqueue(context, session.id, session.kind, session.startedAtMs, endedAtMs, encodePauses(session.pauses))

        /** Queue a save from a stored envelope: Retry on a failed card, or orphan recovery. */
        fun enqueue(context: Context, clientId: String, kind: String, startedAtMs: Long, endedAtMs: Long,
                    pauses: String?): Operation {
            val data = Data.Builder()
                .putString(KEY_CLIENT_ID, clientId)
                .putString(KEY_KIND, kind)
                .putLong(KEY_STARTED_AT, startedAtMs)
                .putLong(KEY_ENDED_AT, endedAtMs)
                .putString(KEY_TITLE, "")
                .putString(KEY_NOTES, "")
                .putString(KEY_PAUSES, pauses ?: "")
                .build()

            // KEEP leaves a save already queued or running alone; a finished one
            // (the failed save a Retry follows) does not block a new one.
            return WorkManager.getInstance(context).enqueueUniqueWork(
                uniqueName(clientId), ExistingWorkPolicy.KEEP,
                OneTimeWorkRequestBuilder<ActivitySaveWorker>()
                    .setInputData(data)
                    .setConstraints(
                        Constraints.Builder()
                            .setRequiredNetworkType(NetworkType.CONNECTED)
                            .build()
                    )
                    .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                    .addTag(TAG_SAVE)
                    .build()
            )
        }
    }
}
