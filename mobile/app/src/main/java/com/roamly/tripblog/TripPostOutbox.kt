package com.roamly.tripblog

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import com.google.gson.Gson
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import java.io.File
import java.util.UUID

/**
 * Trip-blog posts waiting to upload, one folder per post under
 * `filesDir/tripblog_outbox/<clientId>/`: the picked media copied in, plus a
 * `post.json` manifest recording how far the upload got.
 *
 * Media is copied at "Post" time because a photo-picker URI's read grant dies
 * with the process, and the whole point is that a post outlives the app being
 * swiped away on bad hotel wifi. TripPostWorker drains it; the manifest makes
 * every step resumable, and the server dedupes the post itself on clientId.
 */
object TripPostOutbox {
    data class Item(
        val file: String,
        val kind: String,           // "image" | "video"
        val name: String,
        val order: Int,
        var done: Boolean = false,
        var failed: Boolean = false,
        var mediaId: Int? = null,
        var nextChunk: Int = 0,
    )

    data class Pending(
        val blogId: Int,
        val clientId: String,
        val text: String,
        val lat: Double?,
        val lon: Double?,
        val takenAt: String?,
        val items: MutableList<Item>,
        var draftId: Int? = null,
        var error: String? = null,
        /** Stopped for good until the user acts: the server refused the post or a
         *  file, or it never got through. The worker skips it; [retry] clears it. */
        var failed: Boolean = false,
        /** The user chose to publish without the media the server refused. */
        var skipFailedMedia: Boolean = false,
    )

    /** What the trip-blog screen shows for one waiting post. */
    data class Summary(
        val clientId: String,
        val text: String,
        val mediaCount: Int,
        val failedMedia: Int,
        val failed: Boolean,
        val error: String?,
        /** The manifest is there but this build cannot read it: it can only be discarded. */
        val unreadable: Boolean = false,
    )

    private val gson = Gson()

    private fun root(context: Context) = File(context.filesDir, "tripblog_outbox").apply { mkdirs() }

    fun dir(context: Context, clientId: String) = File(root(context), clientId)

    fun all(context: Context): List<Pending> = all(root(context))

    internal fun all(root: File): List<Pending> =
        root.listFiles()?.mapNotNull { d -> load(File(d, "post.json")) }
            ?.sortedBy { it.clientId } ?: emptyList()

    /**
     * Every post folder with a manifest, readable or not. One this build cannot
     * read is reported as failed rather than skipped, so it can be discarded
     * instead of sitting behind an "uploading" line forever.
     */
    fun summaries(context: Context): List<Summary> = summaries(root(context))

    internal fun summaries(root: File): List<Summary> =
        root.listFiles()?.filter { File(it, "post.json").exists() }?.sortedBy { it.name }?.map { d ->
            val p = load(File(d, "post.json"))
            if (p == null) Summary(d.name, "", 0, 0, failed = true, unreadable = true,
                error = "This post can't be read by this version of the app.")
            else Summary(p.clientId, p.text, p.items.size, p.items.count { it.failed }, p.failed, p.error)
        } ?: emptyList()

    fun save(context: Context, p: Pending) = save(root(context), p)

    internal fun save(root: File, p: Pending) {
        val d = File(root, p.clientId).apply { mkdirs() }
        val tmp = File(d, "post.json.tmp")
        tmp.writeText(gson.toJson(p))
        if (!tmp.renameTo(File(d, "post.json"))) throw java.io.IOException("Could not write the post manifest")
    }

    /** Clear a failed post's failure so the worker tries it again. False if it is gone or unreadable. */
    fun retry(context: Context, clientId: String, skipFailedMedia: Boolean = false): Boolean =
        retry(root(context), clientId, skipFailedMedia)

    internal fun retry(root: File, clientId: String, skipFailedMedia: Boolean): Boolean {
        val p = load(File(File(root, clientId), "post.json")) ?: return false
        p.failed = false
        p.error = null
        if (skipFailedMedia) p.skipFailedMedia = true
        // A refused file gets another go unless the user chose to post without it.
        else p.items.forEach { it.failed = false }
        save(root, p)
        return true
    }

    /** Drop every waiting post and its copied media (sign-out). */
    fun clear(context: Context) {
        root(context).deleteRecursively()
    }

