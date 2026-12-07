package com.roamly.ui.record

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.ContentCut
import androidx.compose.material.icons.rounded.History
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RangeSlider
import androidx.compose.material3.SliderDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.api.ActivityDto
import com.roamly.data.api.ActivityRangeDto
import com.roamly.data.api.ActivityTrackResponse
import com.roamly.data.api.ActivityUpdateRequest
import com.roamly.data.api.ActivityVersionDto
import com.roamly.data.api.RoamlyApi
import com.roamly.ui.kit.AtlasButton
import com.roamly.ui.kit.AtlasChip
import com.roamly.ui.kit.AtlasDialog
import com.roamly.ui.kit.AtlasField
import com.roamly.ui.kit.ButtonKind
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.kit.IconAction
import com.roamly.ui.kit.MapViewHost
import com.roamly.ui.kit.Panel
import com.roamly.ui.kit.PushedScreen
import com.roamly.ui.kit.SectionTitle
import com.roamly.ui.kit.Skeleton
import com.roamly.ui.kit.Units
import com.roamly.ui.kit.addGlowLine
import com.roamly.ui.kit.fitTo
import com.roamly.ui.kit.rememberAtlasMapView
import com.roamly.ui.theme.Atlas
import com.roamly.ui.theme.SquircleRadius
import com.roamly.ui.theme.SquircleShape
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.osmdroid.util.GeoPoint
import java.util.Locale
import javax.inject.Inject

/** One vertex of the current track, with its time, for the edit preview. */
internal data class TimedPoint(val t: Long, val p: GeoPoint)

data class ActivityEditState(
    val activity: ActivityDto? = null,
    val title: String = "",
    val notes: String = "",
    val kind: String = "other",
    val startMs: Long = 0L,
    val endMs: Long = 0L,
    /** The slider range: an hour either side of the window or the recording. */
    val spanStartMs: Long = 0L,
    val spanEndMs: Long = 0L,
    val cuts: List<Pair<Long, Long>> = emptyList(),
    val versions: List<ActivityVersionDto> = emptyList(),
    val loading: Boolean = true,
    val saving: Boolean = false,
    val error: String? = null,
)

/**
 * Edits an activity on the server: name, type, notes, start and end (crop inside
 * the recording, or reach past it so normal tracking points are added) and cut
 * sections. The server keeps every previous state as a version and recomputes the
 * figures; the recording itself is never changed.
 */
@HiltViewModel
class ActivityEditViewModel @Inject constructor(private val api: RoamlyApi) : ViewModel() {
    private val _state = MutableStateFlow(ActivityEditState())
    val state: StateFlow<ActivityEditState> = _state.asStateFlow()
    private val _track = MutableStateFlow<List<List<TimedPoint>>>(emptyList())
    internal val track: StateFlow<List<List<TimedPoint>>> = _track.asStateFlow()
    private var loadedId = -1

    fun load(id: Int) {
        if (loadedId == id) return
        loadedId = id
        viewModelScope.launch {
            val act = runCatching { api.getActivity(id).body()?.activity }.getOrNull()
            if (act == null) {
                // Forget the id, so Retry (or reopening the screen) loads again
                // instead of being swallowed by the guard above.
                loadedId = -1
                _state.update { it.copy(loading = false, error = "Couldn't load this activity.") }
                return@launch
            }
            adopt(act)
            launch { loadVersions() }
            val tr = runCatching { api.getActivityTrack(id).body() }.getOrNull()
            if (tr != null) _track.value = timed(tr)
        }
    }

    fun retryLoad(id: Int) {
        _state.update { it.copy(loading = true, error = null) }
        load(id)
    }

    private fun adopt(act: ActivityDto) {
        val s = isoToMs(act.start) ?: 0L
        val e = isoToMs(act.end) ?: s
        val rs = isoToMs(act.recordedStart) ?: s
        val re = isoToMs(act.recordedEnd) ?: e
        _state.update {
            it.copy(
                activity = act, title = act.title, notes = act.notes, kind = act.kind,
                startMs = s, endMs = e,
                spanStartMs = minOf(s, rs) - HOUR_MS, spanEndMs = maxOf(e, re) + HOUR_MS,
                cuts = act.cuts.orEmpty().mapNotNull { c ->
                    val a = isoToMs(c.start); val b = isoToMs(c.end)
                    if (a != null && b != null && b > a) a to b else null
                },
                loading = false, error = null,
            )
        }
    }

