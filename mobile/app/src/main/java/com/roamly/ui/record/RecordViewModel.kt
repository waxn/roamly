package com.roamly.ui.record

import android.content.Context
import android.location.Location
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.activity.PendingActivity
import com.roamly.data.activity.PendingActivityStore
import com.roamly.data.api.ActivityDto
import com.roamly.data.api.RoamlyApi
import com.roamly.data.prefs.ActivitySession
import com.roamly.data.prefs.UserPreferences
import com.roamly.data.prefs.encodePauses
import com.roamly.tracking.ActivityCoordinator
import com.roamly.tracking.ActivitySport
import com.roamly.tracking.KalmanFilter2D
import com.roamly.tracking.TrackingDatabase
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.conflate
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import javax.inject.Inject

/** One point of the live track, in draw order. */
data class TrackPoint(val lat: Double, val lng: Double)

data class RecordUiState(
    val session: ActivitySession? = null,
    val elapsedMs: Long = 0L,
    val distanceM: Double = 0.0,
    val currentSpeedMps: Float? = null,
    val maxSpeedMps: Float = 0f,
    val movingMs: Long = 0L,
    val pointCount: Int = 0,
    /** Accuracy of the newest fix, or null before the first one lands. */
    val gpsAccuracyM: Float? = null,
    /** The live line, one list per stretch: a pause (or any minute-long gap) starts a new one. */
    val segments: List<List<TrackPoint>> = emptyList(),
    val recent: List<ActivityDto> = emptyList(),
    /** Finished recordings the server has not scored yet, newest first. Shown at
     *  the top of the list straight away, from the phone's own figures. */
    val pending: List<PendingActivity> = emptyList(),
    val loadingRecent: Boolean = false,
    val error: String? = null,
    val saving: Boolean = false,
) {
    val recording: Boolean get() = session != null
    val paused: Boolean get() = session?.paused == true
    val pointTotal: Int get() = segments.sumOf { it.size }
    /** Distance over *moving* time, matching how the server reports average speed. */
    val avgSpeedMps: Float
        get() = if (movingMs > 0) (distanceM / (movingMs / 1000.0)).toFloat() else 0f
}

/**
 * Live figures for an in-progress recording, folded from the recorder's private
 * buffer ([com.roamly.tracking.ActivityPoint]).
 *
 * The service and this ViewModel share the `@Singleton TrackingDatabase` in one
 * process, so Room emits the recorder's writes here directly. The count flow is
 * only a *trigger*; a cursored tail read keeps each update O(new points).
 *
 * Every fix goes through a forward [KalmanFilter2D], so the line drawn while you
 * ride and the distance shown follow the smoothed path rather than the raw
 * zig-zag. Distance and moving time only accrue while moving (Doppler speed over
 * the sport's pause threshold), so standing at a junction adds nothing.
 *
 * These numbers are provisional. The server re-smooths the uploaded track forwards
 * *and* backwards (which a live view can't — it has no future fixes) and its
 * figures are the ones kept.
 */
