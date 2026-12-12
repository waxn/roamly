package com.roamly.tripblog

import android.content.Context
import android.util.Log
import androidx.hilt.work.HiltWorker
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.roamly.data.api.RoamlyApi
import com.roamly.notify.AppNotices
import dagger.assisted.Assisted
import dagger.assisted.AssistedInject
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.File
import java.io.RandomAccessFile
import java.util.concurrent.TimeUnit

/**
 * Drains [TripPostOutbox]: create the post as a draft (idempotent on clientId),
 * upload each photo (shrunk to what the server keeps by [PhotoPrep]), send each
 * video in 8 MB chunks, then publish.
 *
 * Every step is recorded in the manifest as it lands, so a retry — after a
 * dropped connection, a killed process, a reboot — resumes rather than starts
 * over.
 *
 * Nothing the user wrote is ever thrown away here. 401 means this phone has
 * to sign in again, which a retry survives (with a notification saying so). A
 * refusal (any other 4xx) stops the post in a persisted failed state the
 * trip-blog screen shows with Retry and Discard. That includes 403: on these
 * endpoints it is a permanent "not allowed" that signing in again does not
 * change, and retrying it forever behind a sign-in notice helped nobody. A
 * refused or vanished file does the same rather than publishing the post
 * without it, unless the user chose "Post without it". Running out of attempts fails what is left the same way.
 */
