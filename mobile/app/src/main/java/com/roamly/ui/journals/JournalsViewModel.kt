package com.roamly.ui.journals

import android.content.Context
import android.net.Uri
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.api.JournalListItem
import com.roamly.data.api.JournalListResponse
import com.roamly.data.api.JournalPhoto
import com.roamly.data.api.JournalSaveRequest
import com.roamly.data.api.JournalStatsResponse
import com.roamly.data.api.JournalTrack
import com.roamly.data.cache.DiskCache
import com.roamly.data.cache.JournalDrafts
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.repository.JournalRepository
import com.roamly.data.repository.Result
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.drop
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.toRequestBody
import java.time.LocalDate
import java.time.YearMonth
import javax.inject.Inject

private const val AUTOSAVE_DEBOUNCE_MS = 700L

/** An editable part of an entry; only the ones the user touched are ever sent. */
enum class JournalField { TITLE, BODY, QUICK_NOTE, MOOD, WEATHER, FAVORITE }

data class JournalEditorState(
    val date: LocalDate,
    val loading: Boolean = true,
    val exists: Boolean = false,
    val title: String = "",
    val body: String = "",
    /** The "what I did today" line — the only part of an entry the map shows. */
    val quickNote: String = "",
    val mood: String = "",
    val weather: String = "",
    val isFavorite: Boolean = false,
    val photos: List<JournalPhoto> = emptyList(),
    val track: JournalTrack = JournalTrack(),
    val activities: List<com.roamly.data.api.ActivityDto> = emptyList(),
    val saving: Boolean = false,
    val uploading: Boolean = false,
    /** Set when the day could not be loaded; nothing may be edited or saved. */
    val loadError: String? = null,
    val saveError: String? = null,
    val photoError: String? = null,
    /** Fields edited here that the server has not confirmed. */
    val dirty: Set<JournalField> = emptySet(),
) {
    val editable: Boolean get() = !loading && loadError == null

    fun value(field: JournalField): Any = when (field) {
        JournalField.TITLE -> title
        JournalField.BODY -> body
        JournalField.QUICK_NOTE -> quickNote
        JournalField.MOOD -> mood
        JournalField.WEATHER -> weather
        JournalField.FAVORITE -> isFavorite
    }

    /** The edits to send: untouched fields stay null, so the server keeps its own. */
    fun changes() = JournalSaveRequest(
        title = title.takeIf { JournalField.TITLE in dirty },
        body = body.takeIf { JournalField.BODY in dirty },
        quickNote = quickNote.takeIf { JournalField.QUICK_NOTE in dirty },
        mood = mood.takeIf { JournalField.MOOD in dirty },
        weather = weather.takeIf { JournalField.WEATHER in dirty },
        isFavorite = isFavorite.takeIf { JournalField.FAVORITE in dirty },
    )

    /** A draft left from an earlier, unsaved visit laid over the loaded entry. */
    fun withDraft(draft: JournalSaveRequest?): JournalEditorState {
        if (draft == null) return this
        return copy(
            title = draft.title ?: title,
            body = draft.body ?: body,
            quickNote = draft.quickNote ?: quickNote,
            mood = draft.mood ?: mood,
            weather = draft.weather ?: weather,
            isFavorite = draft.isFavorite ?: isFavorite,
            dirty = dirty + listOfNotNull(
                JournalField.TITLE.takeIf { draft.title != null },
                JournalField.BODY.takeIf { draft.body != null },
                JournalField.QUICK_NOTE.takeIf { draft.quickNote != null },
                JournalField.MOOD.takeIf { draft.mood != null },
                JournalField.WEATHER.takeIf { draft.weather != null },
                JournalField.FAVORITE.takeIf { draft.isFavorite != null },
            ),
        )
    }
}

data class JournalsUiState(
    val stats: JournalStatsResponse? = null,
    /** date string (yyyy-MM-dd) -> calendar entry */
    val byDate: Map<String, JournalListItem> = emptyMap(),
    val recent: List<JournalListItem> = emptyList(),
    val displayMonth: YearMonth = YearMonth.now(),
    val isLoading: Boolean = false,
    val error: String? = null,
    val editor: JournalEditorState? = null,
    val serverUrl: String = "",
    /** A save that failed after the editor closed. */
    val unsaved: String? = null,
)