@HiltViewModel
class RecordViewModel @Inject constructor(
    @ApplicationContext private val context: Context,
    private val prefs: UserPreferences,
    private val db: TrackingDatabase,
    private val api: RoamlyApi,
    private val pendingStore: PendingActivityStore,
) : ViewModel() {

    private val _state = MutableStateFlow(RecordUiState())
    val state: StateFlow<RecordUiState> = _state.asStateFlow()

    private var pointsJob: Job? = null
    private var tickJob: Job? = null
    private var pollJob: Job? = null
    private var polledFor: Set<String> = emptySet()
    private var watchingId: String? = null

    // Fold state for the live accumulation.
    private var cursorId = 0L
    private var kalman = KalmanFilter2D(ActivitySport.OTHER.processNoise)
    private var sport = ActivitySport.OTHER
    private var lastEst: KalmanFilter2D.Estimate? = null
    private var lastTs = 0L
    private var lastDrawn: TrackPoint? = null
    private val recentSpeeds = ArrayDeque<Float>()

    init {
        viewModelScope.launch {
            // Survives a process kill: a recording in progress is re-adopted on
            // launch rather than being lost with the UI that started it.
            prefs.activitySession.collectLatest { session ->
                _state.update { it.copy(session = session) }
                if (session == null) { stopWatching(); watchingId = null }
                // A pause or resume is the same recording: keep the fold (and the
                // line drawn so far), only the clock changes.
                else if (session.id != watchingId) { watchingId = session.id; startWatching(session) }
            }
        }
        viewModelScope.launch {
            pendingStore.items.collect { items ->
                _state.update { it.copy(pending = items) }
                // While a save is in flight, check back until the server has it —
                // for a while. A save waiting on a connection can take hours, and
                // the list refreshes on every visit anyway; a failed one waits for
                // the user, so it is not polled at all.
                val inFlight = items.filter { !it.failed }.map { it.clientId }.toSet()
                if (inFlight.isEmpty()) { pollJob?.cancel(); pollJob = null; polledFor = emptySet() }
                else if (inFlight != polledFor || pollJob?.isActive != true) {
                    polledFor = inFlight
                    pollJob?.cancel()
                    pollJob = viewModelScope.launch {
                        repeat(POLL_LIMIT) {
                            kotlinx.coroutines.delay(POLL_MS)
                            loadRecent()
                        }
                    }
                }
            }
        }
        loadRecent()
    }

    private fun resetFold(session: ActivitySession) {
        cursorId = 0L
        sport = ActivitySport.of(session.kind)
        kalman = KalmanFilter2D(sport.processNoise)
        lastEst = null
        lastTs = 0L
        lastDrawn = null
        recentSpeeds.clear()
    }

    private fun startWatching(session: ActivitySession) {
        pointsJob?.cancel()
        tickJob?.cancel()
        resetFold(session)
        _state.update {
            it.copy(distanceM = 0.0, maxSpeedMps = 0f, movingMs = 0L, gpsAccuracyM = null,
                    pointCount = 0, segments = emptyList(), currentSpeedMps = null)
        }

        pointsJob = viewModelScope.launch {
            db.activityPointDao().countFlow(session.id)
                // conflate + collect, deliberately not collectLatest: conflate drops
                // intermediate *emissions* under load, which is what we want, whereas
                // collectLatest would cancel drainTail mid-loop — and it advances the
                // cursor as it goes, so a cancelled fold would lose those points'
                // distance permanently rather than re-reading them next tick.
                .conflate()
                .collect { drainTail(session) }
        }
        // The clock has to run even when no fix lands, or a stationary minute at a
        // junction looks like the recording froze.
        // Recorded time only: it stands still while paused.
        tickJob = viewModelScope.launch {
            while (isActive) {
                _state.update { it.copy(elapsedMs = it.session?.activeMs() ?: 0L) }
                kotlinx.coroutines.delay(1_000L)
            }
        }
    }

    private fun stopWatching() {
        pointsJob?.cancel(); pointsJob = null
        tickJob?.cancel(); tickJob = null
    }

    private suspend fun drainTail(session: ActivitySession) {
        val rows = db.activityPointDao().after(session.id, cursorId)
        if (rows.isEmpty()) return

        var distance = _state.value.distanceM
        var maxSpeed = _state.value.maxSpeedMps
        var moving = _state.value.movingMs
        // New line pieces this round. A pause (or a minute-long signal gap) starts a
        // new stretch, so the map never draws a chord across it.
        val pieces = mutableListOf(mutableListOf<TrackPoint>())
        var firstIsNew = false
        var latest: Float? = _state.value.currentSpeedMps
        var acc: Float? = _state.value.gpsAccuracyM

        // Read live, not from the [session] captured at start: its pause list is stale.
        val pauses = _state.value.session?.pauses.orEmpty()
        for (p in rows) {
            cursorId = maxOf(cursorId, p.id)
            // A pause between the last fix and this one — however short — is a
            // break: no chord on the map and no distance across it.
            val pausedBetween = lastTs != 0L && pauses.any { it.startMs < p.t && it.endMs > lastTs }
            if (lastTs != 0L && (pausedBetween || p.t - lastTs > MAX_MOVING_GAP_MS)) {
                kalman = KalmanFilter2D(sport.processNoise)
                lastEst = null
                lastDrawn = null
                recentSpeeds.clear()
                if (pieces.size == 1 && pieces[0].isEmpty()) firstIsNew = true
                else if (pieces.last().isNotEmpty()) pieces += mutableListOf<TrackPoint>()
            }
            val est = kalman.update(p.t, p.lat, p.lon, p.acc)
            // Doppler is the honest "am I moving" signal: it stays ~0 standing still
            // even while the position wanders. Without it (rare at HIGH), fall back
            // to the filter's own velocity.
            val speed = p.spd ?: est.speedMps.toFloat()
            val prev = lastEst
            val dt = p.t - lastTs
            if (prev != null && dt in 1..MAX_MOVING_GAP_MS && speed.toDouble() >= sport.movingMps) {
                val out = FloatArray(1)
                Location.distanceBetween(prev.lat, prev.lon, est.lat, est.lon, out)
                distance += out[0]
                moving += dt
            }
            lastEst = est
            lastTs = p.t
            acc = p.acc

            // Max speed off a short rolling median, so one bad Doppler reading
            // can't claim a top speed you never hit.
            recentSpeeds.addLast(speed)
            if (recentSpeeds.size > 5) recentSpeeds.removeFirst()
            val median = recentSpeeds.sorted()[recentSpeeds.size / 2]
            if (median > maxSpeed && median <= sport.ceilingMps) maxSpeed = median
            latest = speed

            // Thin the drawn line to vertices a few metres apart: the map draws the
            // same shape with a fraction of the points over a long ride.
            val tp = TrackPoint(est.lat, est.lon)
            val ld = lastDrawn
            val far = ld == null || FloatArray(1).also {
                Location.distanceBetween(ld.lat, ld.lng, tp.lat, tp.lng, it)
            }[0] >= DRAW_MIN_SPACING_M
            if (far) { pieces.last() += tp; lastDrawn = tp }
        }

        _state.update {
            val segs = it.segments.toMutableList()
            pieces.forEachIndexed { i, piece ->
                if (piece.isEmpty()) return@forEachIndexed
                if (i == 0 && !firstIsNew && segs.isNotEmpty()) segs[segs.lastIndex] = segs.last() + piece
                else segs += piece.toList()
            }
            it.copy(distanceM = distance, maxSpeedMps = maxSpeed, movingMs = moving,
                    pointCount = it.pointCount + rows.size, segments = segs,
                    currentSpeedMps = latest, gpsAccuracyM = acc)
        }
    }

    fun start(kind: String) {
        viewModelScope.launch {
            _state.update { it.copy(error = null) }
            val session = ActivityCoordinator.start(context, prefs, kind)
            if (session == null) {
                _state.update {
                    it.copy(error = "Start tracking in Settings before recording an activity.")
                }
            }
        }
    }

    /**
     * Stop and save. The phone's own figures and line go into [PendingActivityStore]
     * first, so the overview [onSaved] opens — and the list behind it — show the
     * activity immediately, long before the queued upload has been scored.
     */
    fun stop(onSaved: (clientId: String) -> Unit = {}) {
        viewModelScope.launch {
            val st = _state.value
            val session = st.session ?: return@launch
            _state.update { it.copy(saving = true) }
            val endMs = session.pausedAtMs ?: System.currentTimeMillis()
            pendingStore.add(PendingActivity(
                clientId = session.id, kind = session.kind,
                startMs = session.startedAtMs, endMs = endMs,
                distanceM = st.distanceM, movingMs = st.movingMs,
                activeMs = session.activeMs(endMs), maxSpeedMps = st.maxSpeedMps,
                segments = thinForSnapshot(st.segments),
                pauses = encodePauses(session.pauses),
            ))
            ActivityCoordinator.stop(context, prefs)
            _state.update { it.copy(saving = false) }
            onSaved(session.id)
        }
    }

    fun pause() {
        viewModelScope.launch { ActivityCoordinator.pause(prefs) }
    }

    /** [keepPath]: fill the paused stretch from normal tracking, or leave a gap. */
    fun resume(keepPath: Boolean) {
        viewModelScope.launch {
            val ok = ActivityCoordinator.resume(context, prefs, keepPath)
            _state.update {
                it.copy(error = if (ok) null else
                    "Tracking is off, so this recording can't resume. Start tracking on the You tab, or save it now.")
            }
        }
    }

    /** At most [SNAPSHOT_POINTS] vertices across all stretches, for the stored snapshot. */
    private fun thinForSnapshot(segs: List<List<TrackPoint>>): List<List<List<Double>>> {
        val total = segs.sumOf { it.size }
        val step = ((total + SNAPSHOT_POINTS - 1) / SNAPSHOT_POINTS).coerceAtLeast(1)
        return segs.map { seg ->
            seg.filterIndexed { i, _ -> i % step == 0 || i == seg.lastIndex }.map { listOf(it.lat, it.lng) }
        }.filter { it.size >= 2 }
    }

    fun discard() {
        viewModelScope.launch { ActivityCoordinator.discard(context, prefs) }
    }

    /** A save that stopped: queue it again from the stored envelope. */
    fun retrySave(p: PendingActivity) {
        viewModelScope.launch { ActivityCoordinator.retrySave(context, pendingStore, p) }
    }

    /** Give up on a save that stopped: its recorded track is deleted from the phone. */
    fun discardSave(p: PendingActivity) {
        viewModelScope.launch { ActivityCoordinator.discardSave(context, pendingStore, p.clientId) }
    }

    fun loadRecent() {
        // Paint the last list at once (process-wide, so a page revisit is instant), then refresh.
        if (_state.value.recent.isEmpty() && lastRecent.isNotEmpty()) _state.update { it.copy(recent = lastRecent) }
        viewModelScope.launch {
            _state.update { it.copy(loadingRecent = it.recent.isEmpty()) }
            val rows = runCatching {
                val resp = api.getActivities(limit = 40)
                if (resp.isSuccessful) resp.body()?.activities else null
            }.getOrNull()
            if (rows != null) { lastRecent = rows; pendingStore.pruneAgainst(rows) }
            _state.update { it.copy(recent = rows ?: it.recent, loadingRecent = false) }
        }
    }

    fun deleteActivity(id: Int) {
        viewModelScope.launch {
            // 404 means it is already gone, which is what was asked for.
            val ok = runCatching { api.deleteActivity(id) }.getOrNull()?.let { it.isSuccessful || it.code() == 404 } == true
            _state.update { it.copy(error = if (ok) null else "Couldn't delete that activity. Check your connection and try again.") }
            loadRecent()
        }
    }

    override fun onCleared() {
        stopWatching()
        super.onCleared()
    }

    companion object {
        @Volatile private var lastRecent: List<ActivityDto> = emptyList()
        fun clearRecentCache() { lastRecent = emptyList() }
        const val MAX_MOVING_GAP_MS = 60_000L
        const val DRAW_MIN_SPACING_M = 3f
        const val SNAPSHOT_POINTS = 1500
        /** How often the list checks back while a save is still being scored. */
        const val POLL_MS = 8_000L
        /** …and for how many rounds (about five minutes) before it waits for the next visit. */
        const val POLL_LIMIT = 40
    }
}
