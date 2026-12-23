package com.roamly.ui.record

import com.roamly.ui.kit.RefreshBox
import com.roamly.ui.kit.Units
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectHorizontalDragGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.DeleteOutline
import androidx.compose.material.icons.rounded.Edit
import androidx.compose.material.icons.rounded.Share
import androidx.compose.material.icons.rounded.Remove
import androidx.compose.material.icons.rounded.Add
import androidx.compose.material3.MaterialTheme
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
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.draw.clip
import androidx.compose.ui.unit.dp
import com.roamly.ui.kit.Feel
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.material.icons.rounded.CenterFocusStrong
import androidx.compose.material.icons.rounded.OpenInFull
import androidx.compose.material.icons.rounded.Close
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.api.ActivityDto
import com.roamly.data.api.RoamlyApi
import com.roamly.ui.kit.AtlasDialog
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.kit.IconAction
import com.roamly.ui.kit.MapViewHost
import com.roamly.ui.kit.Panel
import com.roamly.ui.kit.PushedScreen
import com.roamly.ui.kit.Skeleton
import com.roamly.ui.kit.StatBlock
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
import javax.inject.Inject
import com.roamly.ui.kit.rememberSkeletonHandoff
import com.roamly.ui.kit.skeletonHandoff

data class ActivityDetailState(
    val activity: ActivityDto? = null,
    val segments: List<List<GeoPoint>> = emptyList(),
    /** Chart series, flattened across segments: elapsed seconds from the start, km/h, metres. */
    val chartTimes: List<Double> = emptyList(),
    val chartSpeeds: List<Double?> = emptyList(),
    val chartElev: List<Double?> = emptyList(),
    val loading: Boolean = true,
    val error: String? = null,
    /** Showing the phone's own figures for a save the server has not scored yet. */
    val pending: Boolean = false,
    /** That save stopped (see [com.roamly.data.activity.PendingActivity.failed]): why, for the Retry note. */
    val saveError: String? = null,
    /** Stopped checking for the server's copy; pull to refresh looks again. */
    val pendingStalled: Boolean = false,
)

/** Bumped when an activity is edited or restored, so open screens reload it. */
object ActivityEdits {
    private val _version = MutableStateFlow(0)
    val version: StateFlow<Int> = _version.asStateFlow()
    fun bump() { _version.update { it + 1 }; RecordViewModel.clearRecentCache() }
}

