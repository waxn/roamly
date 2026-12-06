package com.roamly.data.cache

import android.content.Context
import android.util.Log
import com.google.gson.Gson
import com.roamly.data.api.JournalSaveRequest
import dagger.hilt.android.qualifiers.ApplicationContext
import java.io.File
import javax.inject.Inject
import javax.inject.Singleton

private const val TAG = "JournalDrafts"

/** [newer]'s fields over this draft's; null means "not changed". */
fun JournalSaveRequest.mergedWith(newer: JournalSaveRequest) = JournalSaveRequest(
    title = newer.title ?: title,
    body = newer.body ?: body,
    quickNote = newer.quickNote ?: quickNote,
    mood = newer.mood ?: mood,
    weather = newer.weather ?: weather,
    isFavorite = newer.isFavorite ?: isFavorite,
)

/** What is still unconfirmed once [saved] has reached the server, or null if nothing. */
fun JournalSaveRequest.without(saved: JournalSaveRequest): JournalSaveRequest? {
    val rest = JournalSaveRequest(
        title = title.takeIf { it != saved.title },
        body = body.takeIf { it != saved.body },
        quickNote = quickNote.takeIf { it != saved.quickNote },
        mood = mood.takeIf { it != saved.mood },
        weather = weather.takeIf { it != saved.weather },
        isFavorite = isFavorite.takeIf { it != saved.isFavorite },
    )
    return rest.takeIf { it != JournalSaveRequest() }
}

/**
 * Journal edits the server has not confirmed yet, one small file per day.
 *
 * Kept under filesDir (not the cache directory, which Android may empty): this
 * is writing that exists nowhere else until the save succeeds.
 */
@Singleton
class JournalDrafts @Inject constructor(
    @ApplicationContext context: Context,
    private val gson: Gson,
) {
    private val dir = File(context.filesDir, "journal_drafts")

    private fun fileFor(date: String) = File(dir, "$date.json")

    @Synchronized
    fun get(date: String): JournalSaveRequest? = runCatching {
        val f = fileFor(date)
        if (!f.exists()) null else gson.fromJson(f.readText(), JournalSaveRequest::class.java)
    }.onFailure { Log.w(TAG, "Unreadable draft for $date", it) }.getOrNull()

    @Synchronized
    fun put(date: String, changes: JournalSaveRequest) = write(date, get(date)?.mergedWith(changes) ?: changes)

    @Synchronized
    fun confirm(date: String, saved: JournalSaveRequest) = write(date, get(date)?.without(saved))

    @Synchronized
    fun remove(date: String) = write(date, null)

    @Synchronized
    fun dates(): List<String> = dir.listFiles()?.filter { it.name.endsWith(".json") }?.map { it.name.removeSuffix(".json") }.orEmpty()

    @Synchronized
    fun clearAll() {
        dir.deleteRecursively()
    }

    private fun write(date: String, draft: JournalSaveRequest?) {
        runCatching {
            if (draft == null) {
                fileFor(date).delete()
            } else {
                dir.mkdirs()
                // Write aside, then rename over: a kill mid-write leaves the previous
                // draft intact instead of a truncated file that no longer parses.
                val tmp = File(dir, "$date.json.tmp")
                tmp.writeText(gson.toJson(draft))
                if (!tmp.renameTo(fileFor(date))) {
                    tmp.delete()
                    error("rename failed")
                }
            }
        }.onFailure { Log.w(TAG, "Could not write draft for $date", it) }
    }
}
