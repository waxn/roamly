package com.roamly.ui.tripblog

import android.content.Context
import android.net.Uri
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.api.TripCommentDto
import com.roamly.data.api.TripDay
import com.roamly.data.api.TripMyLocation
import com.roamly.data.api.TripPostDto
import com.roamly.data.api.TripStatus
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.repository.Result
import com.roamly.data.repository.TripBlogRepository
import com.roamly.tripblog.TripPostOutbox
import com.roamly.tripblog.TripPostWorker
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import javax.inject.Inject

data class TripBlogUiState(
    val blogId: Int? = null,
    val serverUrl: String = "",
    val status: TripStatus? = null,
    val days: List<TripDay> = emptyList(),
    val nextBefore: String? = null,
    val loading: Boolean = false,
    val loadingMore: Boolean = false,
    val error: String? = null,
    /** Posts still in the outbox: uploading, or stopped and waiting for the user. */
    val outbox: List<TripPostOutbox.Summary> = emptyList(),
)

/** A media item picked in the composer, with what its EXIF said. */
data class PickedMedia(val uri: Uri, val kind: String)

data class ComposerState(
    val text: String = "",
    val media: List<PickedMedia> = emptyList(),
    val lat: Double? = null,
    val lon: Double? = null,
    val locLabel: String? = null,
    val takenAt: String? = null,      // ISO with offset, from EXIF
    val takenLabel: String? = null,
    /** The picked photo the location / time came from, so removing it takes them away too. */
    val locFrom: Uri? = null,
    val timeFrom: Uri? = null,
    val busy: Boolean = false,
    /** Why Post did not go through; the draft is kept so the user can fix it. */
    val error: String? = null,
)

/**
 * Activity-scoped (RoamlyNavHost): one-shot loads only, no continuous
 * collectors — the rule that keeps it off the capture loop's back. The screen
 * calls [load] once per visit.
 */