@HiltViewModel
class ActivityDetailViewModel @Inject constructor(
    private val api: RoamlyApi,
    private val disk: com.roamly.data.cache.DiskCache,
    private val pendingStore: com.roamly.data.activity.PendingActivityStore,
) : ViewModel() {
    private val _state = MutableStateFlow(ActivityDetailState())
    val state: StateFlow<ActivityDetailState> = _state.asStateFlow()
    private var loadedId = -1
    private var pendingClient: String? = null
    private var pendingJob: kotlinx.coroutines.Job? = null

    /** The server id once known — for a pending save, once the envelope has landed. */
    val serverId: Int get() = loadedId

    /**
     * Open a just-saved activity by its client id: paint the phone's snapshot at
     * once, then wait for the server's copy and switch to it when it is scored.
     */
    fun loadPending(clientId: String) {
        if (pendingClient == clientId && pendingJob?.isActive == true) return
        pendingClient = clientId
        pendingJob?.cancel()
        pendingJob = viewModelScope.launch {
            // Every 3 s for about five minutes: long enough for a normal save to be
            // scored, short of polling forever behind a save that is waiting for a
            // connection. Pull to refresh starts another round.
            for (round in 0 until PENDING_POLL_LIMIT) {
                val p = pendingStore.get(clientId)
                if (p != null && (_state.value.activity == null || _state.value.pending)) _state.value = fromPending(p)
                // A failed save waits for Retry; there is nothing to poll for.
                if (p?.failed == true) return@launch
                // The worker records the id when the envelope is accepted; failing
                // that (an older save, a cleared cache) look for it in the list.
                val sid = p?.serverId ?: if (round % 3 == 0) runCatching {
                    api.getActivities(limit = 20).body()?.activities?.firstOrNull { it.clientId == clientId }?.id
                }.getOrNull() else null
                if (sid != null) {
                    val act = runCatching { api.getActivity(sid).body()?.activity }.getOrNull()
                    if (act?.computedAt != null) {
                        pendingStore.remove(clientId)
                        loadedId = -1
                        load(sid)
                        return@launch
                    }
                }
                kotlinx.coroutines.delay(3_000L)
            }
            _state.update { it.copy(pendingStalled = true) }
        }
    }

    /** Queue a stopped save again; the screen goes back to "Saving". */
    fun retrySave(context: android.content.Context) {
        val clientId = pendingClient ?: return
        viewModelScope.launch {
            val p = pendingStore.get(clientId) ?: return@launch
            com.roamly.tracking.ActivityCoordinator.retrySave(context, pendingStore, p)
            loadPending(clientId)
        }
    }

    /** Give up on a stopped save: the recorded track is deleted from the phone. */
    fun discardSave(context: android.content.Context, onDone: () -> Unit) {
        val clientId = pendingClient ?: return
        pendingJob?.cancel()
        viewModelScope.launch {
            com.roamly.tracking.ActivityCoordinator.discardSave(context, pendingStore, clientId)
            onDone()
        }
    }

    private fun fromPending(p: com.roamly.data.activity.PendingActivity): ActivityDetailState {
        val km = p.distanceM / 1000.0
        val movingS = (p.movingMs / 1000L).toInt()
        return ActivityDetailState(
            activity = ActivityDto(
                clientId = p.clientId, kind = p.kind,
                start = msToIso(p.startMs), end = msToIso(p.endMs),
                elapsedSeconds = (p.activeMs / 1000L).toInt(), movingSeconds = movingS,
                distanceKm = km, avgSpeedKmh = if (movingS > 0) km / (movingS / 3600.0) else 0.0,
                maxSpeedKmh = p.maxSpeedMps * 3.6,
            ),
            segments = p.segments.map { seg -> seg.map { GeoPoint(it[0], it[1]) } }.filter { it.size >= 2 },
            loading = false,
            pending = true,
            saveError = if (p.failed) p.error ?: "The upload stopped." else null,
        )
    }

    fun load(id: Int, force: Boolean = false) {
        if (loadedId == id && !force) return
        if (loadedId != -1 || _state.value.activity != null) { /* refresh: keep what is shown */ } else _state.value = ActivityDetailState()
        loadedId = id
        viewModelScope.launch {
            // Last-seen copy first, then refresh. After an edit ([force]) the copy is
            // the old version, so it is not painted; the fresh one overwrites it.
            val cAct = if (force) null else disk.read<ActivityDto>("activity_$id", ActivityDto::class.java)
            val cTrack = if (force) null else disk.read<com.roamly.data.api.ActivityTrackResponse>("activity_track_$id", com.roamly.data.api.ActivityTrackResponse::class.java)
            if (cAct != null || cTrack != null) _state.value = build(cAct, cTrack, loading = false)
            val act = runCatching { api.getActivity(id).body()?.activity }.getOrNull()
            if (act != null) disk.write("activity_$id", act)
            if (cTrack == null) _state.update { it.copy(activity = act ?: it.activity, loading = act == null && it.segments.isEmpty()) }
            val fresh = runCatching { api.getActivityTrack(id).body() }.getOrNull()
            if (fresh != null) disk.write("activity_track_$id", fresh)
            val track = fresh ?: cTrack
            _state.value = build(act ?: cAct, track, loading = false)
        }
    }

    private fun build(act: ActivityDto?, track: com.roamly.data.api.ActivityTrackResponse?, loading: Boolean): ActivityDetailState {
        val segs = track?.segments.orEmpty().map { seg ->
            // The server sends GeoJSON order, [lon, lat].
            seg.filter { it.size >= 2 }.map { GeoPoint(it[1], it[0]) }
        }.filter { it.size >= 2 }
        val ch = track?.chart
        // One value per time, across segments; drop any sample missing its time.
        val ts = ch?.times.orEmpty().flatten()
        val sp = ch?.speeds.orEmpty().flatten()
        val el = ch?.elevations.orEmpty().flatten()
        val usable = ts.isNotEmpty() && sp.size == ts.size
        val keep = if (usable) ts.indices.filter { ts[it] != null } else emptyList()
        val t0 = keep.firstOrNull()?.let { ts[it] } ?: 0.0
        return ActivityDetailState(
            activity = act,
            segments = segs,
            chartTimes = keep.map { (ts[it] ?: 0.0) - t0 },
            chartSpeeds = keep.map { sp[it] },
            chartElev = if (el.size == ts.size) keep.map { el[it] } else emptyList(),
            loading = loading,
            error = if (act == null && segs.isEmpty()) "Couldn't load this activity." else null,
        )
    }

    /** Photos were added, captioned or removed: show it, and keep it for the next open. */
    fun changePhotos(id: Int, change: (List<com.roamly.data.api.ActivityPhotoDto>) -> List<com.roamly.data.api.ActivityPhotoDto>) {
        val act = _state.value.activity?.takeIf { it.id == id } ?: return
        val next = act.copy(photos = change(act.photos))
        _state.update { it.copy(activity = next) }
        viewModelScope.launch { disk.write("activity_$id", next) }
    }

    /** Pull-to-refresh: fetch again, keeping what is on screen meanwhile. */
    fun reload(id: Int) {
        if (pendingJob?.isActive == true) return
        // A pending save the poll gave up on: look again rather than doing nothing.
        if (loadedId <= 0) { pendingClient?.let { _state.update { s -> s.copy(pendingStalled = false) }; loadPending(it) }; return }
        val target = if (loadedId > 0) loadedId else id
        if (target <= 0) return
        if (_state.value.activity == null && _state.value.segments.isEmpty()) _state.value = ActivityDetailState()
        load(target, force = true)
    }

    fun delete(onDone: () -> Unit) {
        val id = loadedId
        viewModelScope.launch {
            // 404 means it is already gone, which is what was asked for.
            val ok = runCatching { api.deleteActivity(id) }.getOrNull()?.let { it.isSuccessful || it.code() == 404 } == true
            if (!ok) {
                _state.update { it.copy(error = "Couldn't delete this activity. Check your connection and try again.") }
                return@launch
            }
            RecordViewModel.clearRecentCache()
            onDone()
        }
    }
}