@HiltWorker
class TripPostWorker @AssistedInject constructor(
    @Assisted appContext: Context,
    @Assisted params: WorkerParameters,
    private val api: RoamlyApi,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val ctx = applicationContext
        var retry = false
        var authFailed = false
        val waiting = mutableListOf<TripPostOutbox.Pending>()
        for (p in TripPostOutbox.all(ctx)) {
            if (p.failed) continue
            try {
                when (send(p)) {
                    Outcome.DONE -> TripPostOutbox.remove(ctx, p.clientId)
                    Outcome.RETRY -> { retry = true; waiting += p }
                    Outcome.AUTH -> {
                        authFailed = true; retry = true; waiting += p
                        p.error = "Sign in again to send this post."
                        TripPostOutbox.save(ctx, p)
                    }
                    Outcome.FAILED -> { p.failed = true; TripPostOutbox.save(ctx, p) }
                }
            } catch (e: Exception) {
                Log.w(TAG, "trip post ${p.clientId} failed", e)
                p.error = e.message
                runCatching { TripPostOutbox.save(ctx, p) }
                retry = true
                waiting += p
            }
        }
        if (authFailed) AppNotices.signInNeeded(ctx)
        if (!retry) return Result.success()
        if (runAttemptCount + 1 < MAX_ATTEMPTS) return Result.retry()
        // Out of attempts: say so on each post instead of leaving it "uploading"
        // with no worker behind it. Retry on the card starts a fresh run.
        for (p in waiting) {
            p.failed = true
            p.error = p.error?.let { "Gave up after $MAX_ATTEMPTS tries: $it" } ?: "Gave up after $MAX_ATTEMPTS tries."
            runCatching { TripPostOutbox.save(ctx, p) }
        }
        return Result.success()
    }

    internal enum class Outcome { DONE, RETRY, AUTH, FAILED }

    /** How one HTTP answer is handled. Pure, so it is unit-tested. */
    internal enum class Answer { OK, AUTH, REFUSED, LATER }

    private suspend fun send(p: TripPostOutbox.Pending): Outcome {
        val ctx = applicationContext
        val dir = TripPostOutbox.dir(ctx, p.clientId)
        if (p.draftId == null) {
            val r = api.createTripPost(p.blogId, mapOf("client_id" to p.clientId, "publish" to false))
            when (answer(r.code())) {
                Answer.AUTH -> return Outcome.AUTH
                Answer.REFUSED -> { p.error = refusal(r.code(), "post"); return Outcome.FAILED }
                Answer.LATER -> { p.error = "Server answered ${r.code()}; trying again."; return Outcome.RETRY }
                Answer.OK -> {}
            }
            val id = r.body()?.id ?: return Outcome.RETRY
            p.draftId = id
            TripPostOutbox.save(ctx, p)
        }
        val postId = p.draftId!!
        for (item in p.items) {
            if (item.done || item.failed) continue
            val f = File(dir, item.file)
            if (!f.exists()) { item.failed = true; TripPostOutbox.save(ctx, p); continue }
            val step = if (item.kind == "video") sendVideo(p, postId, item, f) else sendPhoto(p.blogId, postId, item, f)
            when (step) {
                Answer.OK -> item.done = true
                Answer.REFUSED -> item.failed = true
                Answer.AUTH -> return Outcome.AUTH
                Answer.LATER -> return Outcome.RETRY
            }
            TripPostOutbox.save(ctx, p)
        }
        val refused = p.items.count { it.failed }
        if (refused > 0 && !p.skipFailedMedia) {
            p.error = if (refused == 1) "1 photo or video couldn't be uploaded."
                      else "$refused photos or videos couldn't be uploaded."
            return Outcome.FAILED
        }
        val body = mutableMapOf<String, Any>("text" to p.text, "publish" to true)
        if (p.lat != null && p.lon != null) { body["lat"] = p.lat; body["lon"] = p.lon }
        p.takenAt?.let { body["taken_at"] = it }
        val r = api.updateTripPost(p.blogId, postId, body)
        return when (answer(r.code())) {
            Answer.OK -> Outcome.DONE
            Answer.AUTH -> Outcome.AUTH
            Answer.REFUSED -> { p.error = refusal(r.code(), "post"); Outcome.FAILED }
            Answer.LATER -> Outcome.RETRY
        }
    }

    private suspend fun sendPhoto(blogId: Int, postId: Int, item: TripPostOutbox.Item, f: File): Answer {
        // The server keeps 2048 px at most: send that, not the camera original.
        val up = PhotoPrep.prepare(f)
        val part = MultipartBody.Part.createFormData("file", item.name, up.asRequestBody("image/*".toMediaTypeOrNull()))
        return answer(api.uploadTripPhoto(blogId, postId, part, item.order.toString().toRequestBody()).code())
    }

    private suspend fun sendVideo(p: TripPostOutbox.Pending, postId: Int, item: TripPostOutbox.Item, f: File): Answer {
        val size = f.length()
        val total = maxOf(1, ((size + CHUNK - 1) / CHUNK).toInt())
        RandomAccessFile(f, "r").use { raf ->
            while (item.nextChunk < total) {
                val i = item.nextChunk
                val start = i.toLong() * CHUNK
                val len = minOf(CHUNK.toLong(), size - start).toInt()
                val buf = ByteArray(len)
                raf.seek(start)
                raf.readFully(buf)
                val chunk = MultipartBody.Part.createFormData(
                    "chunk", "chunk", buf.toRequestBody("application/octet-stream".toMediaTypeOrNull()))
                val r = api.uploadTripVideoChunk(
                    p.blogId, postId, chunk,
                    i.toString().toRequestBody(), total.toString().toRequestBody(),
                    item.name.toRequestBody(), item.order.toString().toRequestBody(),
                    item.mediaId?.toString()?.toRequestBody(),
                )
                val b = r.body()
                if (r.code() == 409) {
                    // Out of order: the server says where it actually is.
                    val next = runCatching {
                        com.google.gson.JsonParser.parseString(r.errorBody()?.string()).asJsonObject.get("next_chunk").asInt
                    }.getOrNull() ?: return Answer.LATER
                    item.nextChunk = next
                } else {
                    when (answer(r.code())) {
                        Answer.OK -> {
                            if (b == null) return Answer.LATER
                            if (b.mediaId != null) item.mediaId = b.mediaId
                            if (b.status == "complete") { item.nextChunk = total; return Answer.OK }
                            item.nextChunk = b.nextChunk ?: (i + 1)
                        }
                        else -> return answer(r.code())
                    }
                }
                TripPostOutbox.save(applicationContext, p)
            }
        }
        return Answer.OK
    }

    companion object {
        private const val TAG = "TripPostWorker"
        private const val UNIQUE = "roamly_trip_post_outbox"
        private const val CHUNK = 8 * 1024 * 1024
        private const val MAX_ATTEMPTS = 40

        internal fun answer(code: Int): Answer = when {
            code in 200..299 -> Answer.OK
            code == 401 -> Answer.AUTH
            code == 408 || code == 429 -> Answer.LATER
            code in 400..499 -> Answer.REFUSED
            else -> Answer.LATER
        }

        private fun refusal(code: Int, what: String): String =
            if (code == 404) "The trip or this $what no longer exists on the server."
            else "The server refused this $what ($code)."

        fun cancel(context: Context) {
            WorkManager.getInstance(context).cancelUniqueWork(UNIQUE)
        }

        // APPEND_OR_REPLACE: a post queued while a drain runs gets its own pass
        // afterwards instead of being missed by the running one.
        fun schedule(context: Context) = enqueue(context, ExistingWorkPolicy.APPEND_OR_REPLACE)

        /**
         * Send now, for a post the user just tapped Post (or Retry) on.
         *
         * [schedule] appends behind whatever is queued, and a drain that is
         * waiting out a retry's backoff (30 s doubling up to hours, after bad
         * wifi) would hold a fresh post back for that long. One drain sends every
         * post in the outbox, so a waiting one is replaced by a run that starts
         * now; a running one is still appended to, never cut off mid-upload.
         */
        suspend fun sendNow(context: Context) {
            val running = withContext(Dispatchers.IO) {
                runCatching { WorkManager.getInstance(context).getWorkInfosForUniqueWork(UNIQUE).get() }
                    .getOrDefault(emptyList())
                    .any { it.state == WorkInfo.State.RUNNING }
            }
            enqueue(context, if (running) ExistingWorkPolicy.APPEND_OR_REPLACE else ExistingWorkPolicy.REPLACE)
        }

        private fun enqueue(context: Context, policy: ExistingWorkPolicy) {
            WorkManager.getInstance(context).enqueueUniqueWork(
                UNIQUE,
                policy,
                OneTimeWorkRequestBuilder<TripPostWorker>()
                    .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                    .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                    .build(),
            )
        }
    }
}