    fun remove(context: Context, clientId: String) {
        dir(context, clientId).deleteRecursively()
    }

    /** Throw away one post the user gave up on (from the failed card). */
    fun discard(context: Context, clientId: String) {
        // Only ever a direct child: the id comes back from the UI.
        if (clientId.isBlank() || clientId.contains('/') || clientId.startsWith(".")) return
        remove(context, clientId)
    }

    private fun load(f: File): Pending? = runCatching {
        if (!f.exists()) return@runCatching null
        val obj = JsonParser.parseString(f.readText()).asJsonObject
        if (!obj.has("clientId")) unminify(obj)
        // The folder is named after the clientId: anything that disagrees is a
        // manifest this build cannot read, left on disk rather than half-sent.
        gson.fromJson(obj, Pending::class.java)?.takeIf { it.clientId == f.parentFile?.name }
    }.getOrNull()

    /**
     * Manifests written before the R8 keep rule carry R8's field names, which it
     * hands out in declaration order. Map them back so posts queued by those
     * builds still go out; the clientId check in [load] catches a wrong guess.
     */
    private fun unminify(obj: JsonObject) {
        fun rename(o: JsonObject, names: List<String>) = names.forEachIndexed { i, n ->
            val k = ('a' + i).toString()
            if (o.has(k)) o.add(n, o.remove(k))
        }
        rename(obj, listOf("blogId", "clientId", "text", "lat", "lon", "takenAt", "items", "draftId", "error"))
        obj.getAsJsonArray("items")?.forEach { el ->
            if (el.isJsonObject) rename(el.asJsonObject,
                listOf("file", "kind", "name", "order", "done", "failed", "mediaId", "nextChunk"))
        }
    }

    /** Some picked media could not be read; nothing was queued. */
    class UnreadableMedia(val count: Int) : java.io.IOException("$count photo(s) or video(s) couldn't be read")

    /**
     * Copy the picked media in and write the manifest. Runs off the main thread.
     * All or nothing: if any picked file can't be read (a revoked grant, a cloud
     * item that won't download) the half-built folder is removed and
     * [UnreadableMedia] thrown, so a post is never queued silently missing a photo.
     */
    fun enqueue(
        context: Context, blogId: Int, text: String, lat: Double?, lon: Double?,
        takenAt: String?, media: List<Pair<Uri, String>>,
    ): Pending {
        val picked = media.map { (uri, kind) ->
            Triple(uri, kind, displayName(context, uri) ?: if (kind == "video") "video.mp4" else "photo.jpg")
        }
        return write(root(context), UUID.randomUUID().toString(), blogId, text, lat, lon, takenAt, picked) {
            context.contentResolver.openInputStream(it)
        }
    }

    /** [enqueue]'s copy-and-manifest step, apart from Android's content resolver so it is unit-tested. */
    internal fun <T> write(
        root: File, clientId: String, blogId: Int, text: String, lat: Double?, lon: Double?, takenAt: String?,
        media: List<Triple<T, String, String>>, open: (T) -> java.io.InputStream?,
    ): Pending {
        val d = File(root, clientId).apply { mkdirs() }
        try {
            val items = mutableListOf<Item>()
            var unreadable = 0
            media.forEachIndexed { i, (src, kind, name) ->
                val ext = name.substringAfterLast('.', if (kind == "video") "mp4" else "jpg").lowercase()
                val out = File(d, "m$i.$ext")
                val copied = runCatching {
                    open(src)?.use { input -> out.outputStream().use { input.copyTo(it, 64 * 1024) } } != null
                }.getOrDefault(false)
                if (copied) items += Item(file = out.name, kind = kind, name = name, order = i) else unreadable++
            }
            if (unreadable > 0) throw UnreadableMedia(unreadable)
            val p = Pending(blogId, clientId, text, lat, lon, takenAt, items)
            save(root, p)
            return p
        } catch (e: Exception) {
            // A post folder without a manifest is invisible to the worker and the UI alike.
            d.deleteRecursively()
            throw e
        }
    }

    private fun displayName(context: Context, uri: Uri): String? = runCatching {
        context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) c.getString(0) else null
        }
    }.getOrNull()
}