private const val PENDING_POLL_LIMIT = 100

@Composable
fun ActivityDetailScreen(
    id: Int,
    onBack: () -> Unit,
    onEdit: (Int) -> Unit = {},
    /** Set when opened straight after Stop: the save the server has not scored yet. */
    clientId: String? = null,
    viewModel: ActivityDetailViewModel = hiltViewModel(),
) {
    val state by viewModel.state.collectAsState()
    LaunchedEffect(id, clientId) { if (clientId != null) viewModel.loadPending(clientId) else viewModel.load(id) }
    // Back from the editor (or a restore): show the new figures.
    val edits by ActivityEdits.version.collectAsState()
    var seenEdits by remember { mutableStateOf(edits) }
    LaunchedEffect(edits) { if (edits != seenEdits) { seenEdits = edits; viewModel.reload(id) } }
    var confirmDelete by remember { mutableStateOf(false) }
    var sharing by remember { mutableStateOf(false) }
    val c = Atlas.colors
    val act = state.activity
    val kind = KINDS.firstOrNull { it.slug == act?.kind }?.label ?: "Activity"
    val is24 = is24Hour()
    val canEdit = act != null && !state.pending && act.id > 0 && act.computedAt != null

    PushedScreen(
        title = act?.title?.ifBlank { null } ?: kind,
        subtitle = act?.let { a -> isoToMs(a.start)?.let { whenLabel(it, isoToMs(a.end), is24) } ?: shortDate(a.start) },
        onBack = onBack,
        actions = {
            if (canEdit) IconAction(Icons.Rounded.Share, "Share", { sharing = true }, container = c.surfaceHigh)
            if (canEdit) IconAction(Icons.Rounded.Edit, "Edit", { onEdit(act!!.id) }, container = c.surfaceHigh)
            if (act != null && !state.pending) IconAction(Icons.Rounded.DeleteOutline, "Delete", { confirmDelete = true }, container = c.surfaceHigh)
        },
    ) {
        RefreshBox(onRefresh = {viewModel.reload(id)}, modifier = Modifier.fillMaxSize()) {
Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
            state.error?.let { ErrorNote(it) }
            val handoff = rememberSkeletonHandoff(state.segments.isEmpty() && state.loading)
            Box(Modifier.fillMaxWidth().height(300.dp).clip(SquircleShape(SquircleRadius.panel))) {
                when {
                    state.segments.isNotEmpty() -> Box(Modifier.fillMaxSize().skeletonHandoff(handoff)) {
                        ActivityMap(state.segments, act?.title?.ifBlank { null } ?: kind)
                    }
                    state.loading -> Skeleton(Modifier.fillMaxSize(), SquircleShape(SquircleRadius.panel))
                    else -> Box(Modifier.fillMaxSize().background(c.surfaceHigh), contentAlignment = Alignment.Center) {
                        Text("No track to show", style = MaterialTheme.typography.bodyMedium, color = c.textMuted)
                    }
                }
            }
            if (state.pending && state.saveError != null) {
                val context = androidx.compose.ui.platform.LocalContext.current
                var confirmDiscard by remember { mutableStateOf(false) }
                Panel(Modifier.fillMaxWidth(), padding = PaddingValues(horizontal = 16.dp, vertical = 12.dp)) {
                    Text("Not saved", style = MaterialTheme.typography.titleSmall, color = c.danger)
                    Text("${state.saveError} The recorded track is safe on this phone.",
                        style = MaterialTheme.typography.bodySmall, color = c.textMuted)
                    Spacer(Modifier.height(10.dp))
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        com.roamly.ui.kit.AtlasButton("Retry", { viewModel.retrySave(context) }, compact = true)
                        com.roamly.ui.kit.AtlasButton("Discard", { confirmDiscard = true }, kind = com.roamly.ui.kit.ButtonKind.Ghost, compact = true)
                    }
                }
                if (confirmDiscard) AtlasDialog(
                    title = "Discard this recording?",
                    onDismiss = { confirmDiscard = false },
                    confirmText = "Discard",
                    onConfirm = { confirmDiscard = false; viewModel.discardSave(context, onBack) },
                    destructive = true,
                    body = { Text("Its recorded track is deleted from this phone and can't be uploaded later.") },
                )
            } else if (state.pending) {
                Panel(Modifier.fillMaxWidth(), padding = PaddingValues(horizontal = 16.dp, vertical = 12.dp)) {
                    Text(
                        if (state.pendingStalled) "Still uploading. It may be waiting for a connection; pull down to check again."
                        else "Saving. These are the phone's figures; the cleaned-up ones replace them as soon as the upload is processed.",
                        style = MaterialTheme.typography.bodySmall, color = c.textMuted)
                }
            }
            if (act != null) {
                Panel(Modifier.fillMaxWidth(), padding = PaddingValues(20.dp)) {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceAround) {
                        StatBlock(String.format("%.2f", Units.dist(act.distanceKm ?: 0.0)), "distance", unit = Units.distUnit, color = c.accent)
                        StatBlock(formatDuration((act.movingSeconds ?: act.elapsedSeconds) * 1000L), "moving")
                    }
                    Spacer(Modifier.height(16.dp))
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceAround) {
                        StatBlock(String.format("%.1f", Units.speed(act.avgSpeedKmh ?: 0.0)), "avg ${Units.speedUnit}", small = true)
                        StatBlock(String.format("%.1f", Units.speed(act.maxSpeedKmh ?: 0.0)), "max ${Units.speedUnit}", small = true)
                        if (!state.pending) StatBlock(String.format("%.0f", Units.elev(act.elevationGainM ?: 0.0)), "climb ${Units.elevUnit}", small = true)
                    }
                }
                if (!state.pending) Panel(Modifier.fillMaxWidth(), padding = PaddingValues(horizontal = 20.dp, vertical = 14.dp)) {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceAround) {
                        StatBlock(formatDuration(act.elapsedSeconds * 1000L), "elapsed", small = true)
                        StatBlock(String.format("%.0f", Units.elev(act.elevationLossM ?: 0.0)), "descent ${Units.elevUnit}", small = true)
                        StatBlock("%,d".format(act.pointCount), "points", small = true)
                    }
                }
                if (act.notes.isNotBlank()) {
                    Panel(Modifier.fillMaxWidth()) { Text(act.notes, style = MaterialTheme.typography.bodyMedium, color = c.text) }
                }
                if (canEdit) ActivityPhotosSection(act.id, act.photos, { viewModel.changePhotos(act.id, it) })
                if (state.chartSpeeds.count { it != null } > 1) {
                    ChartPanel("Speed", state.chartTimes, state.chartSpeeds.map { v -> v?.let { Units.speed(it) } }, Units.speedUnit, c.accent, floorZero = true)
                }
                if (state.chartElev.count { it != null } > 1) {
                    ChartPanel("Elevation", state.chartTimes, state.chartElev.map { v -> v?.let { Units.elev(it) } }, Units.elevUnit, c.lime, floorZero = false)
                }
            }
            Spacer(Modifier.height(24.dp))
        }
}
    }

    if (sharing && act != null) ActivityShareSheet(act.id, onClose = { sharing = false })

    if (confirmDelete) {
        AtlasDialog(
            title = "Delete this activity?",
            onDismiss = { confirmDelete = false },
            confirmText = "Delete",
            onConfirm = { confirmDelete = false; viewModel.delete(onBack) },
            destructive = true,
            icon = Icons.Rounded.DeleteOutline,
            body = { Text("It is removed from your activity log.") },
        )
    }
}