    private fun timed(tr: ActivityTrackResponse): List<List<TimedPoint>> =
        tr.segments.mapIndexed { si, seg ->
            val ts = tr.times.getOrNull(si).orEmpty()
            seg.mapIndexedNotNull { i, c ->
                val t = ts.getOrNull(i) ?: return@mapIndexedNotNull null
                if (c.size < 2) null else TimedPoint((t * 1000).toLong(), GeoPoint(c[1], c[0]))
            }
        }

    private suspend fun loadVersions() {
        val v = runCatching { api.getActivityVersions(loadedId).body()?.versions }.getOrNull() ?: return
        _state.update { it.copy(versions = v) }
    }

    fun setTitle(v: String) = _state.update { it.copy(title = v) }
    fun setNotes(v: String) = _state.update { it.copy(notes = v) }
    fun setKind(v: String) = _state.update { it.copy(kind = v) }

    fun setWindow(startMs: Long, endMs: Long) = _state.update {
        val s = startMs.coerceIn(it.spanStartMs, it.spanEndMs)
        val e = endMs.coerceIn(it.spanStartMs, it.spanEndMs)
        if (e - s < MIN_WINDOW_MS) it else it.copy(startMs = s, endMs = e)
    }

    /** Move the start (or end) by [deltaMs], reaching past the slider if need be. */
    fun nudge(start: Boolean, deltaMs: Long) = _state.update {
        val s = if (start) it.startMs + deltaMs else it.startMs
        val e = if (start) it.endMs else it.endMs + deltaMs
        if (e - s < MIN_WINDOW_MS || e - s > MAX_WINDOW_MS) it
        else it.copy(startMs = s, endMs = e,
                     spanStartMs = minOf(it.spanStartMs, s), spanEndMs = maxOf(it.spanEndMs, e))
    }

    fun addCut() = _state.update {
        val mid = (it.startMs + it.endMs) / 2
        val half = maxOf(30_000L, (it.endMs - it.startMs) / 20)
        it.copy(cuts = it.cuts + ((mid - half) to (mid + half)))
    }

    fun setCut(i: Int, a: Long, b: Long) = _state.update {
        if (b - a < 1_000L) it else it.copy(cuts = it.cuts.mapIndexed { j, c -> if (j == i) a to b else c })
    }

    fun removeCut(i: Int) = _state.update { it.copy(cuts = it.cuts.filterIndexed { j, _ -> j != i }) }

    fun save(onDone: () -> Unit) {
        val st = _state.value
        val act = st.activity ?: return
        _state.update { it.copy(saving = true, error = null) }
        viewModelScope.launch {
            val req = ActivityUpdateRequest(
                title = st.title.trim(), notes = st.notes, kind = st.kind,
                start = msToIso(st.startMs), end = msToIso(st.endMs),
                cuts = st.cuts.filter { it.second > it.first }.map { ActivityRangeDto(msToIso(it.first), msToIso(it.second)) },
            )
            val resp = runCatching { api.updateActivity(act.id, req) }.getOrNull()
            if (resp?.isSuccessful == true) {
                ActivityEdits.bump()
                _state.update { it.copy(saving = false) }
                onDone()
            } else {
                val msg = resp?.errorBody()?.string()?.let { body ->
                    runCatching { com.google.gson.JsonParser.parseString(body).asJsonObject.get("error")?.asString }.getOrNull()
                }
                _state.update { it.copy(saving = false, error = msg ?: "Couldn't save. Check your connection and try again.") }
            }
        }
    }

    fun restore(v: ActivityVersionDto, onDone: () -> Unit) {
        val act = _state.value.activity ?: return
        _state.update { it.copy(saving = true, error = null) }
        viewModelScope.launch {
            val resp = runCatching { api.restoreActivityVersion(act.id, v.id) }.getOrNull()
            if (resp?.isSuccessful == true) {
                ActivityEdits.bump()
                _state.update { it.copy(saving = false) }
                onDone()
            } else _state.update { it.copy(saving = false, error = "Couldn't restore that version.") }
        }
    }