@HiltViewModel
class JournalsViewModel @Inject constructor(
    private val repo: JournalRepository,
    private val prefs: UserPreferences,
    private val disk: DiskCache,
    private val drafts: JournalDrafts,
    @ApplicationContext private val context: Context,
    journalLock: com.roamly.security.JournalLock,
) : ViewModel() {

    private val _state = MutableStateFlow(JournalsUiState())
    val uiState: StateFlow<JournalsUiState> = _state

    private var autosaveJob: Job? = null

    /** One write at a time, in the order they were asked for. */
    private val saveMutex = Mutex()

    init {
        // Paint last-known data (read off the main thread), then refresh — in that
        // order, so the stale copy can never land on top of the fresh one.
        viewModelScope.launch {
            val cachedStats = disk.read<JournalStatsResponse>(DiskCache.JOURNAL_STATS, JournalStatsResponse::class.java)
            val cachedList = disk.read<JournalListResponse>(DiskCache.JOURNAL_LIST, JournalListResponse::class.java)
            if (cachedStats != null || cachedList != null) {
                applyList(cachedList?.entries ?: emptyList())
                _state.update { it.copy(stats = cachedStats ?: it.stats) }
            }
            refresh()
        }
        viewModelScope.launch { _state.update { it.copy(serverUrl = prefs.serverUrl.first() ?: "") } }
        // The journal lock closed: let go of every entry held in memory. Typing
        // not yet saved is kept as a draft and comes back with the day.
        viewModelScope.launch { journalLock.relocks.drop(1).collect { clearForLock() } }
    }

    fun clearForLock() {
        autosaveJob?.cancel()
        val ed = _state.value.editor
        if (ed != null && ed.editable && ed.dirty.isNotEmpty()) drafts.put(ed.date.toString(), ed.changes())
        _state.value = JournalsUiState(serverUrl = _state.value.serverUrl)
    }

    fun refresh() {
        viewModelScope.launch {
            if (_state.value.recent.isEmpty()) _state.update { it.copy(isLoading = true) }
            when (val r = repo.list()) {
                is Result.Success -> {
                    disk.write(DiskCache.JOURNAL_LIST, r.data)
                    applyList(r.data.entries)
                    _state.update { it.copy(isLoading = false, error = null) }
                    sendWaitingDrafts()
                }
                is Result.Error -> _state.update { it.copy(isLoading = false, error = if (it.recent.isEmpty()) r.message else null) }
            }
            when (val r = repo.stats()) {
                is Result.Success -> {
                    disk.write(DiskCache.JOURNAL_STATS, r.data)
                    _state.update { it.copy(stats = r.data) }
                }
                is Result.Error -> { /* optional */ }
            }
        }
    }

    private fun applyList(entries: List<JournalListItem>) {
        val byDate = entries.associateBy { it.date }
        _state.update { it.copy(byDate = byDate, recent = entries.sortedByDescending { e -> e.date }) }
    }

    fun prevMonth() = _state.update { it.copy(displayMonth = it.displayMonth.minusMonths(1)) }
    fun nextMonth() = _state.update { it.copy(displayMonth = it.displayMonth.plusMonths(1)) }

    // ── Editor ────────────────────────────────────────────────────────────────

    fun openEditor(date: LocalDate) {
        _state.update { it.copy(editor = JournalEditorState(date = date, loading = true)) }
        viewModelScope.launch {
            val result = saveMutex.withLock { repo.detail(date.toString()) }
            // Closed, or another day opened, while this was loading.
            val waiting = _state.value.editor
            if (waiting == null || waiting.date != date || !waiting.loading) return@launch
            when (result) {
                is Result.Success -> {
                    val e = result.data.entry
                    val loaded = JournalEditorState(
                        date = date, loading = false, exists = e.exists,
                        title = e.title, body = e.body, quickNote = e.quickNote.orEmpty(),
                        mood = e.mood, weather = e.weather,
                        isFavorite = e.isFavorite, photos = e.photos, track = result.data.track, activities = result.data.activities,
                    ).withDraft(drafts.get(date.toString()))
                    _state.update { it.copy(editor = loaded) }
                    if (loaded.dirty.isNotEmpty()) scheduleSave()
                }
                is Result.Error -> editEditor(date) { it.copy(loading = false, loadError = result.message) }
            }
        }
    }

    fun retryLoad() {
        _state.value.editor?.let { openEditor(it.date) }
    }

    fun openToday() = openEditor(LocalDate.now())

    private fun editEditor(transform: (JournalEditorState) -> JournalEditorState) {
        _state.update { it.copy(editor = it.editor?.let(transform)) }
    }

    /** [editEditor], but only while [date] is still the day on screen. */
    private fun editEditor(date: LocalDate, transform: (JournalEditorState) -> JournalEditorState) =
        editEditor { if (it.date == date) transform(it) else it }

    private fun change(field: JournalField, transform: (JournalEditorState) -> JournalEditorState) {
        editEditor { if (it.editable) transform(it).copy(dirty = it.dirty + field) else it }
        scheduleSave()
    }

    fun onTitleChange(v: String) = change(JournalField.TITLE) { it.copy(title = v) }
    fun onBodyChange(v: String) = change(JournalField.BODY) { it.copy(body = v) }
    fun onQuickNoteChange(v: String) = change(JournalField.QUICK_NOTE) { it.copy(quickNote = v.take(2000)) }
    fun onWeatherChange(v: String) = change(JournalField.WEATHER) { it.copy(weather = v) }
    fun onMoodChange(v: String) = change(JournalField.MOOD) { it.copy(mood = if (it.mood == v) "" else v) }
    fun onToggleFavorite() = change(JournalField.FAVORITE) { it.copy(isFavorite = !it.isFavorite) }

    private fun scheduleSave() {
        autosaveJob?.cancel()
        autosaveJob = viewModelScope.launch {
            delay(AUTOSAVE_DEBOUNCE_MS)
            // Its own job: the next keystroke must not cancel a request in flight.
            viewModelScope.launch { saveNow() }
        }
    }

    fun retrySave() {
        viewModelScope.launch { saveNow() }
    }

    private suspend fun saveNow() {
        val ed = _state.value.editor ?: return
        if (!ed.editable || ed.dirty.isEmpty()) return
        editEditor(ed.date) { it.copy(saving = true) }
        val error = persist(ed.date.toString(), ed.changes())
        editEditor(ed.date) { now ->
            if (error != null) {
                now.copy(saving = false, saveError = error)
            } else {
                // Anything typed while the request ran is still unconfirmed.
                val stillDirty = now.dirty.filter { it !in ed.dirty || now.value(it) != ed.value(it) }
                now.copy(saving = false, saveError = null, exists = true, dirty = stillDirty.toSet())
            }
        }
    }

    /** Send [changes], keeping a draft on the phone until the server confirms. Returns the error. */
    private suspend fun persist(date: String, changes: JournalSaveRequest): String? {
        drafts.put(date, changes)
        return saveMutex.withLock {
            when (val r = repo.save(date, changes)) {
                is Result.Success -> { drafts.confirm(date, changes); null }
                is Result.Error -> r.message
            }
        }
    }

    /** Retry drafts left by saves that failed while their editor was closed. */
    private suspend fun sendWaitingDrafts() {
        var sent = false
        for (date in drafts.dates()) {
            if (_state.value.editor?.date?.toString() == date) continue
            val draft = drafts.get(date) ?: continue
            if (persist(date, draft) == null) sent = true
        }
        if (drafts.dates().isEmpty()) _state.update { it.copy(unsaved = null) }
        if (sent) refresh()
    }

    fun addPhotos(uris: List<Uri>) {
        val ed = _state.value.editor ?: return
        if (uris.isEmpty()) return
        viewModelScope.launch {
            editEditor { it.copy(uploading = true, photoError = null) }
            val resolver = context.contentResolver
            val parts = uris.mapIndexedNotNull { i, uri ->
                val bytes = runCatching { resolver.openInputStream(uri)?.use { s -> s.readBytes() } }.getOrNull()
                    ?: return@mapIndexedNotNull null
                val type = resolver.getType(uri) ?: "image/jpeg"
                val ext = if (type.contains("png")) "png" else "jpg"
                val body = bytes.toRequestBody(type.toMediaTypeOrNull())
                MultipartBody.Part.createFormData("photos", "photo_$i.$ext", body)
            }
            if (parts.isNotEmpty()) {
                when (val r = repo.uploadPhotos(ed.date.toString(), parts)) {
                    is Result.Success -> editEditor(ed.date) { it.copy(photos = it.photos + r.data.photos, exists = true) }
                    is Result.Error -> editEditor(ed.date) { it.copy(photoError = "Photos not added: ${r.message}") }
                }
            } else {
                editEditor(ed.date) { it.copy(photoError = "Couldn't read those photos.") }
            }
            editEditor(ed.date) { it.copy(uploading = false) }
        }
    }

    fun deletePhoto(id: Int) {
        viewModelScope.launch {
            when (val r = repo.deletePhoto(id)) {
                is Result.Success -> editEditor { it.copy(photos = it.photos.filterNot { p -> p.id == id }, photoError = null) }
                is Result.Error -> editEditor { it.copy(photoError = "Photo not deleted: ${r.message}") }
            }
        }
    }

    fun deleteEntry() {
        val ed = _state.value.editor ?: return
        autosaveJob?.cancel()
        viewModelScope.launch {
            // After any save in flight, which would otherwise recreate the entry.
            when (val r = saveMutex.withLock { repo.delete(ed.date.toString()) }) {
                is Result.Success -> {
                    drafts.remove(ed.date.toString())
                    _state.update { it.copy(editor = it.editor?.takeIf { open -> open.date != ed.date }) }
                    refresh()
                }
                is Result.Error -> editEditor(ed.date) { it.copy(saveError = r.message) }
            }
        }
    }

    fun closeEditor() {
        autosaveJob?.cancel()
        val ed = _state.value.editor ?: return
        _state.update { it.copy(editor = null) }
        if (!ed.editable || ed.dirty.isEmpty()) {
            if (ed.editable) refresh()
            return
        }
        val date = ed.date.toString()
        val changes = ed.changes()
        // On disk before anything can go wrong; removed once the server has it.
        drafts.put(date, changes)
        viewModelScope.launch {
            if (persist(date, changes) != null) {
                _state.update {
                    it.copy(unsaved = "Couldn't save your entry. It's kept on this phone and will be sent later.")
                }
            }
            refresh()
        }
    }

    override fun onCleared() {
        // Typing newer than the last autosave would otherwise go with the screen.
        val ed = _state.value.editor ?: return
        if (ed.editable && ed.dirty.isNotEmpty()) drafts.put(ed.date.toString(), ed.changes())
    }

    /** Build an absolute URL for a (possibly relative) media path. */
    fun mediaUrl(path: String?): String? {
        if (path.isNullOrBlank()) return null
        if (path.startsWith("http")) return path
        return _state.value.serverUrl.trimEnd('/') + path
    }
}