@Composable
private fun ActivityMap(segments: List<List<GeoPoint>>, title: String) {
    val mapView = rememberAtlasMapView(interactive = true)
    val color = Atlas.colors.accent
    var full by remember { mutableStateOf(false) }
    LaunchedEffect(segments, color) {
        mapView.overlays.clear()
        segments.forEach { mapView.addGlowLine(it, color, width = 8f) }
        mapView.fitTo(segments.flatten())
    }
    Box(Modifier.fillMaxSize()) {
        MapViewHost(mapView, Modifier.fillMaxSize())
        IconAction(Icons.Rounded.OpenInFull, "Full screen", { full = true }, Modifier.align(Alignment.TopEnd).padding(10.dp),
            container = Atlas.colors.glass, iconSize = 18.dp)
        Column(Modifier.align(Alignment.BottomEnd).padding(10.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            IconAction(Icons.Rounded.Add, "Zoom in", { mapView.controller.zoomIn() }, container = Atlas.colors.glass)
            IconAction(Icons.Rounded.Remove, "Zoom out", { mapView.controller.zoomOut() }, container = Atlas.colors.glass)
        }
    }
    if (full) {
        Dialog(
            onDismissRequest = { full = false },
            properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false),
        ) { ActivityFullMap(segments, title, onClose = { full = false }) }
    }
}