    private companion object {
        const val HOUR_MS = 3_600_000L
        const val MIN_WINDOW_MS = 10_000L
        const val MAX_WINDOW_MS = 48L * HOUR_MS
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ActivityEditScreen(id: Int, onBack: () -> Unit, viewModel: ActivityEditViewModel = hiltViewModel()) {
    val state by viewModel.state.collectAsState()
    val track by viewModel.track.collectAsState()
    LaunchedEffect(id) { viewModel.load(id) }
    val c = Atlas.colors
    val is24 = is24Hour()
    var restoreAsk by remember { mutableStateOf<ActivityVersionDto?>(null) }

    PushedScreen(title = "Edit activity", onBack = onBack) {
        Column(
            Modifier.fillMaxSize().verticalScroll(rememberScrollState()).imePadding()
                .padding(horizontal = 20.dp, vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            state.error?.let { ErrorNote(it, onRetry = if (state.activity == null) ({ viewModel.retryLoad(id) }) else null) }
            if (state.loading) {
                Skeleton(Modifier.fillMaxWidth().height(220.dp), SquircleShape(SquircleRadius.panel))
                return@Column
            }
            if (state.activity == null) return@Column

            // Kept part in colour, what the edit drops in grey.
            Box(Modifier.fillMaxWidth().height(220.dp).clip(SquircleShape(SquircleRadius.panel))) {
                if (track.isNotEmpty()) EditPreviewMap(track, state.startMs, state.endMs, state.cuts)
                else Box(Modifier.fillMaxSize().background(c.surfaceHigh), contentAlignment = Alignment.Center) {
                    Text("No track to preview", style = MaterialTheme.typography.bodyMedium, color = c.textMuted)
                }
            }

            AtlasField(state.title, viewModel::setTitle, Modifier.fillMaxWidth(), label = "Name",
                placeholder = KINDS.firstOrNull { it.slug == state.kind }?.label ?: "Activity")
            // Wraps rather than two fixed rows of three, which ran off the edge at large font sizes.
            androidx.compose.foundation.layout.FlowRow(
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
                modifier = Modifier.fillMaxWidth(),
            ) {
                KINDS.forEach { k -> AtlasChip(k.label, state.kind == k.slug, { viewModel.setKind(k.slug) }, icon = k.icon) }
            }
            AtlasField(state.notes, viewModel::setNotes, Modifier.fillMaxWidth(), label = "Notes",
                singleLine = false, minLines = 2)

            // ── Time ─────────────────────────────────────────────────────────
            Panel(Modifier.fillMaxWidth(), padding = PaddingValues(16.dp)) {
                val cutMs = state.cuts.sumOf { (a, b) -> (minOf(b, state.endMs) - maxOf(a, state.startMs)).coerceAtLeast(0L) }
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    Text("Time", style = MaterialTheme.typography.labelLarge, color = c.text)
                    Text(formatDuration(state.endMs - state.startMs - cutMs), style = MaterialTheme.typography.labelLarge, color = c.accent)
                }
                Spacer(Modifier.height(4.dp))
                val span = (state.spanEndMs - state.spanStartMs).coerceAtLeast(1L).toFloat()
                RangeSlider(
                    value = ((state.startMs - state.spanStartMs) / span)..((state.endMs - state.spanStartMs) / span),
                    onValueChange = { r ->
                        viewModel.setWindow(state.spanStartMs + (r.start * span).toLong(), state.spanStartMs + (r.endInclusive * span).toLong())
                    },
                    colors = SliderDefaults.colors(thumbColor = c.accent, activeTrackColor = c.accent, inactiveTrackColor = c.surfaceHighest),
                )
                TimeNudgeRow("Start", state.startMs, is24, { viewModel.nudge(true, it) })
                Spacer(Modifier.height(6.dp))
                TimeNudgeRow("End", state.endMs, is24, { viewModel.nudge(false, it) })
                Spacer(Modifier.height(8.dp))
                Text("Drag inside the recording to crop it. Go past it and your normal tracking points for that time are added. The recording itself is never changed.",
                    style = MaterialTheme.typography.bodySmall, color = c.textMuted)
            }

            // ── Cuts ─────────────────────────────────────────────────────────
            SectionTitle("Cut sections")
            state.cuts.forEachIndexed { i, (a, b) ->
                Panel(Modifier.fillMaxWidth(), padding = PaddingValues(start = 16.dp, end = 8.dp, top = 10.dp, bottom = 10.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("${clockTimeSeconds(a, is24)} – ${clockTimeSeconds(b, is24)}",
                            style = MaterialTheme.typography.labelLarge, color = c.text, modifier = Modifier.weight(1f))
                        IconAction(Icons.Rounded.Close, "Put this section back", { viewModel.removeCut(i) }, container = c.surfaceHigh)
                    }
                    val w = (state.endMs - state.startMs).coerceAtLeast(1L).toFloat()
                    RangeSlider(
                        value = ((a - state.startMs) / w).coerceIn(0f, 1f)..((b - state.startMs) / w).coerceIn(0f, 1f),
                        onValueChange = { r ->
                            viewModel.setCut(i, state.startMs + (r.start * w).toLong(), state.startMs + (r.endInclusive * w).toLong())
                        },
                        colors = SliderDefaults.colors(thumbColor = c.danger, activeTrackColor = c.danger, inactiveTrackColor = c.surfaceHighest),
                    )
                }
            }
            AtlasButton("Cut a section", viewModel::addCut, Modifier.fillMaxWidth(), kind = ButtonKind.Secondary, icon = Icons.Rounded.ContentCut)

            AtlasButton("Save", { viewModel.save(onBack) }, Modifier.fillMaxWidth(), loading = state.saving)

            // ── Versions ─────────────────────────────────────────────────────
            if (state.versions.isNotEmpty()) {
                SectionTitle("Earlier versions")
                state.versions.forEach { v ->
                    Panel(Modifier.fillMaxWidth(), padding = PaddingValues(start = 16.dp, end = 10.dp, top = 10.dp, bottom = 10.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Column(Modifier.weight(1f)) {
                                val what = listOfNotNull(
                                    v.title.ifBlank { KINDS.firstOrNull { it.slug == v.kind }?.label ?: "Activity" },
                                    v.distanceKm?.let { String.format(Locale.US, "%.2f %s", Units.dist(it), Units.distUnit) },
                                    v.elapsedSeconds?.takeIf { it > 0 }?.let { formatDuration(it * 1000L) },
                                ).joinToString(" · ")
                                Text(what, style = MaterialTheme.typography.labelLarge, color = c.text, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text("v${v.number} · saved " + (isoToMs(v.createdAt)?.let { whenLabel(it, null, is24) } ?: v.createdAt) +
                                        if (v.reason == "restore") " before a restore" else "",
                                    style = MaterialTheme.typography.labelSmall, color = c.textMuted)
                            }
                            Spacer(Modifier.width(8.dp))
                            AtlasButton("Restore", { restoreAsk = v }, kind = ButtonKind.Secondary, compact = true, icon = Icons.Rounded.History)
                        }
                    }
                }
            }
            Spacer(Modifier.height(24.dp).navigationBarsPadding())
        }
    }

    restoreAsk?.let { v ->
        AtlasDialog(
            title = "Restore version ${v.number}?",
            onDismiss = { restoreAsk = null },
            confirmText = "Restore",
            onConfirm = { restoreAsk = null; viewModel.restore(v, onBack) },
            icon = Icons.Rounded.History,
            body = { Text("What you have now is kept as a version too, so this can be undone.") },
        )
    }
}

@Composable
private fun TimeNudgeRow(label: String, ms: Long, is24: Boolean, onNudge: (Long) -> Unit) {
    val c = Atlas.colors
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(label, style = MaterialTheme.typography.labelMedium, color = c.textMuted, maxLines = 1,
            modifier = Modifier.widthIn(min = 40.dp))
        Text(clockTimeSeconds(ms, is24), style = MaterialTheme.typography.labelLarge, color = c.text, maxLines = 1,
            softWrap = false, overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
        AtlasButton("−1m", { onNudge(-60_000L) }, kind = ButtonKind.Secondary, compact = true)
        AtlasButton("+1m", { onNudge(60_000L) }, kind = ButtonKind.Secondary, compact = true)
    }
}

@Composable
private fun EditPreviewMap(track: List<List<TimedPoint>>, startMs: Long, endMs: Long, cuts: List<Pair<Long, Long>>) {
    val mapView = rememberAtlasMapView(interactive = true)
    val keep = Atlas.colors.accent
    val drop = Atlas.colors.textFaint
    var fitted by remember { mutableStateOf(false) }
    LaunchedEffect(track, startMs, endMs, cuts) {
        fun out(t: Long) = t < startMs || t > endMs || cuts.any { (a, b) -> t in a..b }
        mapView.overlays.clear()
        // Runs of kept / dropped points, each drawn as its own line.
        val kept = ArrayList<List<GeoPoint>>()
        val dropped = ArrayList<List<GeoPoint>>()
        track.forEach { seg ->
            var run = ArrayList<GeoPoint>()
            var runOut: Boolean? = null
            seg.forEach { tp ->
                val o = out(tp.t)
                if (runOut != null && o != runOut) {
                    run += tp.p
                    (if (runOut == true) dropped else kept) += run
                    run = arrayListOf(tp.p)
                } else run += tp.p
                runOut = o
            }
            if (run.size >= 2) (if (runOut == true) dropped else kept) += run
        }
        dropped.forEach { mapView.addGlowLine(it, drop, width = 6f) }
        kept.forEach { mapView.addGlowLine(it, keep, width = 8f) }
        if (!fitted) { mapView.fitTo(track.flatten().map { it.p }); fitted = true }
        mapView.invalidate()
    }
    MapViewHost(mapView, Modifier.fillMaxSize())
}
