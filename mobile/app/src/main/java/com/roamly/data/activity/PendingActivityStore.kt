package com.roamly.data.activity

import com.google.gson.reflect.TypeToken
import com.roamly.data.api.ActivityDto
import com.roamly.data.cache.DiskCache
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import javax.inject.Inject
import javax.inject.Singleton

/**
 * What the phone knew about a just-finished recording, from the moment Stop is
 * tapped until the server has scored it.
 *
 * The save is queued ([com.roamly.tracking.ActivitySaveWorker]): it waits for the
 * recorder's last write, needs a connection, and the server only has figures once
 * the whole track has arrived. Without this the overview after Stop had nothing to
 * show and the Activity list did not have the ride until a later refresh. With it
 * both paint the phone's own figures and line at once, then swap to the server's
 * when they land ([serverId] is filled in by the worker the moment the envelope is
 * accepted).
 *
 * Persisted in the per-account [DiskCache] (wiped at sign-out). The recording
 * itself is in Room until it uploads; this entry also carries what the save
 * worker needs to be queued again ([pauses]), because WorkManager forgets a
 * failed job's input, and the [failed] state the list shows with Retry.
 */
data class PendingActivity(
    val clientId: String,
    val kind: String,
    val startMs: Long,
    val endMs: Long,
    val distanceM: Double = 0.0,
    val movingMs: Long = 0L,
    val activeMs: Long = 0L,
    val maxSpeedMps: Float = 0f,
    /** Thinned live line, `[lat, lng]` per point, one list per stretch between pauses. */
    val segments: List<List<List<Double>>> = emptyList(),
    val serverId: Int? = null,
    val savedAtMs: Long = System.currentTimeMillis(),
    /** The session's finished pauses, [com.roamly.data.prefs.encodePauses] format. */
    val pauses: String? = null,
    /** The save stopped and will not go on by itself: the user retries or discards. */
    val failed: Boolean = false,
    val error: String? = null,
)

@Singleton
class PendingActivityStore @Inject constructor(private val disk: DiskCache) {
    private val type = object : TypeToken<List<PendingActivity>>() {}.type
    private val _items = MutableStateFlow(load())
    val items: StateFlow<List<PendingActivity>> = _items.asStateFlow()

    private fun load(): List<PendingActivity> =
        runCatching { disk.get<List<PendingActivity>>(KEY, type) }.getOrNull().orEmpty()
            .filter { keep(it, System.currentTimeMillis()) }

    private fun save(list: List<PendingActivity>) { disk.put(KEY, list) }

    fun get(clientId: String): PendingActivity? = _items.value.firstOrNull { it.clientId == clientId }

    fun add(p: PendingActivity) {
        _items.update { list -> (listOf(p) + list.filter { it.clientId != p.clientId }).also(::save) }
    }

    /** The server accepted the envelope: this is the id to open and to match on. */
    fun setServerId(clientId: String, id: Int) {
        _items.update { list ->
            list.map { if (it.clientId == clientId && it.serverId != id) it.copy(serverId = id) else it }.also(::save)
        }
    }

    /**
     * The save worker gave up: keep the card, say why, and offer Retry. [fallback]
     * stands in when there is no entry (a ride stopped by the service's safety
     * valve, or recovered from orphaned rows), so a failure is never invisible.
     */
    fun markFailed(clientId: String, error: String, fallback: () -> PendingActivity) {
        _items.update { list ->
            val cur = list.firstOrNull { it.clientId == clientId } ?: fallback()
            (listOf(cur.copy(failed = true, error = error)) + list.filter { it.clientId != clientId }).also(::save)
        }
    }

    /** Retry: back to "Saving…" until the worker says otherwise. */
    fun clearFailed(clientId: String) {
        _items.update { list ->
            list.map { if (it.clientId == clientId) it.copy(failed = false, error = null) else it }.also(::save)
        }
    }

    fun remove(clientId: String) {
        _items.update { list -> list.filter { it.clientId != clientId }.also(::save) }
    }

    /** Forget everything — at sign-out. The file goes with DiskCache.clearAll(),
     *  but this flow is process-lived and would otherwise show the previous
     *  account's "Saving…" cards to the next one. */
    fun clear() {
        _items.value = emptyList()
        save(emptyList())
    }

    /** Drop every entry the server now lists with its figures computed. */
    fun pruneAgainst(server: List<ActivityDto>) {
        val done = server.filter { it.computedAt != null }.map { it.clientId }.toSet()
        if (_items.value.none { it.clientId in done }) return
        _items.update { list -> list.filter { it.clientId !in done }.also(::save) }
    }

    internal companion object {
        const val KEY = "pending_activities"
        /** How long a card lingers once the server has the envelope but the list never
         *  showed it scored (it may have scrolled past the newest page). */
        const val MAX_AGE_MS = 7L * 24 * 3600 * 1000

        /**
         * Only a card the server already has may age out. One it never received is
         * a ride that exists nowhere else, so it stays until it is sent or the
         * user discards it; a failed one stays until the user acts on it.
         */
        fun keep(p: PendingActivity, nowMs: Long): Boolean =
            p.serverId == null || p.failed || nowMs - p.savedAtMs < MAX_AGE_MS
    }
}