/**
 * The track filling the screen, panned and pinched freely like the main map.
 * It has its own MapView: [MapViewHost] moves a view between parents, so
 * sharing the inline one would leave the page's map blank after closing this.
 */
@Composable
private fun ActivityFullMap(segments: List<List<GeoPoint>>, title: String, onClose: () -> Unit) {
    val c = Atlas.colors
    val mapView = rememberAtlasMapView(interactive = true)
    LaunchedEffect(segments, c.accent) {
        mapView.overlays.clear()
        segments.forEach { mapView.addGlowLine(it, c.accent, width = 8f) }
        mapView.fitTo(segments.flatten(), 96)
    }
    Box(Modifier.fillMaxSize().background(c.bg)) {
        MapViewHost(mapView, Modifier.fillMaxSize())
        Row(Modifier.fillMaxWidth().statusBarsPadding().padding(12.dp), verticalAlignment = Alignment.CenterVertically) {
            IconAction(Icons.Rounded.Close, "Close", onClose, container = c.glass, bordered = true)
            Spacer(Modifier.width(10.dp))
            Text(title, style = MaterialTheme.typography.titleMedium, color = c.text, maxLines = 1, overflow = TextOverflow.Ellipsis,
                modifier = Modifier.clip(SquircleShape(50)).background(c.glass).padding(horizontal = 14.dp, vertical = 9.dp))
        }
        Column(Modifier.align(Alignment.BottomEnd).navigationBarsPadding().padding(end = 12.dp, bottom = 24.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            IconAction(Icons.Rounded.CenterFocusStrong, "Fit the track", { mapView.fitTo(segments.flatten(), 96) }, container = c.glass, bordered = true, feel = Feel.Tick)
            IconAction(Icons.Rounded.Add, "Zoom in", { mapView.controller.zoomIn() }, container = c.glass, bordered = true, feel = Feel.Tick)
            IconAction(Icons.Rounded.Remove, "Zoom out", { mapView.controller.zoomOut() }, container = c.glass, bordered = true, feel = Feel.Tick)
        }
    }
}

/** A value-over-time chart you can drag a finger along to read each moment. */
@Composable
private fun ChartPanel(title: String, times: List<Double>, values: List<Double?>, unit: String, color: androidx.compose.ui.graphics.Color, floorZero: Boolean) {
    val c = Atlas.colors
    var sel by remember(values) { mutableStateOf(-1) }
    val present = remember(values) { values.filterNotNull() }
    val lo = if (floorZero) 0.0 else (present.minOrNull() ?: 0.0)
    val hi = (present.maxOrNull() ?: 1.0).coerceAtLeast(lo + 1e-6)
    val total = (times.lastOrNull() ?: 0.0).coerceAtLeast(1.0)
    Panel(Modifier.fillMaxWidth(), padding = PaddingValues(start = 16.dp, end = 16.dp, top = 14.dp, bottom = 12.dp)) {
        val v = values.getOrNull(sel)
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text(title, style = MaterialTheme.typography.labelLarge, color = c.text)
            Text(
                if (v != null) String.format("%.1f %s · %s", v, unit, formatDuration((times[sel] * 1000).toLong()))
                else String.format("up to %.0f %s · drag to read", hi, unit),
                style = MaterialTheme.typography.labelMedium, color = if (v != null) c.accent else c.textMuted,
            )
        }
        Spacer(Modifier.height(10.dp))
        androidx.compose.foundation.Canvas(
            Modifier.fillMaxWidth().height(120.dp)
                .pointerInput(values) {
                    fun at(x: Float): Int {
                        val t = (x / size.width).coerceIn(0f, 1f) * total
                        val i = times.binarySearch(t)
                        return (if (i >= 0) i else -i - 1).coerceIn(0, times.lastIndex)
                    }
                    detectHorizontalDragGestures(
                        onDragStart = { o -> sel = at(o.x) },
                        onDragEnd = { sel = -1 }, onDragCancel = { sel = -1 },
                        onHorizontalDrag = { ch, _ -> sel = at(ch.position.x) },
                    )
                },
        ) {
            val n = values.size
            if (n < 2) return@Canvas
            fun x(i: Int) = (times[i] / total).toFloat() * size.width
            fun y(v: Double) = size.height - ((v - lo) / (hi - lo)).toFloat() * (size.height - 4.dp.toPx()) - 2.dp.toPx()
            val line = androidx.compose.ui.graphics.Path()
            val area = androidx.compose.ui.graphics.Path()
            var started = false
            var lastX = 0f
            for (i in 0 until n) {
                val vi = values[i] ?: continue
                val px = x(i); val py = y(vi)
                if (!started) { line.moveTo(px, py); area.moveTo(px, size.height); area.lineTo(px, py); started = true }
                else { line.lineTo(px, py); area.lineTo(px, py) }
                lastX = px
            }
            area.lineTo(lastX, size.height); area.close()
            drawLine(c.line, Offset(0f, size.height), Offset(size.width, size.height), 1f)
            drawPath(area, color.copy(alpha = 0.16f))
            drawPath(line, color, style = androidx.compose.ui.graphics.drawscope.Stroke(width = 2.dp.toPx(), cap = androidx.compose.ui.graphics.StrokeCap.Round, join = androidx.compose.ui.graphics.StrokeJoin.Round))
            val sv = values.getOrNull(sel)
            if (sv != null) {
                val sx = x(sel)
                drawLine(c.textMuted, Offset(sx, 0f), Offset(sx, size.height), 1.dp.toPx())
                drawCircle(color, 5.dp.toPx(), Offset(sx, y(sv)))
            }
        }
    }
}