@HiltViewModel
class TripBlogViewModel @Inject constructor(
    @ApplicationContext private val context: Context,
    private val repo: TripBlogRepository,
    private val prefs: UserPreferences,
) : ViewModel() {

    private val _state = MutableStateFlow(TripBlogUiState())
    val state: StateFlow<TripBlogUiState> = _state

    private val _composer = MutableStateFlow(ComposerState())
    val composer: StateFlow<ComposerState> = _composer

    fun load() {
        viewModelScope.launch {
            val id = prefs.featuredTripId.first() ?: repo.refreshFeatured()?.id ?: run {
                _state.update { it.copy(blogId = null, error = "No trip is set up yet.") }
                return@launch
            }
            val switched = _state.value.blogId != id
            val outbox = readOutbox()
            _state.update {
                it.copy(blogId = id, serverUrl = prefs.serverUrl.first().orEmpty(),
                    loading = it.days.isEmpty() || switched, error = null,
                    outbox = outbox,
                    days = if (switched) emptyList() else it.days,
                    status = if (switched) null else it.status)
            }
            if (outbox.any { !it.failed }) TripPostWorker.schedule(context)
            refresh(id)
            // The featured trip may have changed on the web.
            repo.refreshFeatured()
        }
    }

    private suspend fun refresh(id: Int) {
        val st = repo.status(id)
        val fd = repo.feed(id, null)
        _state.update { s ->
            s.copy(
                status = (st as? Result.Success)?.data ?: s.status,
                days = (fd as? Result.Success)?.data?.days ?: s.days,
                nextBefore = (fd as? Result.Success)?.data?.nextBefore ?: if (fd is Result.Success) null else s.nextBefore,
                loading = false,
                error = (fd as? Result.Error)?.message?.takeIf { s.days.isEmpty() },
            )
        }
    }

    fun reload() {
        val id = _state.value.blogId ?: return load()
        viewModelScope.launch {
            val outbox = readOutbox()
            _state.update { it.copy(outbox = outbox) }
            refresh(id)
        }
    }

    private suspend fun readOutbox(): List<TripPostOutbox.Summary> =
        withContext(Dispatchers.IO) { runCatching { TripPostOutbox.summaries(context) }.getOrDefault(emptyList()) }

    /**
     * Re-read the outbox while the screen shows uploads. When one drops out the
     * worker has delivered it, so the feed is refreshed to show it.
     */
    fun refreshOutbox() {
        viewModelScope.launch {
            val before = _state.value.outbox.filter { !it.failed }.map { it.clientId }.toSet()
            val outbox = readOutbox()
            _state.update { it.copy(outbox = outbox) }
            val id = _state.value.blogId
            if (id != null && before.any { c -> outbox.none { it.clientId == c } }) refresh(id)
        }
    }

    /** Send a failed post again; [withoutFailedMedia] publishes it without the files the server refused. */
    fun retryPost(clientId: String, withoutFailedMedia: Boolean = false) {
        viewModelScope.launch {
            withContext(Dispatchers.IO) { TripPostOutbox.retry(context, clientId, withoutFailedMedia) }
            TripPostWorker.sendNow(context)
            refreshOutbox()
        }
    }

    fun discardPost(clientId: String) {
        viewModelScope.launch {
            withContext(Dispatchers.IO) { TripPostOutbox.discard(context, clientId) }
            refreshOutbox()
        }
    }

    fun loadMore() {
        val s = _state.value
        val id = s.blogId ?: return
        val before = s.nextBefore ?: return
        if (s.loadingMore) return
        _state.update { it.copy(loadingMore = true) }
        viewModelScope.launch {
            when (val r = repo.feed(id, before)) {
                is Result.Success -> _state.update { st ->
                    val known = st.days.map { it.date }.toSet()
                    st.copy(days = st.days + r.data.days.filter { it.date !in known },
                        nextBefore = r.data.nextBefore, loadingMore = false)
                }
                is Result.Error -> _state.update { it.copy(loadingMore = false) }
            }
        }
    }

    private fun updatePost(postId: Int, f: (TripPostDto) -> TripPostDto) {
        _state.update { s ->
            s.copy(days = s.days.map { d -> d.copy(posts = d.posts.map { if (it.id == postId) f(it) else it }) })
        }
    }

    fun react(post: TripPostDto, emoji: String) {
        val id = _state.value.blogId ?: return
        viewModelScope.launch {
            val r = repo.react(id, post.id, emoji)
            if (r is Result.Success) updatePost(post.id) { p ->
                p.copy(reactions = r.data.reactions,
                    myReactions = if (r.data.on) (p.myReactions + emoji).distinct() else p.myReactions - emoji)
            }
        }
    }

    fun comment(post: TripPostDto, text: String, onDone: (Boolean) -> Unit) {
        val id = _state.value.blogId ?: return
        viewModelScope.launch {
            when (val r = repo.comment(id, post.id, text)) {
                is Result.Success -> {
                    updatePost(post.id) { it.copy(comments = it.comments + r.data, commentCount = it.commentCount + 1) }
                    onDone(true)
                }
                is Result.Error -> onDone(false)
            }
        }
    }

    fun loadAllComments(post: TripPostDto) {
        val id = _state.value.blogId ?: return
        viewModelScope.launch {
            val r = repo.comments(id, post.id)
            if (r is Result.Success) updatePost(post.id) { it.copy(comments = r.data, commentCount = r.data.size) }
        }
    }

    fun deleteComment(post: TripPostDto, c: TripCommentDto) {
        val id = _state.value.blogId ?: return
        viewModelScope.launch {
            if (repo.deleteComment(id, c.id) is Result.Success)
                updatePost(post.id) { p -> p.copy(comments = p.comments.filter { it.id != c.id }, commentCount = p.commentCount - 1) }
        }
    }

    fun deletePost(post: TripPostDto) {
        val id = _state.value.blogId ?: return
        viewModelScope.launch {
            if (repo.deletePost(id, post.id) is Result.Success) {
                _state.update { s -> s.copy(days = s.days.map { d -> d.copy(posts = d.posts.filter { it.id != post.id }) }
                    .filter { it.posts.isNotEmpty() }) }
            }
        }
    }

    // ── composer ────────────────────────────────────────────────────────────

    fun setText(t: String) = _composer.update { it.copy(text = t) }

    fun addMedia(items: List<PickedMedia>) {
        _composer.update { it.copy(media = it.media + items) }
        scanExif(items)
    }

    /** The background EXIF read; [submit] waits for it so a quick Post keeps the photo's location. */
    private var exifJob: Job? = null

    /**
     * The first photo with GPS gives the post its location, and the first with
     * a time its time, as on the web; a location or time the user set wins.
     */
    private fun scanExif(items: List<PickedMedia>) {
        val prev = exifJob
        exifJob = viewModelScope.launch(Dispatchers.IO) {
            prev?.join()
            for (m in items.filter { it.kind == "image" }) {
                val now = _composer.value
                if (now.lat != null && now.takenAt != null) break
                if (now.media.none { it.uri == m.uri }) continue
                val ex = MediaExif.read(context, m.uri) ?: continue
                _composer.update { c ->
                    if (c.media.none { it.uri == m.uri }) return@update c
                    val loc = c.lat == null && ex.lat != null && ex.lon != null
                    val time = c.takenAt == null && ex.takenAt != null
                    c.copy(
                        lat = if (loc) ex.lat else c.lat, lon = if (loc) ex.lon else c.lon,
                        locLabel = if (loc) "Where the photo was taken" else c.locLabel,
                        locFrom = if (loc) m.uri else c.locFrom,
                        takenAt = if (time) ex.takenAt else c.takenAt,
                        takenLabel = if (time) ex.takenLabel else c.takenLabel,
                        timeFrom = if (time) m.uri else c.timeFrom,
                    )
                }
            }
        }
    }

    fun removeMedia(m: PickedMedia) {
        var rescan = false
        _composer.update { c ->
            val loc = c.locFrom == m.uri
            val time = c.timeFrom == m.uri
            rescan = loc || time
            c.copy(
                media = c.media - m,
                lat = if (loc) null else c.lat, lon = if (loc) null else c.lon,
                locLabel = if (loc) null else c.locLabel, locFrom = if (loc) null else c.locFrom,
                takenAt = if (time) null else c.takenAt, takenLabel = if (time) null else c.takenLabel,
                timeFrom = if (time) null else c.timeFrom,
            )
        }
        // The next photo with GPS or a time takes over.
        if (rescan) scanExif(_composer.value.media)
    }

    fun clearLocation() = _composer.update { it.copy(lat = null, lon = null, locLabel = null, locFrom = null) }

    fun clearTime() = _composer.update { it.copy(takenAt = null, takenLabel = null, timeFrom = null) }

    fun setPicked(lat: Double, lon: Double) =
        _composer.update { it.copy(lat = lat, lon = lon, locLabel = "Picked on the map", locFrom = null) }

    fun useMyLocation(onMissing: () -> Unit) {
        val id = _state.value.blogId ?: return
        viewModelScope.launch {
            val loc: TripMyLocation? = repo.myLocation(id)
            if (loc == null) { onMissing(); return@launch }
            val ago = if (loc.ageS > 3600) " (${loc.ageS / 3600} h ago)" else ""
            _composer.update { it.copy(lat = loc.lat, lon = loc.lon, locLabel = (loc.city.ifBlank { "Current location" }) + ago, locFrom = null) }
        }
    }

    /** Where the map picker should open: the poster's own latest fix, else a
     *  traveller, else the newest post. Null when the trip has nothing yet. */
    suspend fun pickerArea(): Pair<Double, Double>? {
        val st = _state.value
        st.blogId?.let { id -> repo.myLocation(id)?.let { return it.lat to it.lon } }
        val s = st.status ?: return null
        (s.people.firstOrNull { !it.stale } ?: s.people.firstOrNull())?.let { return it.spot.lat to it.spot.lon }
        return s.pins.lastOrNull()?.let { it.lat to it.lon }
    }

    fun resetComposer() {
        exifJob?.cancel()
        exifJob = null
        _composer.value = ComposerState()
    }

    /** Copy the media into the outbox and hand off to the worker. */
    fun submit(onQueued: () -> Unit) {
        val id = _state.value.blogId ?: return
        if (_composer.value.text.isBlank() && _composer.value.media.isEmpty()) return
        _composer.update { it.copy(busy = true, error = null) }
        viewModelScope.launch {
            // A Post tapped right after picking must not go out before the photo's location is read.
            exifJob?.join()
            val c = _composer.value
            val queued = runCatching {
                withContext(Dispatchers.IO) {
                    TripPostOutbox.enqueue(context, id, c.text.trim(), c.lat, c.lon, c.takenAt,
                        c.media.map { it.uri to it.kind })
                }
            }
            queued.exceptionOrNull()?.let { e ->
                val msg = when (e) {
                    is TripPostOutbox.UnreadableMedia ->
                        if (e.count == 1) "One photo or video couldn't be read. Remove it, or pick it again, and post."
                        else "${e.count} photos or videos couldn't be read. Remove them, or pick them again, and post."
                    else -> "Couldn't save the post on this phone (${e.message ?: e.javaClass.simpleName}). It wasn't sent."
                }
                _composer.update { it.copy(busy = false, error = msg) }
                return@launch
            }
            TripPostWorker.sendNow(context)
            _composer.value = ComposerState()
            val outbox = readOutbox()
            _state.update { it.copy(outbox = outbox) }
            onQueued()
        }
    }
}
