package com.roamly.tracking

import android.app.*
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.location.LocationManager
import android.os.*
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.roamly.MainActivity
import com.roamly.R
import com.roamly.RoamlyApp
import com.roamly.data.prefs.ActivitySession
import com.roamly.data.prefs.TrackingEnabledMirror
import com.roamly.data.prefs.UserPreferences
import com.roamly.notify.AppNotices
import com.roamly.receiver.RestarterReceiver
import com.roamly.receiver.TrackingAlarmReceiver
import dagger.hilt.android.AndroidEntryPoint
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.coroutines.resume
import javax.inject.Inject

private const val TAG = "LocationTrackingService"
private const val NOTIFICATION_ID = 1001
private const val UPLOAD_SCHEDULE_MIN_INTERVAL_MS = 60_000L
// Screen off, nobody is watching the live position, so uploads wait longer and each
// one carries more points. Every upload wakes the cellular radio, which then stays in
// its high-power state for several seconds after the last byte, so the number of
// uploads (not their size) is what costs battery. Captured points are unaffected: they
// sit in Room and go up in the next batch. The cost is server-side: the live position
// lags by up to this much while the screen is off, and Family Circle geofence checks,
// which look only at the newest fix of each batch, both lag and miss a stop entered and
// left within one window. Turning the screen on uploads at the next point.
private const val UPLOAD_SCREEN_OFF_INTERVAL_MS = 5 * 60_000L
private const val UPLOAD_BATCH_TRIGGER_COUNT = 10
// Backlog size that signals the uploader is wedged (in WorkManager backoff) rather
// than just keeping pace — a count-based backstop to REPLACE the stuck job. A raw
// count scales badly with the interval (40 points ≈ 6 min at 10s but ~20 min at the
// 30s default), so it's only the ceiling; the primary trigger is time-based below.
private const val UPLOAD_STUCK_THRESHOLD = 40
// Time since the last *successful* delivery after which a non-empty backlog means the
// uploader is wedged — almost certainly asleep in WorkManager's exponential backoff
// because connectivity dropped mid-drive. WorkManager's backoff is time-based (not
// connectivity-based), so the job keeps sleeping for minutes even after signal returns,
// and a KEEP enqueue can't wake it — only a REPLACE can. Interval-independent, so a 30s
// track recovers as fast as a 10s one (vs. the ~20 min the count ceiling alone took).
private const val UPLOAD_STUCK_AGE_MS = 120_000L
private const val WATCHDOG_CHECK_MS = 60_000L
// Capture model: the exact-alarm cadence (one discrete fix per `setExactAndAllowWhileIdle`
// wake) is the ALWAYS-ON, Doze-proof floor — it force-wakes the device to take a fix even in
// deep Doze, which a continuous stream cannot survive (the OS batches/suspends streamed
// location updates in Doze no matter how many wake locks we hold — that suspension is what
// caused the multi-minute screen-off gaps). The continuous warm stream runs on top of it,
// screen on and off, and supplies nearly every point; screen off its fixes arrive in batches.
// While it delivers, the alarm only stands by to notice it stopping.
//
// Smallest gap between alarm-driven fixes. GPS cold-starts after Doze can take ~15-30s, so
// scheduling fixes faster than this just guarantees misses; the screen-on stream provides any
// finer cadence. 15s keeps screen-off capture within 3× of even a 10s interval.
private const val MIN_ALARM_FLOOR_MS = 15_000L
// The catch-up backstop alarm fires at this multiple of the interval, re-armed on every fix,
// so a dropped primary fix alarm / wedged cycle / hard kill recovers within 3× — not 15 min.
private const val CATCHUP_MULTIPLIER = 3
/** Rollback lever for the freshness skip becoming reachable screen-off (streamArmed). */
private const val SKIP_ON_STREAM_FRESHNESS = true
/** Screen off, the stream asks the location provider to hold fixes and deliver them together
 *  (see [StreamRules.batchMs]). Whether it really does depends on the phone's hardware.
 *  Rollback lever: set false to restore per-fix delivery. */
private const val BATCH_SCREEN_OFF_STREAM = true
/** A batched delivery saves several points at once; re-arming the backup alarm for each
 *  is the same alarm a few milliseconds apart. */
private const val BACKUP_REARM_MIN_GAP_MS = 2_000L
/** Consecutive genuine misses before the "auto" priority drops to BALANCED. */
private const val DEGRADE_AFTER_MISSES = 4
/** Longest a delivery may keep the processor awake (see `deliveryWork`). Normally milliseconds. */
private const val DELIVERY_WAKELOCK_MS = 10_000L
/** How long to wait for a batching provider to hand over the fixes it is holding. */
private const val FLUSH_TIMEOUT_MS = 3_000L
// How long a single fix request may run before we give up on this cycle and reschedule.
private const val FIX_ACQUISITION_TIMEOUT_MS = 25_000L
private const val FIX_WAKELOCK_MARGIN_MS = 5_000L
// Per-cycle "best fix" acquisition. Rather than discard an inaccurate fix and gap, each
// cycle keeps polling for a *better* one — but only within a budget so it never runs into
// the next scheduled fix. It stops early as soon as the fix meets the user's accuracy
// target, or once accuracy has plateaued (the hardware can't do better here right now), or
// when the budget elapses; then it logs the best fix it got (never nothing, so no gap).
private const val ACQUIRE_BUDGET_MAX_MS = 10_000L
private const val ACQUIRE_STALL_MS = 3_500L
// Floor for the gap to the next scheduled fix, so a cycle that used its whole budget doesn't
// busy-loop straight into the next one.
private const val MIN_NEXT_FIX_MS = 1_000L
// When the provider gives no *fresh* fix this cycle (it stationary-throttles screen-off and
// keeps handing back the same cached location), we re-log the last known position stamped
// with the current time — a "dwell point" — so a stationary device still records one point
// per interval (the dwell feature) instead of gapping. Only do this while the last real fix
// is recent enough to still represent where the device is.
private const val DWELL_MAX_AGE_MS = 10 * 60_000L
// After a missed fix (null/slow/filtered) retry this soon instead of waiting a whole
// interval, so one dropped fix doesn't become an interval-long gap...
private const val FIX_RETRY_DELAY_MS = 4_000L
// ...but only a few times — then back off to the normal interval so a persistently
// unavailable GPS (indoors, no sky) doesn't hammer the chip every few seconds.
private const val MAX_FAST_RETRIES = 3
private const val FIX_ALARM_REQUEST_CODE = 7013
private const val FIX_CATCHUP_REQUEST_CODE = 7014
// After MAX_FAST_RETRIES quick retries at 4 s (GPS cold-starting), retry at this
// medium cadence to give the chip longer to warm up before backing off entirely.
private const val MEDIUM_RETRY_DELAY_MS = 10_000L
private const val MAX_MEDIUM_RETRIES = 3
// GPS reports a phantom sub-walking-pace speed when the device is actually stationary
// (each fix lands a metre or two from the last). Floor anything under ~1 mph to 0 so a
// standing-still track shows 0, not a misleading 0.3 mph drift.
private const val MIN_LOGGED_SPEED_MPS = 0.45f  // ≈ 1 mph (0.44704 m/s)

// GPS occasionally reports a wildly inflated instantaneous speed (e.g. 20 mph while
// walking) even though the fix lands where you actually are. When the reported speed
// dwarfs the speed implied by how far we moved from the previous fix, it's a sensor
// glitch — substitute the displacement-derived speed. The delta floor keeps us from
// "correcting" tiny low-speed wobble where the ratio is noisy.
private const val SPEED_SPIKE_FACTOR = 2.5f
private const val SPEED_SPIKE_MIN_DELTA_MPS = 3.0f  // ≈ 6.7 mph

// Activity recording is handed to ActivityRecorder wholesale (see applyCapture),
// bounded by ACTIVITY_MAX_MS so a forgotten recording cannot run the GNSS chip
// overnight.
private const val ACTIVITY_MAX_MS = 12 * 60 * 60_000L
// Notification refresh floor while recording: the recorder reports every fix, and
// rebuilding a notification once a second is pure waste.
private const val NOTIFY_RECORDING_MIN_INTERVAL_MS = 10_000L

// Adaptive interval (Settings, forced on by Simple Mode): swap between these
// two fixed cadences by recent Doppler speed instead of one flat interval —
// "1-5 minutes, faster when moving". Fixed rather than user-tunable for v1,
// to avoid a second knob interacting with the ordinary trackingIntervalSecs
// setting. ADAPTIVE_MOVE_THRESHOLD_MPS reuses DriftAnchor.MOVE_SPEED_MPS's
// own "is this Doppler reading real movement" bar rather than inventing a
// third speed constant.
private const val ADAPTIVE_MOVING_INTERVAL_MS = 60_000L
private const val ADAPTIVE_STATIONARY_INTERVAL_MS = 300_000L
// MOVE_SPEED_MPS is a top-level constant in DriftAnchor.kt, same package.
// "Slow down while still" (Settings, off by default): once every real fix for
// STILL_AFTER_MS has stayed within STILL_RADIUS_M of where the stillness began,
// capture drops to STILL_INTERVAL_MS; the first fix outside the radius restores
// the user's interval. Displacement only, never Doppler — some chips report
// garbage speed while parked, which would keep this from ever engaging.
private const val STILL_RADIUS_M = 75f
private const val STILL_AFTER_MS = 5 * 60_000L
private const val STILL_INTERVAL_MS = 60_000L
private const val ADAPTIVE_MOVE_THRESHOLD_MPS = MOVE_SPEED_MPS
// updateNotification() runs once per saved point; a floor keeps a burst of
// stream fixes from rebuilding it back to back. A no-op at any normal interval.
private const val NOTIFY_MIN_INTERVAL_MS = 2_000L
// Nobody is looking at the notification with the screen off, so rebuilding it every
// couple of seconds is pure wake-up cost. Forced updates (state changes) bypass it.
private const val NOTIFY_SCREEN_OFF_MIN_INTERVAL_MS = 30_000L
// A cell reading describes the towers around the phone *now*, so only a fix this recent may
// carry one. A batched delivery hands over fixes up to a minute old, and at road speed
// pairing one of those with the current towers would log them over a kilometre away.
private const val CELL_MAX_FIX_AGE_MS = 15_000L
// Same reasoning for the per-point battery binder call.
private const val BATTERY_READ_MAX_AGE_MS = 30_000L

const val ACTION_STOP     = "com.roamly.STOP"
const val ACTION_PAUSE    = "com.roamly.PAUSE"
const val ACTION_RESUME   = "com.roamly.RESUME"
const val ACTION_TAKE_FIX = "com.roamly.TAKE_FIX"
/** Boost's end-time alarm. Ends Boost only if the stored end time is still the one armed. */
const val ACTION_BOOST_END = "com.roamly.BOOST_END"
private const val EXTRA_BOOST_UNTIL = "boost_until"
private const val BOOST_END_REQUEST_CODE = 7015

/** The five prefs folded into one flow so the outer combine in observeConfig stays 5-arity. */
private data class ExtraFlags(
    val activity: ActivitySession?,
    val adaptiveInterval: Boolean,
    val cellLogging: Boolean,
    val slowWhenStill: Boolean,
    val boostUntilMs: Long,
)

/** Snapshot of the user's tracking knobs. Changes restart the location request live. */
private data class TrackingConfig(
    val intervalMs: Long,
    val priority: String,
    val maxAccuracyM: Float,
    val suppressDrift: Boolean,
    /** The activity being recorded, or null for ordinary background tracking. */
    val activity: ActivitySession? = null,
    /** Swap the alarm cadence between ADAPTIVE_MOVING/STATIONARY_INTERVAL_MS by
     *  recent Doppler speed instead of using [intervalMs] flat. Read at the point
     *  the cadence is actually computed (alarmIntervalMs), since the input — a
     *  live speed reading — isn't known at config-build time the way every other
     *  field here is. Irrelevant while recording: the all-day loop is suspended. */
    val adaptiveInterval: Boolean = false,
    /** Log which cell towers each SIM sees alongside each fix. Off by default,
     *  and gated again inside [CellScanner] by its own scan floor — this flag
     *  only decides whether a position is offered to the scanner at all. */
    val cellLogging: Boolean = false,
    /** Drop to STILL_INTERVAL_MS once parked for STILL_AFTER_MS (see [stillParked]). */
    val slowWhenStill: Boolean = false,
    /** The stored Boost end time (see [Boost]); kept so a change of end re-arms the alarm. */
    val boostUntilMs: Long = 0L,
    /** Boost was running when this config was built. An activity still outranks it. */
    val boosting: Boolean = false,
) {
    val recording: Boolean get() = activity != null
}

@AndroidEntryPoint
class LocationTrackingService : Service() {

    @Inject lateinit var prefs: UserPreferences
    @Inject lateinit var db: TrackingDatabase
    @Inject lateinit var trackerLink: com.roamly.tracker.TrackerLink

    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
    /** Where fixes come from: Play Services' fused provider when it is genuinely available,
     *  the platform LocationManager otherwise (GrapheneOS and other de-Googled builds, where
     *  the fused client exists but silently answers nothing). See [LocationSource]. */
    private lateinit var locationSource: LocationSource
    // Dedicated thread for location callbacks so fixes don't wait on the main thread.
    // Some OEM devices throttle the main thread of background services; a HandlerThread
    // ensures callbacks fire promptly regardless.
    private lateinit var callbackThread: HandlerThread
    private val callbackLooper get() = callbackThread.looper
    private var locationStream: FixStream? = null
    private val filter = LocationFilter()
    private val driftAnchor = DriftAnchor()
    /** Owns capture while an activity is being recorded. See [applyCapture]. */
    private lateinit var recorder: ActivityRecorder
    /**
     * Boost's own 1 Hz stream (see [startBoost]). Kept apart from [locationStream]: the
     * all-day stream is shaped for a 10–30 s cadence, and the hand-off to the hardware
     * tracker stops *that* one, whereas a Boost the user asked for is never handed off.
     */
    private var boostStream: FixStream? = null
    private var boostArmedScreenOn: Boolean? = null
    /** Per-fix accuracy and physics gate for Boost: [ActivityFilter], whose rules were
     *  written for a 1 Hz track, at the [ActivitySport.OTHER] ceiling because Boost does
     *  not know whether the user is on foot or in a car. Replaced at every Boost start. */
    private var boostFilter = ActivityFilter(ActivitySport.OTHER)
    /** [driftAnchor]'s counterpart with streaks sized for 1 Hz (see [DriftAnchor.forBoost]). */
    private val boostAnchor = DriftAnchor.forBoost(enabled = true)
    @Volatile private var lastBoostFixAtElapsedMs = 0L
    @Volatile private var lastBoostAccuracyM: Float? = null
    /** Boost's CaptureStats, tallied in memory (see [flushBoostStats]). */
    private val boostSavedTally = java.util.concurrent.atomic.AtomicInteger(0)
    private val boostRejectedTally = java.util.concurrent.atomic.AtomicInteger(0)
    /** The end time already being cleared, so a burst of late fixes asks only once. */
    @Volatile private var boostEndRequestedFor = 0L
    @Volatile private var isPaused = false
    /** Set first thing in [onDestroy], so capture being switched right then is undone. */
    @Volatile private var destroyed = false
    /** The Roamly hardware tracker is near, recording and holding a fix, and is set
     *  to record while the two are together (see [com.roamly.tracker.TrackerLink]):
     *  the phone rests its GPS. Separate from [isPaused], the user's own pause, so
     *  the notification's Pause/Resume button keeps meaning exactly that. */
    @Volatile private var handoffPaused = false
    /** What capture actually obeys: the user's pause or the hand-off. */
    private val capturePaused get() = isPaused || handoffPaused
    /** Something is capturing that should react to the screen and the watchdog. Boost
     *  is never handed off, so only the user's pause stops it; otherwise as [capturePaused]. */
    private val captureLive get() = if (currentConfig?.boosting == true) !isPaused else !capturePaused
    private var initialized = false
    /** Set by [abandonStart]: onDestroy must not ask the restarter to try again. */
    private var foregroundRefused = false
    private var lastUploadScheduleAt = System.currentTimeMillis()
    private var syncOnMobileData = true
    /** True while the screen is on (interactive). */
    @Volatile private var screenOn = true
    /**
     * Whether a continuous location stream is actually armed right now.
     *
     * This used to be one field, `streaming`, carrying three different meanings. It
     * was *assigned* "should the wake lock be pinned" (screenOn || recording) but
     * *read* as "is a stream armed". Since `startLocationUpdates` is unconditional,
     * screen-off the stream stays alive while that flag reads false -- so the
     * freshness skip in runFixCycle could never fire there, and every alarm launched
     * a full acquireBestFix burst on top of a perfectly healthy stream. That burst's
     * result then landed inside LocationFilter's de-dup window and was rejected,
     * which is the origin of the miss -> BALANCED -> no-Doppler cascade.
     */
    @Volatile private var streamArmed = false
    /** When the stream was armed, last delivered any fix at all, and last produced a saved
     *  point: the evidence [StreamRules.state] judges it by. Wall clock, like
     *  [lastAcceptedAtMs]. Points from the backup alarm never touch these. */
    @Volatile private var streamArmedAtMs = 0L
    @Volatile private var lastStreamFixAtMs = 0L
    @Volatile private var lastStreamSaveAtMs = 0L
    /** When the last [acquireBestFix] burst started, and whether it produced a real point
     *  (see [StreamRules.holdBurst]). */
    @Volatile private var lastBurstAtMs = 0L
    @Volatile private var lastBurstSaved = false
    /** The batch window the armed stream was asked for. Read instead of [streamBatchMs]
     *  when judging the stream, since the screen can change before it is re-armed. */
    @Volatile private var armedBatchMs = 0L
    /** Goes back to per-fix delivery when batches turn out to bring too few fixes. */
    private val batchGuard = BatchGuard()
    /**
     * Whether the CPU wake lock should stay pinned. Exactly the old `streaming`
     * assignment, so battery behaviour is unchanged.
     */
    @Volatile private var pinWakeLock = false
    @Volatile private var fixInProgress = false
    /** elapsedRealtime of the last [pushBackupAlarm] re-arm. */
    @Volatile private var lastBackupRearmAtMs = 0L
    @Volatile private var fixCycleStartedAt = 0L
    @Volatile private var consecutiveMisses = 0
    /** How many fixes the last acquireBestFix burst actually collected, and at which
     *  accuracy. Recorded so the CSV can show whether a cycle kept a best-of or a
     *  lone first fix — the difference the plateau-timer fix is meant to make. */
    @Volatile private var lastCycleFixCount = 0
    @Volatile private var lastCycleAccuracy: FixAccuracy? = null
    @Volatile private var currentConfig: TrackingConfig? = null
    @Volatile private var lastAcceptedLocation: android.location.Location? = null
    @Volatile private var lastAcceptedAtMs: Long = 0L
    /** When a genuine fix last landed. Unlike [lastAcceptedAtMs] this is never advanced by a
     *  dwell point, so the dwell window in `saveOrDwell` can actually expire. */
    @Volatile private var lastRealFixAtMs: Long = 0L
    /** The cleaned (jitter-dropped, spike-corrected) speed of the last real fix —
     *  what adaptive-interval mode reads to pick the next cadence. Never updated
     *  from a dwell point, whose synthetic speed is always 0 regardless of
     *  whether the device is actually moving. */
    @Volatile private var lastFixSpeedMps: Float = 0f
    /** Where the current still period began, and when. Reset by any real fix
     *  outside STILL_RADIUS_M of it. Only touched under captureLock. */
    private var stillRef: android.location.Location? = null
    private var stillSinceMs: Long = 0L
    /** Parked for at least STILL_AFTER_MS. Only changes capture when the
     *  user enabled slowWhenStill. */
    @Volatile private var stillParked = false
    /** Cached battery level + notification throttle, so a burst of stream fixes
     *  doesn't make a binder call and a notification rebuild per point. */
    @Volatile private var lastBatteryPct: Int? = null
    @Volatile private var lastBatteryAtMs: Long = 0L
    @Volatile private var lastNotifyAtMs: Long = 0L
    private var configJob: Job? = null
    private var watchdogJob: Job? = null
    private var syncPrefJob: Job? = null
    private var providerReceiver: BroadcastReceiver? = null
    private var screenReceiver: BroadcastReceiver? = null
    private var wakeLock: PowerManager.WakeLock? = null

    /**
     * Serialises the accept -> commit -> enqueue sequence in [savePoint].
     *
     * [LocationFilter.accept] is pure and [LocationFilter.commit] is what advances
     * the de-dup window, so between a caller's accept() and savePoint()'s commit()
     * another thread could slip a second fix through: the stream callback runs on
     * the RoamlyLocCb HandlerThread while a fix cycle runs on IO, and both reach
     * here. Holding this across the re-check makes the pair atomic.
     */
    private val captureLock = Any()

    /** One point on its way to disk. See [pointWrites]. */
    private data class PendingWrite(
        val point: CachedPoint,
        val csv: CsvPointLogger.SaveContext,
    )

    /**
     * Persisted points, drained by a single consumer off the capture path.
     *
     * The Room insert, the CSV append (which mkdirs + opens + closes under a global
     * lock) and the upload check (a COUNT plus two DataStore reads) all used to run
     * inline in [savePoint], *before* it advanced the filter and the cadence stamps.
     * So anything that slowed the database — for most of this app's life, the map
     * sharing one SQLite file with the capture queue — did not merely delay a point:
     * fixes arriving meanwhile were measured against a stale de-dup window and
     * rejected outright, and the resulting missed cycles degraded the fix priority.
     * Unbounded on purpose: dropping a captured fix is worse than the memory, and
     * the depth is ~1 at any interval the app allows.
     */
    private val pointWrites = Channel<PendingWrite>(Channel.UNLIMITED)
    private var writerJob: Job? = null

    /**
     * Fixes from the live stream, drained in order by a single consumer. Each fix used to get
     * its own `scope.launch` on a multi-threaded dispatcher, which was fine while they arrived
     * one at a time. A batched delivery hands over several at once, and concurrent launches
     * could let a later fix win [captureLock] first and get the earlier ones rejected as
     * older duplicates. One consumer keeps timestamp order, which the filter, drift anchor
     * and speed bookkeeping all depend on.
     */
    private val streamFixes = Channel<StreamItem>(Channel.UNLIMITED)

    /**
     * Keeps the processor awake while fixes are on their way through [streamFixes] and
     * [pointWrites]. The provider's own wake lock ends when its callback returns, and with the
     * screen off nothing else holds one: the phone could fall asleep with a batch still queued
     * and handle it at the next wake-up a minute later, by when its first fixes are too old for
     * [LocationFilter]. Held only until the last of them is on disk.
     */
    private val deliveryWork by lazy {
        val lock = (getSystemService(Context.POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Roamly::delivery")
            .apply { setReferenceCounted(false) }
        PendingWork(
            onBusy = { runCatching { lock.acquire(DELIVERY_WAKELOCK_MS) } },
            onIdle = { runCatching { if (lock.isHeld) lock.release() } },
        )
    }

    /** What travels through [streamFixes]. A [Marker] completes once everything sent before
     *  it has been handled, which is how [drainHeldFixes] knows it is done. */
    private sealed interface StreamItem {
        class Fix(val loc: android.location.Location) : StreamItem
        class Marker(val handled: CompletableDeferred<Unit>) : StreamItem
    }

    /**
     * Serialises every change of capture mode ([applyCapture]). Switching now waits for the
     * fixes a batching provider is holding, and two switches overlapping (screen on, straight
     * off again) could otherwise arm one stream while the other tears it down.
     */
    private val captureGate = Mutex()
    /** The newest [applyCapture] request. An older one still queued has nothing left to do. */
    private val captureTicket = AtomicInteger(0)
    private val forceRearmPending = AtomicBoolean(false)
    private var streamJob: Job? = null

    /** A position waiting for a cell reading. See [cellScans]. */
    private data class CellScanRequest(
        val latitude: Double,
        val longitude: Double,
        val accuracy: Float?,
        val timestampMs: Long,
    )

    /**
     * Positions to take a cell reading at, drained by their own consumer.
     *
     * CONFLATED, which is deliberately the opposite choice from [pointWrites]:
     * every captured fix must land, but a backed-up scan queue only wants the
     * *freshest* position — scanning against a stale one would attribute a tower
     * to somewhere the phone no longer is. Most requests are dropped anyway by
     * [CellScanner]'s own 60s floor, so the consumer idles at zero cost while
     * the feature is switched off and nothing is ever sent.
     */
    private val cellScans = Channel<CellScanRequest>(Channel.CONFLATED)
    private var cellScanJob: Job? = null

    // ── Lifecycle ──────────────────────────────────────────────────────────

    override fun onCreate() {
        super.onCreate()
        locationSource = LocationSource.get(this)
        callbackThread = HandlerThread("RoamlyLocCb").also { it.start() }
        CaptureStats.init(this)
        recorder = ActivityRecorder(locationSource, callbackLooper, db.activityPointDao(), scope) {
            updateNotification()
        }
        // Bluetooth hand-off with the hardware tracker. Presence scanning lives
        // with the service because it must run whenever the phone is tracking.
        trackerLink.phoneTracking = true
        trackerLink.startPresence()
        scope.launch {
            trackerLink.phoneShouldPause.collect { pause ->
                if (pause == handoffPaused) return@collect
                Log.i(TAG, if (pause) "Hand-off: tracker is recording, phone GPS resting" else "Hand-off: phone recording again")
                if (pause) captureGate.withLock {
                    // Keep what the phone already recorded: once paused, held fixes are dropped.
                    drainHeldFixes()
                    handoffPaused = true
                    filter.reset(); driftAnchor.reset(); cancelNextFix()
                    stopLocationUpdates(); pinWakeLock = false; releaseWakeLock()
                    updateNotification(force = true)
                    return@collect
                }
                handoffPaused = false
                if (!isPaused) {
                    applyCapture()
                    updateNotification(force = true)
                }
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // Defensive #1: enter the foreground immediately on EVERY start path, before
        // anything else, so we always satisfy Android 8+'s 5-second deadline for a
        // started foreground service and never get ANR-killed.
        if (!goForeground() && intent?.action != ACTION_STOP) return abandonStart()

        when (intent?.action) {
            ACTION_STOP   -> {
                // Authoritative teardown: clear BOTH durable flags so the watchdog,
                // boot/update receiver, alarm heartbeat, restarter and START_STICKY all
                // leave it stopped — and cancel the heartbeat + recurring upload + the
                // per-point fix alarm so no invasive background work survives.
                runBlocking {
                    prefs.setTrackingEnabled(false)
                    prefs.setAutoStartTracking(false)
                    prefs.setTrackingPaused(false)
                    prefs.setBoostUntilMs(0L)
                }
                cancelNextFix()
                cancelBoostEnd()
                TrackingAlarmReceiver.cancel(applicationContext)
                UploadWorker.cancelPeriodic(applicationContext)
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_PAUSE  -> {
                trackerLink.phoneTracking = false
                isPaused = true; filter.reset(); driftAnchor.reset(); CellScanner.reset(); cancelNextFix()
                scope.launch { prefs.setTrackingPaused(true) }
                stillRef = null; stillParked = false
                haltCapture(); boostAnchor.reset()
                updateNotification(force = true)
                return START_STICKY
            }
            ACTION_BOOST_END -> {
                // The end-of-Boost alarm. Clears the stored end only if it is still the
                // one this alarm was armed for; the config observer does the rest.
                val until = intent?.getLongExtra(EXTRA_BOOST_UNTIL, 0L) ?: 0L
                if (until != 0L && !Boost.isActive(until, System.currentTimeMillis())) requestBoostEnd(until)
                if (!initialized) {
                    // Woken cold by the alarm. Only come back up if tracking should be on;
                    // ending a Boost must never be what turns tracking back on.
                    if (runBlocking { prefs.trackingEnabled.first() }) initTracking()
                    else { stopSelf(); return START_NOT_STICKY }
                }
                return START_STICKY
            }
            ACTION_RESUME -> {
                trackerLink.phoneTracking = true
                isPaused = false
                scope.launch { prefs.setTrackingPaused(false) }
                applyCapture()
                updateNotification()
                return START_STICKY
            }
            ACTION_TAKE_FIX -> {
                // The per-point exact alarm fired. This runs on the MAIN thread, so
                // everything here is either cheap or dispatched. It used to do a
                // blocking DataStore read per fix, which coupled the capture cadence
                // to whatever the UI was doing in this same process.
                if (!initialized) {
                    // The OS killed us and the alarm is recreating us cold — full init
                    // re-establishes config/observers and kicks the first fix itself.
                    initTracking()
                } else if (!capturePaused) {
                    // runFixCycle skips the GPS request if the stream already covered this
                    // interval, but always reschedules so the cadence never dies. Off the
                    // main thread: its prologue makes several AlarmManager binder calls.
                    scope.launch { runFixCycle() }
                }
                // The mirror is authoritative only for *continuing*. To actually stop we
                // confirm against DataStore off-thread, so a stale or absent mirror can
                // never silently kill tracking.
                if (!TrackingEnabledMirror.get(this)) {
                    scope.launch {
                        if (!prefs.trackingEnabled.first()) {
                            cancelNextFix()
                            stopSelf()
                        }
                    }
                }
                // goForeground() already ran at the top of onStartCommand; calling it
                // again here rebuilt the whole notification on every single fix.
                return START_STICKY
            }
        }

        // A null intent means the OS re-created us after a low-memory kill (START_STICKY).
        // Resume only if the user still wants tracking — read from persisted state, which
        // survives process death.
        if (intent == null) {
            val shouldRun = runBlocking { prefs.trackingEnabled.first() }
            if (!shouldRun) {
                Log.i(TAG, "Null-intent restart but tracking disabled — stopping")
                stopSelf()
                return START_NOT_STICKY
            }
            Log.i(TAG, "Null-intent restart — resuming from persisted state")
        }

        // Defensive #2.
        goForeground()

        // A repeat start is usually the 15-min heartbeat: the one wake-up that
        // reaches us in Doze while a hand-off has the GPS resting. Let presence
        // expire now; if the tracker is gone, phoneShouldPause drops and the
        // collector in onCreate restarts capture.
        if (initialized && handoffPaused) runCatching { trackerLink.reevaluate() }
        // The heartbeat is also a backstop for Boost's end, should its alarm be lost.
        currentConfig?.takeIf { it.boosting && !Boost.isActive(it.boostUntilMs, System.currentTimeMillis()) }
            ?.let { requestBoostEnd(it.boostUntilMs) }

        if (!initialized) {
            initTracking()
        } else if (!capturePaused) {
            // A repeat start of an already-running service (the 15-min heartbeat, a
            // provider change, etc.). Only nudge the cadence if it looks stalled, so a
            // healthy tracker isn't perturbed into extra fixes.
            val cfg = currentConfig
            val stale = cfg != null && (System.currentTimeMillis() - lastAcceptedAtMs) > alarmIntervalMs(cfg) * 2
            if (lastAcceptedAtMs == 0L || stale) scope.launch { runFixCycle() }
        }

        // Defensive #3: startForeground is idempotent — a final call guarantees the
        // foreground state held even if an earlier call raced with setup.
        goForeground()

        Log.i(TAG, "Tracking started")
        return START_STICKY
    }

    /** One-time setup of the live observers, watchdog and heartbeat. The config
     *  observer's first emission picks the mode and takes the first point. */
    private fun initTracking() {
        AppNotices.clearBackgroundLocation(applicationContext)
        scope.launch {
            prefs.setTrackingEnabled(true)
            prefs.setTrackingActive(true)
        }
        screenOn = runCatching {
            (getSystemService(Context.POWER_SERVICE) as PowerManager).isInteractive
        }.getOrDefault(true)
        // A pause the user set before this service (or process) was restarted still
        // holds: it used to live only in memory, so a restart quietly resumed capture.
        // One read at start-up, before the first config applies capture.
        isPaused = runCatching { runBlocking { prefs.trackingPaused.first() } }.getOrDefault(false)
        if (isPaused) trackerLink.phoneTracking = false
        startPointWriter()
        startStreamConsumer()
        startCellScanner()
        observeRuntimePreferences()
        observeConfig()  // first emit → applyCapture(): starts the cadence (+ stream if screen-on)
        startWatchdog()
        registerProviderChangeReceiver()
        registerScreenReceiver()
        TrackingAlarmReceiver.schedule(applicationContext)
        initialized = true
    }

    /** Hold a partial wake lock so the CPU doesn't sleep during a fix (which would defer
     *  the location callback). With a positive [timeoutMs] the lock auto-releases, so a
     *  per-fix lock can never leak even if a cycle is interrupted. An app exempt from
     *  battery optimization may hold this through Doze. Not reference-counted, so
     *  acquire/release are idempotent. */
    private fun acquireWakeLock(timeoutMs: Long = 0L) {
        if (wakeLock?.isHeld == true) return
        runCatching {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Roamly::tracking").apply {
                setReferenceCounted(false)
                if (timeoutMs > 0L) acquire(timeoutMs) else acquire()
            }
        }.onFailure { Log.e(TAG, "Failed to acquire wake lock", it) }
    }

    private fun releaseWakeLock() {
        runCatching { if (wakeLock?.isHeld == true) wakeLock?.release() }
        wakeLock = null
    }

    /** Promote to a foreground service. Idempotent; safe to call repeatedly. False if Android refused. */
    private fun goForeground(): Boolean =
        runCatching {
            startForeground(NOTIFICATION_ID, buildNotification())
        }.onFailure { Log.e(TAG, "startForeground failed", it) }.isSuccess

    /**
     * Android refused the foreground start — on 10+ typically a start from the
     * background without "Allow all the time" location, or a background start the
     * OS no longer exempts. Running on without the foreground state only ends in
     * the OS killing us (and the restarter bringing us straight back to fail
     * again), so stop cleanly and tell the user what would fix it. tracking_enabled
     * stays set: opening the app, or the next allowed start, resumes tracking.
     */
    private fun abandonStart(): Int {
        foregroundRefused = true
        AppNotices.backgroundLocationNeeded(applicationContext)
        stopSelf()
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        destroyed = true
        trackerLink.phoneTracking = false
        trackerLink.stopPresence()
        // Up to a batch window of track may still be with the location provider. The stream
        // consumer runs on IO, so waiting here on the main thread cannot deadlock it.
        if (armedBatchMs > 0L && !capturePaused) runCatching { runBlocking { drainHeldFixes() } }
        stopLocationUpdates()
        stopBoost()
        // Stop the recording stream and write out its buffer. The session itself
        // stays in DataStore, so a restarted service resumes the recording.
        runCatching {
            recorder.stop()
            runBlocking { withTimeoutOrNull(2_000L) { recorder.flush() } }
        }
        releaseWakeLock()
        streamFixes.close()
        unregisterProviderChangeReceiver()
        unregisterScreenReceiver()
        configJob?.cancel()
        watchdogJob?.cancel()
        syncPrefJob?.cancel()
        // Flush anything still queued for disk before the scope (and with it the
        // writer) goes away — otherwise a teardown mid-interval silently drops the
        // most recent fix or two. Bounded so it can never hold up onDestroy.
        runCatching {
            runBlocking {
                withTimeoutOrNull(2_000L) {
                    pointWrites.close()
                    for (w in pointWrites) { runCatching { persistPoint(w) } }
                    // Nothing to flush for cell scans — a conflated queue holds at
                    // most one *request*, and taking a reading now would be a
                    // reading of wherever the phone is at teardown. Just close it
                    // so the consumer's loop ends rather than leaking the job.
                    cellScans.close()
                }
            }
        }
        CaptureStats.flush()
        scope.cancel()
        callbackThread.quitSafely()
        // scope is cancelled, so use runBlocking to make sure the flags actually land.
        runBlocking { prefs.setTrackingActive(false) }
        // Self-resurrection: if we're being destroyed but the user still wants tracking
        // on (i.e. this wasn't an explicit STOP), ask the standalone RestarterReceiver
        // to bring us straight back. A dying service can't reliably restart itself, but
        // a separate receiver can. The pending fix alarm (if any) is left armed on
        // purpose — it's an extra independent restart path; the revived service re-anchors
        // the cadence cleanly via applyCapture().
        val shouldRun = runBlocking { prefs.trackingEnabled.first() }
        if (shouldRun && !foregroundRefused) {
            Log.w(TAG, "Destroyed while still enabled — broadcasting restart")
            RestarterReceiver.broadcast(applicationContext)
        }
        super.onDestroy()
    }

    /** Fired when the user swipes the app off the recents screen. With
     *  stopWithTask=false the service keeps running, but we also rebroadcast a
     *  restart as insurance on OEMs that kill the process anyway. */
    override fun onTaskRemoved(rootIntent: Intent?) {
        val shouldRun = runCatching { runBlocking { prefs.trackingEnabled.first() } }.getOrDefault(false)
        if (shouldRun && !foregroundRefused) RestarterReceiver.broadcast(applicationContext)
        super.onTaskRemoved(rootIntent)
    }

    override fun onBind(intent: Intent?): IBinder? = null

    // ── Provider toggle (multi-provider graceful degradation) ─────────────────

    /** Re-arm location capture whenever the set of enabled providers changes (e.g. the
     *  user toggles GPS, or it flips on entering/leaving a tunnel). Both sources cover several
     *  providers at once — fused internally, the platform one by arming them side by side —
     *  so this just makes capture recover immediately instead of waiting out the next
     *  interval. It is also what re-arms a platform source that had to fall back to a
     *  switched-off GPS because nothing else was enabled. */
    private fun registerProviderChangeReceiver() {
        if (providerReceiver != null) return
        val rcv = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                if (capturePaused) return
                Log.i(TAG, "Location providers changed — re-arming capture")
                applyCapture(forceRearm = true)
            }
        }
        providerReceiver = rcv
        runCatching { registerReceiver(rcv, IntentFilter(LocationManager.PROVIDERS_CHANGED_ACTION)) }
            .onFailure { Log.e(TAG, "Failed to register provider receiver", it) }
    }

    private fun unregisterProviderChangeReceiver() {
        providerReceiver?.let { runCatching { unregisterReceiver(it) } }
        providerReceiver = null
    }

    // ── Screen on/off (mode selection) ─────────────────────────────────────────

    /** Track screen state: it decides whether the stream delivers each fix at once or in
     *  batches, and whether the wake lock is pinned. Switching is done through [applyCapture]. */
    private fun registerScreenReceiver() {
        if (screenReceiver != null) return
        val rcv = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                val on = when (intent?.action) {
                    Intent.ACTION_SCREEN_ON -> true
                    Intent.ACTION_SCREEN_OFF -> false
                    else -> return
                }
                if (on == screenOn) return
                screenOn = on
                Log.i(TAG, "Screen ${if (on) "on" else "off"} — re-selecting capture mode")
                // captureLive, not !capturePaused: a Boost running through a hand-off must
                // still switch between per-second and batched delivery with the screen.
                if (captureLive) applyCapture()
            }
        }
        screenReceiver = rcv
        val filterScreen = IntentFilter().apply {
            addAction(Intent.ACTION_SCREEN_ON)
            addAction(Intent.ACTION_SCREEN_OFF)
        }
        runCatching { registerReceiver(rcv, filterScreen) }
            .onFailure { Log.e(TAG, "Failed to register screen receiver", it) }
    }

    private fun unregisterScreenReceiver() {
        screenReceiver?.let { runCatching { unregisterReceiver(it) } }
        screenReceiver = null
    }

    // ── Config (live) ────────────────────────────────────────────────────────

    /** Observe the tracking knobs; whenever any change, re-apply the capture mode. */
    private fun observeConfig() {
        configJob?.cancel()
        configJob = scope.launch {
            // Folded into one Triple-valued flow to keep the outer combine below
            // at 5-arity — kotlinx.coroutines has no typed 6-arg combine, and its
            // vararg form requires every flow to share one element type, which
            // these seven prefs don't. Same trick the original activitySession-only
            // version of this comment already used, widened once to a pair when
            // adaptive interval arrived and again here for cell logging.
            val activityAdaptiveCell = combine(
                prefs.activitySession, prefs.adaptiveIntervalEnabled, prefs.cellLoggingEnabled,
                prefs.slowWhenStill, prefs.boostUntilMs,
            ) { activity, adaptiveInterval, cellLogging, slowWhenStill, boostUntil ->
                ExtraFlags(activity, adaptiveInterval, cellLogging, slowWhenStill, boostUntil)
            }

            combine(
                prefs.trackingIntervalSecs,
                prefs.locationPriority,
                prefs.maxAccuracyM,
                prefs.suppressStationaryDrift,
                activityAdaptiveCell,
            ) { interval, priority, maxAcc, suppressDrift, (activity, adaptiveInterval, cellLogging, slowWhenStill, boostUntil) ->
                // A live session hands capture to the recorder rather than touching
                // the user's preferences — which is why stopping restores nothing:
                // clearing the session *is* the restore.
                // A paused session is "not recording": all-day capture runs as if
                // no workout were in progress until it is resumed. The cap counts
                // recorded time only, so a pause of any length can still resume.
                val act = activity?.takeIf {
                    !it.paused && it.activeMs() < ACTIVITY_MAX_MS
                }
                // Decided once, here; the end itself is enforced by the alarm, the
                // per-fix check and the watchdog, which all clear the stored value so
                // this re-emits. A stored end already in the past (the phone was off
                // through it) is simply off, and is cleared so the card agrees.
                val boosting = Boost.isActive(boostUntil, System.currentTimeMillis())
                if (boostUntil != 0L && !boosting) requestBoostEnd(boostUntil)
                TrackingConfig(
                    intervalMs = interval.coerceIn(5, 120) * 1000L,
                    priority = priority,
                    maxAccuracyM = maxAcc.coerceAtLeast(1).toFloat(),
                    suppressDrift = suppressDrift,
                    activity = act,
                    adaptiveInterval = adaptiveInterval,
                    cellLogging = cellLogging,
                    slowWhenStill = slowWhenStill,
                    boostUntilMs = if (boosting) boostUntil else 0L,
                    boosting = boosting,
                )
            }.distinctUntilChanged().collect { cfg ->
                // All-day capture was suspended for the length of a recording, so a
                // dedup window and a drift anchor from before it must not survive
                // into what comes after.
                if (cfg.activity?.id != currentConfig?.activity?.id ||
                    cfg.boosting != (currentConfig?.boosting == true)) {
                    filter.reset()
                    driftAnchor.reset()
                    boostAnchor.reset()
                }
                // Read before currentConfig is replaced below — turning cell
                // logging off forgets the gate, so switching it back on records
                // the current cells once rather than silently holding them back
                // until a stale heartbeat expires.
                if (currentConfig?.cellLogging == true && !cfg.cellLogging) CellScanner.reset()
                currentConfig = cfg
                // Boost keeps every fix a second apart, so the interval de-dup must be off;
                // duplicate, out-of-order and impossible fixes are still rejected.
                filter.minTimeBetweenMs = if (cfg.boosting) 0L else cfg.intervalMs
                driftAnchor.enabled = cfg.suppressDrift
                boostAnchor.enabled = cfg.suppressDrift
                // Allow a fix to be up to two intervals old before it's "stale", so a
                // freshly-acquired or post-wake fix is never dropped for lagging now().
                filter.maxAgeMs = (cfg.intervalMs * 2).coerceAtLeast(30_000L)
                Log.i(TAG, "Applying config: interval=${cfg.intervalMs}ms priority=${cfg.priority} maxAcc=${cfg.maxAccuracyM}m boost=${cfg.boosting}")
                applyCapture()
            }
        }
    }

    /** The cadence the exact-alarm floor actually runs at — never faster than the GPS can
     *  cold-acquire, so a short interval doesn't schedule guaranteed misses. The screen-on
     *  stream provides any finer rate. */
    /** The interval that currently governs capture cadence, before the alarm floor
     *  below is applied. Ordinarily [TrackingConfig.intervalMs]; under adaptive-
     *  interval mode, swapped for the moving/stationary constant by the last real
     *  fix's speed instead — the one input that can't be known at config-build
     *  time the way every other TrackingConfig field is. */
    private fun effectiveIntervalMs(cfg: TrackingConfig): Long =
        if (cfg.adaptiveInterval) {
            if (lastFixSpeedMps >= ADAPTIVE_MOVE_THRESHOLD_MPS) ADAPTIVE_MOVING_INTERVAL_MS
            else ADAPTIVE_STATIONARY_INTERVAL_MS
        } else captureIntervalMs(cfg)

    /** The user's interval, or STILL_INTERVAL_MS while parked with slowWhenStill on.
     *  Drives both the stream request and the alarm cadence. */
    private fun captureIntervalMs(cfg: TrackingConfig): Long =
        if (cfg.slowWhenStill && stillParked) maxOf(cfg.intervalMs, STILL_INTERVAL_MS) else cfg.intervalMs

    /** Advance the still-period tracker with a real fix. Returns true when the
     *  parked state flipped. Called under captureLock. */
    private fun updateStillness(loc: android.location.Location, nowMs: Long): Boolean {
        val ref = stillRef
        val parked = if (ref == null || loc.distanceTo(ref) > STILL_RADIUS_M) {
            stillRef = loc
            stillSinceMs = nowMs
            false
        } else nowMs - stillSinceMs >= STILL_AFTER_MS
        if (parked == stillParked) return false
        stillParked = parked
        return true
    }

    private fun alarmIntervalMs(cfg: TrackingConfig): Long = maxOf(effectiveIntervalMs(cfg), MIN_ALARM_FLOOR_MS)

    /** (Re)establish capture with two layers that cover each other:
     *   - The **continuous stream + pinned wake lock** is the *primary* source. It delivers a
     *     smooth per-interval cadence whenever the device is NOT in deep Doze — screen-on,
     *     charging, or moving. (Some devices, e.g. GrapheneOS/microG, throttle even exact
     *     `allow-while-idle` alarms to ~once/minute, so the stream is what gives a real 15s
     *     cadence when the device is awake enough to allow it.)
     *   - The **exact-alarm cadence** is the *backup* that carries through deep Doze, where the
     *     OS suspends the stream and ignores the wake lock. Its per-cycle `runFixCycle` skips
     *     cheaply while the stream is keeping the interval fresh, and takes over (best-fix /
     *     dwell) the moment the stream goes quiet (Doze).
     *  Screen off no wake lock is pinned and the stream's fixes come in batches, so the
     *  processor sleeps in between. The GPS itself keeps running for as long as the OS lets it.
     *
     *  Requests are carried out one at a time, off the main thread, always with the newest
     *  config and screen state. Returns at once. */
    private fun applyCapture(forceRearm: Boolean = false) {
        if (forceRearm) forceRearmPending.set(true)
        val ticket = captureTicket.incrementAndGet()
        scope.launch {
            captureGate.withLock {
                if (ticket != captureTicket.get()) return@withLock  // a newer request does it all
                // Before anything changes: the fixes being held were taken under the old
                // rules. Once the age allowance shrinks or a newer point is saved (a seed, a
                // fix cycle), they would be thrown away as stale or out of order, up to a
                // minute of track each time the screen came on.
                if (!capturePaused) drainHeldFixes()
                val cfg = currentConfig ?: return@withLock
                switchCapture(cfg, forceRearmPending.getAndSet(false))
                // A pause or teardown that landed while this was arming found nothing to stop.
                if (isPaused || destroyed) haltCapture()
            }
        }
    }

    /** Stop every way of capturing. The caller sets the state that keeps it stopped. */
    private fun haltCapture() {
        recorder.stop()
        stopBoost()
        stopLocationUpdates()
        cancelNextFix()
        pinWakeLock = false
        releaseWakeLock()
    }

    /**
     * Have the provider hand over the fixes it is holding, and wait until they have been
     * saved. No-op unless a batching stream is armed; gives up after [FLUSH_TIMEOUT_MS], and
     * whatever still arrives later is handled as an ordinary late delivery.
     */
    private suspend fun drainHeldFixes() {
        val stream = locationStream ?: return
        if (armedBatchMs == 0L) return
        if (!screenOn) acquireWakeLock(timeoutMs = FLUSH_TIMEOUT_MS + 2_000L)
        val done = withTimeoutOrNull(FLUSH_TIMEOUT_MS) {
            val handled = CompletableDeferred<Unit>()
            stream.flush {
                // The flushed fixes are already queued on the callback thread, so a marker
                // sent from that same thread lands behind them.
                Handler(callbackLooper).post { streamFixes.trySend(StreamItem.Marker(handled)) }
            }
            handled.await()
        }
        if (done == null) Log.w(TAG, "Held fixes not handed over within ${FLUSH_TIMEOUT_MS}ms")
    }

    /** The body of [applyCapture]; only ever run under [captureGate]. */
    private fun switchCapture(cfg: TrackingConfig, forceRearm: Boolean) {
        // Recording: suspend every part of the all-day loop — stream, alarms, fix
        // cycles, dwell points, wake lock — and hand capture to the recorder. That
        // loop is built to survive Doze in a drawer, and each piece of it either
        // degrades a 1 Hz track or burns power a ride doesn't need. Background
        // fixes would also interleave with the recording; the server mirrors a
        // cleaned copy of the ride into history instead.
        val act = cfg.activity
        // A deliberately recorded activity is never handed off to the tracker.
        if (act != null && !isPaused) {
            stopLocationUpdates()
            // A Boost running underneath waits: its clock keeps going, and it picks up
            // again when the recording ends if there is any of it left.
            stopBoost()
            cancelNextFix()
            pinWakeLock = false
            releaseWakeLock()
            recorder.start(act, screenOn, force = forceRearm)
            updateNotification(force = true)
            return
        }
        if (recorder.active) recorder.stop()
        // Boost: the same shape as a recording (the all-day loop off, one 1 Hz
        // satellite stream on), but its fixes go into ordinary history. Like a
        // recording it is never handed off to the hardware tracker; the user's own
        // Pause does suspend it, and the clock keeps running while paused.
        // An end that passed while paused (or during a recording) is noticed here too.
        val boostLive = cfg.boosting && Boost.isActive(cfg.boostUntilMs, System.currentTimeMillis())
        if (cfg.boosting && !boostLive) requestBoostEnd(cfg.boostUntilMs)
        if (boostLive && !isPaused) {
            stopLocationUpdates()
            cancelNextFix()
            pinWakeLock = false
            releaseWakeLock()
            startBoost(screenOn, force = forceRearm)
            scheduleBoostEnd(cfg.boostUntilMs)
            updateNotification(force = true)
            return
        }
        stopBoost()
        // Paused, the end alarm stays armed: the clock keeps running.
        if (!cfg.boosting) cancelBoostEnd()
        if (!capturePaused) {
            startLocationUpdates(cfg)    // primary: smooth warm stream whenever not deep-Doze
            // pinWakeLock carries exactly the old `streaming` assignment, so wake-lock
            // and battery behaviour are unchanged. Whether a stream is actually armed
            // is now streamArmed, set by startLocationUpdates from what it got back.
            // The stream is NOT stopped screen-off: MIN_ALARM_FLOOR_MS caps the alarm
            // path at one fix per 15s, and the measured 10s cadence this app has always
            // produced comes from the stream running through screen-off.
            pinWakeLock = screenOn
            if (pinWakeLock) acquireWakeLock()  // pin the CPU so stream + watchdog stay alive
            else releaseWakeLock()
            seedLastLocation()           // immediate first point
        } else {
            stopLocationUpdates()
            pinWakeLock = false
            releaseWakeLock()
        }
        updateNotification(force = true)
        // Always (re)anchor the Doze-proof alarm cadence.
        cancelNextFix()
        // Dispatched: applyCapture is reached from the screen-on/off and
        // PROVIDERS_CHANGED receivers, whose onReceive runs on the main thread, and
        // runFixCycle's prologue makes several AlarmManager binder calls.
        if (!capturePaused) scope.launch { runFixCycle() }  // take one now; it schedules the next + catch-up
    }

    // ── Boost ─────────────────────────────────────────────────────────────────

    /**
     * Arm (or keep) Boost's 1 Hz stream. The request is exactly [ActivityRecorder]'s,
     * the path this app already trusts for a screen-off 1 Hz track: HIGH accuracy,
     * satellites only (a Wi-Fi or cell fix interleaved every few seconds is a zig-zag),
     * delivered every second with the screen on and batched by the chip with it off,
     * so the CPU wakes every [Boost.BATCH_SCREEN_OFF_MS] rather than every second and
     * no wake lock is needed. Idempotent unless the screen changed or [force]d.
     */
    @Suppress("MissingPermission")
    private fun startBoost(screenOn: Boolean, force: Boolean = false) {
        if (!force && boostStream != null && boostArmedScreenOn == screenOn) return
        val fresh = boostStream == null
        boostStream?.cancel()
        if (fresh) {
            boostFilter = ActivityFilter(ActivitySport.OTHER)
            lastBoostFixAtElapsedMs = 0L
            lastBoostAccuracyM = null
        }
        val batchMs = if (screenOn) 0L else Boost.BATCH_SCREEN_OFF_MS
        // A batched fix is stamped when produced, so let it be that much older on arrival.
        filter.batchAllowanceMs = batchMs
        boostStream = locationSource.requestUpdates(
            FixRequest(
                intervalMs = Boost.INTERVAL_MS,
                minIntervalMs = Boost.INTERVAL_MS,
                maxDelayMs = maxOf(Boost.INTERVAL_MS, batchMs),
                accuracy = FixAccuracy.HIGH,
                gnssOnly = true,
            ),
            callbackLooper,
        ) { handleBoostFix(it) }
        boostArmedScreenOn = screenOn
        // Counted from arming, so the watchdog gives a cold chip a full minute.
        lastBoostFixAtElapsedMs = SystemClock.elapsedRealtime()
        if (boostStream == null) Log.e(TAG, "Could not arm ${locationSource.label} for Boost")
        else Log.i(TAG, "Boost stream armed (screenOn=$screenOn)")
    }

    /** Add the in-memory Boost tallies to [CaptureStats]: one preferences write per
     *  watchdog tick or stop, not one per fix. */
    private fun flushBoostStats() {
        boostSavedTally.getAndSet(0).takeIf { it > 0 }?.let { CaptureStats.bump(CaptureStats.Counter.BOOST_SAVED, it) }
        boostRejectedTally.getAndSet(0).takeIf { it > 0 }?.let { CaptureStats.bump(CaptureStats.Counter.BOOST_REJECTED, it) }
    }

    private fun stopBoost() {
        flushBoostStats()
        if (boostStream == null) return
        boostStream?.cancel()
        boostStream = null
        boostArmedScreenOn = null
        filter.batchAllowanceMs = 0L
        Log.i(TAG, "Boost stream stopped")
    }

    /**
     * One Boost fix, on the callback thread, in delivery order. Never a dwell point:
     * a fix that fails the gate is a gap, because at 1 Hz a re-stamped copy of the
     * previous position is a visible backward jump in a moving track.
     */
    private fun handleBoostFix(loc: android.location.Location) {
        val cfg = currentConfig ?: return
        if (isPaused || !cfg.boosting || cfg.recording) return
        // The end is enforced here too: the alarm can be late or denied, and this is the
        // one thing guaranteed to run while Boost is actually costing battery.
        if (!Boost.isActive(cfg.boostUntilMs, System.currentTimeMillis())) {
            requestBoostEnd(cfg.boostUntilMs)
            return
        }
        // The user's own "discard fixes worse than" still applies when it is the stricter one.
        if (loc.hasAccuracy() && loc.accuracy > cfg.maxAccuracyM) {
            boostRejectedTally.incrementAndGet()
            return
        }
        if (!boostFilter.accept(loc)) {
            boostRejectedTally.incrementAndGet()
            return
        }
        if (!filter.accept(loc)) return
        if (savePoint(loc, SaveSource.BOOST)) {
            lastBoostFixAtElapsedMs = SystemClock.elapsedRealtime()
            lastBoostAccuracyM = if (loc.hasAccuracy()) loc.accuracy else null
        }
    }

    /** Clear the stored Boost end if it is still [untilMs]; the config re-emits and
     *  capture goes back to normal. Asked once per end time. */
    private fun requestBoostEnd(untilMs: Long) {
        if (untilMs == 0L || boostEndRequestedFor == untilMs) return
        boostEndRequestedFor = untilMs
        Log.i(TAG, "Boost finished — back to normal tracking")
        scope.launch { prefs.clearBoostIfUntil(untilMs) }
    }

    /**
     * Arm the end-of-Boost alarm. A coroutine delay is frozen in Doze, which is exactly
     * where a screen-off Boost spends its time, so the end is a wall-clock exact alarm.
     * Its intent carries the end time it was armed for, so one left over from an earlier
     * Boost can never end a newer one.
     */
    private fun scheduleBoostEnd(untilMs: Long) {
        if (untilMs == Boost.UNTIL_STOPPED || untilMs <= 0L) { cancelBoostEnd(); return }
        val am = getSystemService(AlarmManager::class.java) ?: return
        val pi = boostEndPendingIntent(untilMs)
        val canExact = Build.VERSION.SDK_INT < Build.VERSION_CODES.S || am.canScheduleExactAlarms()
        try {
            if (canExact) am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, untilMs, pi)
            else am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, untilMs, pi)
        } catch (e: SecurityException) {
            Log.w(TAG, "Exact alarm denied for Boost end, falling back to inexact", e)
            am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, untilMs, pi)
        }
    }

    private fun cancelBoostEnd() {
        val am = getSystemService(AlarmManager::class.java) ?: return
        am.cancel(boostEndPendingIntent(0L))
    }

    private fun boostEndPendingIntent(untilMs: Long): PendingIntent {
        val intent = Intent(this, LocationTrackingService::class.java)
            .setAction(ACTION_BOOST_END)
            .putExtra(EXTRA_BOOST_UNTIL, untilMs)
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
            PendingIntent.getForegroundService(this, BOOST_END_REQUEST_CODE, intent, flags)
        else
            PendingIntent.getService(this, BOOST_END_REQUEST_CODE, intent, flags)
    }

    private fun observeRuntimePreferences() {
        syncPrefJob?.cancel()
        syncPrefJob = scope.launch {
            prefs.syncOnMobileData.collect { syncOnMobileData = it }
        }
    }

    // ── Location: alarm-driven discrete fix ───────────────────────────────────

    /** One cycle of the GPSLogger-style loop: wake → single fresh fix → save → schedule
     *  the next exact alarm. The exact alarm (not a continuous stream) is what carries
     *  the cadence through Doze. Reschedules even on a missed fix so the loop never dies. */
    private fun runFixCycle() {
        if (capturePaused) return
        val cfg = currentConfig ?: return
        // A stale alarm from before a recording or a Boost started: that stream owns
        // capture, and applyCapture re-anchors this cadence when it ends.
        if (cfg.recording || cfg.boosting) return
        if (fixInProgress) {
            // Normally the in-flight cycle reschedules; but if it wedged (a hung provider
            // callback the timeout somehow didn't unblock) the cadence would die silently.
            // After the acquisition budget elapses, force-reset and take over.
            val wedgedFor = System.currentTimeMillis() - fixCycleStartedAt
            if (wedgedFor <= FIX_ACQUISITION_TIMEOUT_MS + FIX_WAKELOCK_MARGIN_MS + 5_000L) return
            Log.w(TAG, "Fix cycle wedged for ${wedgedFor}ms — forcing reset")
            fixInProgress = false
        }
        // A stream that is supplying this interval's points needs no redundant (cold,
        // battery-costly) GPS request: just re-arm the alarm. Judged by what the stream
        // itself delivered, never by points this cycle saved, and gated on a stream being
        // genuinely armed, which is the whole point of streamArmed: the old flag was false
        // screen-off even though the stream was still running, so every alarm burst on top
        // of a healthy stream. If Doze really has suspended the stream, its evidence goes
        // stale within one window and the alarm takes over at its own cadence.
        val now = System.currentTimeMillis()
        val state = streamState(cfg, now)
        if (state == StreamState.COVERED) {
            CaptureStats.bump(CaptureStats.Counter.CYCLE_SKIPPED_FRESH)
            scheduleNextFix(streamDeadlineDelayMs(cfg, now))
            return
        }
        if (StreamRules.holdBurst(state, now, lastBurstAtMs, lastBurstSaved)) {
            CaptureStats.bump(CaptureStats.Counter.BURST_HELD)
            // Look again when the next burst is due, or sooner if the stream would by then
            // have gone silent, which is a different problem and gets a burst at once.
            val silentIn = StreamRules.delayUntilDeadline(
                now, lastStreamFixAtMs, streamDeadlineMs(cfg), alarmIntervalMs(cfg),
            )
            val burstIn = lastBurstAtMs + StreamRules.BURST_RETRY_MS - now
            scheduleNextFix(maxOf(minOf(silentIn, burstIn), MIN_NEXT_FIX_MS))
            return
        }
        fixInProgress = true
        fixCycleStartedAt = now
        // Time-boxed lock: covers the acquisition window and auto-releases if anything
        // interrupts the cycle, so it can never leak and pin the CPU between fixes. A no-op
        // when the pinned streaming lock is already held.
        acquireWakeLock(timeoutMs = FIX_ACQUISITION_TIMEOUT_MS + FIX_WAKELOCK_MARGIN_MS)
        scope.launch {
            var got = false
            var hadRawFix = false
            var covered = false
            try {
                // A batch that is merely late is not a stream that stopped. Ask for it before
                // spending a GPS burst, and before saving a point newer than everything in it.
                if (armedBatchMs > 0L) {
                    drainHeldFixes()
                    covered = streamState(cfg, System.currentTimeMillis()) == StreamState.COVERED
                }
                if (covered) return@launch
                val burstAt = System.currentTimeMillis()
                lastBurstAtMs = burstAt
                lastBurstSaved = false
                val loc = acquireBestFix(cfg)
                // Whether the CHIP produced anything, as distinct from whether we kept
                // it. Conflating the two is what drove the degrade: a fix rejected by
                // our own de-dup window says nothing about GPS health, but counted as a
                // miss all the same.
                hadRawFix = loc != null
                val accepted = loc?.takeIf { !capturePaused && filter.accept(it) }
                if (!capturePaused) {
                    got = saveOrDwell(accepted, cfg.maxAccuracyM, SaveSource.CYCLE)
                    // A dwell point is not a find: only a real fix moves this stamp.
                    lastBurstSaved = lastRealFixAtMs >= burstAt
                    if (!got) {
                        Log.d(TAG, "Fix cycle produced no usable point (null/filtered/imprecise)")
                        CaptureStats.bump(CaptureStats.Counter.CYCLE_MISS)
                        CaptureStats.bump(
                            if (hadRawFix) CaptureStats.Counter.CYCLE_FIX_FILTERED
                            else CaptureStats.Counter.CYCLE_NO_FIX
                        )
                    }
                }
            } catch (t: Throwable) {
                Log.e(TAG, "Fix cycle failed", t)
            } finally {
                if (!pinWakeLock) releaseWakeLock()  // keep the pinned lock while pinned
                fixInProgress = false
                // Only the chip returning nothing is a miss. A real save resets the
                // counter in savePoint (so points the *stream* delivers count too --
                // previously a phone capturing perfectly via the stream could sit
                // pinned at a high miss count forever, permanently degraded), and a
                // fabricated dwell point is neutral: it used to reset the counter,
                // which is what made the priority oscillate and the damage intermittent.
                if (!covered && !hadRawFix && !got) consecutiveMisses += 1
                // Re-arm from the *current* config so an interval change mid-cycle takes
                // effect on the next wake.
                if (!capturePaused) currentConfig?.let { c ->
                    val floor = alarmIntervalMs(c)
                    val nextMs = if (covered) {
                        streamDeadlineDelayMs(c, System.currentTimeMillis())
                    } else if (got) {
                        // Got a point: keep the cadence ~interval measured from the cycle
                        // *start* — so the time already spent acquiring the best fix counts
                        // toward the interval and points land every ~interval, not interval+budget.
                        val elapsed = System.currentTimeMillis() - fixCycleStartedAt
                        maxOf(floor - elapsed, MIN_NEXT_FIX_MS)
                    } else {
                        // No fix at all (cold GPS / no signal): retry sooner through the tiers.
                        //  1. Quick (4 s × 3): a brief GPS stall.
                        //  2. Medium (10 s × 3): chip warming up after Doze.
                        //  3. Floor: persistently unavailable; stop hammering the chip.
                        val base = when {
                            consecutiveMisses in 1..MAX_FAST_RETRIES -> FIX_RETRY_DELAY_MS
                            consecutiveMisses in (MAX_FAST_RETRIES + 1)..(MAX_FAST_RETRIES + MAX_MEDIUM_RETRIES) ->
                                MEDIUM_RETRY_DELAY_MS
                            else -> floor
                        }
                        // Never retry inside LocationFilter's de-dup window: such a retry
                        // is structurally incapable of producing an accepted fix, so it
                        // burned a GPS burst and incremented the miss counter again. At a
                        // 10s interval the window is 6s, which the 4s tier sat inside.
                        minOf(floor, maxOf(base, filter.dedupWindowMs() + 500L))
                    }
                    scheduleNextFix(nextMs)
                }
                updateNotification()
            }
        }
    }

    /** Pick the accuracy for a fix attempt, automatically degrading from HIGH to BALANCED
     *  after consecutive misses so network location fills indoor gaps. Only degrades the
     *  "auto" setting — explicit user choices ("high"/"balanced"/"low") are honoured exactly. */
    private fun accuracyForCurrentState(cfg: TrackingConfig): FixAccuracy {
        // Degrade so network/Wi-Fi location can supply a coarse fix and keep the cadence
        // rather than letting a slow GPS cold-start become a gap — but corroborated, and
        // not on a hair trigger. BALANCED frequently reports no Doppler at all, which
        // also disables DriftAnchor's speed-based release and freezes the adaptive-mode
        // speed, so dropping into it on two misses was expensive. Requiring that no real
        // fix has landed for a couple of cadences means a single cold start can't do it.
        val starved = System.currentTimeMillis() - lastRealFixAtMs > 2 * alarmIntervalMs(cfg)
        return if (cfg.priority == "auto" && consecutiveMisses >= DEGRADE_AFTER_MISSES && starved)
            FixAccuracy.BALANCED
        else accuracyFor(cfg.priority)
    }

    /** The user's GPS-priority setting as a source-neutral accuracy, so the same choice drives
     *  Play Services' `Priority` and the platform provider selection. */
    private fun accuracyFor(priority: String): FixAccuracy = when (priority) {
        "high"     -> FixAccuracy.HIGH
        "balanced" -> FixAccuracy.BALANCED
        "low"      -> FixAccuracy.LOW
        else       -> FixAccuracy.HIGH
    }

    /** Acquire the **best fix available this cycle** instead of taking the first one and
     *  discarding it if inaccurate. Streams fixes on the dedicated HandlerThread and keeps the
     *  most accurate one, stopping early when any of:
     *   - a fix meets the user's accuracy *target* (`cfg.maxAccuracyM`) — no need to do better;
     *   - accuracy has plateaued (no improvement for `ACQUIRE_STALL_MS` and we already have a
     *     fix) — the hardware can't do better here right now, so stop burning GPS;
     *   - the `budget` elapses (kept below the interval so we never run into the next fix).
     *  Returns the best fix collected (so a stationary indoor cycle logs its ~17m fix rather
     *  than gapping), or the last-known fix if literally nothing arrived. */
    @Suppress("MissingPermission")
    private suspend fun acquireBestFix(cfg: TrackingConfig): android.location.Location? {
        val accuracy = accuracyForCurrentState(cfg)
        lastCycleAccuracy = accuracy
        val fixCount = java.util.concurrent.atomic.AtomicInteger(0)
        lastCycleFixCount = 0
        val target = cfg.maxAccuracyM
        val budget = minOf(alarmIntervalMs(cfg), ACQUIRE_BUDGET_MAX_MS)
        val best = java.util.concurrent.atomic.AtomicReference<android.location.Location?>(null)
        // Seeded at 0, NOT at entry. Seeded at entry, the ACQUIRE_STALL_MS plateau
        // check below was already satisfied by the time the *first* fix arrived
        // whenever acquisition took longer than 3.5s (a cold chip, or a cycle that
        // waited behind main-thread work), so exactly the slowest cycles kept a
        // single fix -- usually the worst one -- and the burst's whole purpose was
        // defeated. "No improvement for 3.5s" can only be meaningful once there has
        // been an improvement to measure from, which is what the KDoc already claims.
        val lastImproveAt = java.util.concurrent.atomic.AtomicLong(0L)
        var stream: FixStream? = null
        try {
            withTimeoutOrNull(budget) {
                suspendCancellableCoroutine<Unit> { cont ->
                    // Zeros throughout: take every fix the chip can emit, unbatched. This burst
                    // wants the *best* fix of the cycle, not one per interval.
                    val request = FixRequest(
                        intervalMs = 0L,
                        minIntervalMs = 0L,
                        maxDelayMs = 0L,
                        accuracy = accuracy,
                    )
                    val armed = locationSource.requestUpdates(request, callbackLooper) { loc ->
                        lastCycleFixCount = fixCount.incrementAndGet()
                        val cur = best.get()
                        val better = cur == null ||
                            (loc.hasAccuracy() && (!cur.hasAccuracy() || loc.accuracy < cur.accuracy))
                        if (better) {
                            best.set(loc)
                            lastImproveAt.set(SystemClock.elapsedRealtime())
                        }
                        // Good enough — stop now.
                        if (loc.hasAccuracy() && loc.accuracy <= target) {
                            if (cont.isActive) cont.resume(Unit)
                        // Plateaued — the hardware isn't improving, don't keep the GPS on.
                        } else if (best.get() != null && lastImproveAt.get() != 0L &&
                            SystemClock.elapsedRealtime() - lastImproveAt.get() >= ACQUIRE_STALL_MS
                        ) {
                            if (cont.isActive) cont.resume(Unit)
                        }
                    }
                    // Assigned before the block returns, and suspendCancellableCoroutine always
                    // runs its block to completion before the coroutine proceeds — so `finally`
                    // below can never miss an armed stream, even if a fix resumes us mid-block.
                    stream = armed
                    if (armed == null) {
                        Log.e(TAG, "Could not arm ${locationSource.label} for a fix")
                        if (cont.isActive) cont.resume(Unit)
                    }
                    cont.invokeOnCancellation { /* stream stopped in finally */ }
                }
            }
        } catch (t: Throwable) {
            Log.e(TAG, "Best-fix acquisition failed", t)
        } finally {
            stream?.cancel()
        }
        val got = best.get()
        if (got != null) return got
        // Nothing arrived in the budget (cold GPS). Fall back to the last-known fix so a
        // recent point still anchors the cadence — the LocationFilter rejects it if it's
        // actually stale or a duplicate, so this can only *help* never *backdate*.
        return runCatching {
            withTimeoutOrNull(2_000L) {
                suspendCancellableCoroutine<android.location.Location?> { cont ->
                    locationSource.lastKnown { if (cont.isActive) cont.resume(it) }
                }
            }
        }.getOrNull()
    }

    /** Build a dwell point: the last known position with a new time and zero speed, so a
     *  stationary device keeps logging one point per interval even when the provider won't
     *  produce a usable fix. Passes the LocationFilter (newer timestamp, zero displacement,
     *  so no teleport/dup).
     *
     *  [standsInFor] is the inaccurate fix this point replaces, and the point takes *its*
     *  time. Stamped "now" instead, a substitute made part-way through a batched delivery
     *  is newer than every fix still waiting behind it, and the filter then rejects the
     *  whole rest of the batch as older: one bad fix a minute left one point a minute.
     *  Null when nothing arrived at all, which only the alarm cycle can say; that is now. */
    private fun dwellPointFrom(
        last: android.location.Location,
        standsInFor: android.location.Location?,
    ): android.location.Location =
        android.location.Location(last.provider ?: "dwell").apply {
            latitude = last.latitude
            longitude = last.longitude
            if (last.hasAccuracy()) accuracy = last.accuracy
            if (last.hasAltitude()) altitude = last.altitude
            speed = 0f
            time = standsInFor?.time ?: System.currentTimeMillis()
            elapsedRealtimeNanos = standsInFor?.elapsedRealtimeNanos ?: SystemClock.elapsedRealtimeNanos()
        }

    /** Accuracy gate + dwell fallback shared by every fresh-fix capture path. [loc] must
     *  already have passed [LocationFilter.accept] (or be null, meaning none arrived /
     *  was rejected this round). A fix worse than [maxAccuracyM] is discarded — matching
     *  "Discard fixes worse than" in Settings — but substituted with a dwell point (last
     *  known position, re-stamped now) when one is recent enough, so discarding a bad fix
     *  doesn't open a gap whenever a fallback is available. Returns whether a point was
     *  saved. */
    private fun saveOrDwell(
        loc: android.location.Location?,
        maxAccuracyM: Float?,
        source: SaveSource,
    ): Boolean {
        if (loc != null && (maxAccuracyM == null || !loc.hasAccuracy() || loc.accuracy <= maxAccuracyM)) {
            // savePoint can now decline: it re-checks the filter under captureLock, so a
            // fix another thread beat us to is reported as not-saved rather than counted
            // as a success it never was.
            return savePoint(loc, source)
        }
        if (loc != null) {
            Log.d(TAG, "Discarded fix acc=${loc.accuracy}m > ${maxAccuracyM}m target")
            CaptureStats.bump(CaptureStats.Counter.ACCURACY_DISCARD)
        }
        // Measured from the last *real* fix, not the last saved point: a dwell save used to
        // refresh the clock it is checked against, so the 10-minute ceiling never expired and
        // a long outage produced an endless fabricated stationary track instead of an honest gap.
        val last = lastAcceptedLocation
        if (last != null && System.currentTimeMillis() - lastRealFixAtMs < DWELL_MAX_AGE_MS) {
            // Only a stream fix lends its time. A cycle's rejected fix may be a cached one
            // from well before this interval, and the cycle's job is a point for now.
            val dwell = dwellPointFrom(last, loc.takeIf { source == SaveSource.STREAM })
            if (filter.accept(dwell) && savePoint(dwell, SaveSource.DWELL)) {
                Log.d(TAG, "Logged dwell point (no usable fresh fix this cycle)")
                return true
            }
        }
        return false
    }

    /** Schedule the next discrete fix via an exact, Doze-piercing alarm targeting this
     *  service directly (the GPSLogger pattern). `setExactAndAllowWhileIdle` fires even in
     *  deep Doze, and on time when the app is battery-optimization-exempt. Also (re)arms a
     *  catch-up alarm at [CATCHUP_MULTIPLIER]× the interval — a second, independent
     *  Doze-piercing wake that recovers the cadence within 3× if this primary alarm is ever
     *  dropped or the service is killed, instead of waiting for the 15-min heartbeat. */
    private fun scheduleNextFix(intervalMs: Long) {
        scheduleFixAlarm(FIX_ALARM_REQUEST_CODE, intervalMs)
        val cfg = currentConfig
        // Never sooner than twice the primary delay, so a relaxed primary isn't pre-empted
        // by a catch-up sized for the tight cadence.
        val catchupMs = maxOf((cfg?.let { alarmIntervalMs(it) } ?: intervalMs) * CATCHUP_MULTIPLIER, intervalMs * 2)
        scheduleFixAlarm(FIX_CATCHUP_REQUEST_CODE, catchupMs)
    }

    private fun scheduleFixAlarm(requestCode: Int, delayMs: Long) {
        val am = getSystemService(AlarmManager::class.java) ?: return
        val triggerAt = SystemClock.elapsedRealtime() + delayMs
        val pi = fixPendingIntent(requestCode)
        val canExact = Build.VERSION.SDK_INT < Build.VERSION_CODES.S || am.canScheduleExactAlarms()
        // Without exact alarms the OS throttles allow-while-idle wakes to roughly one per
        // 9–15 min in Doze — a large, recurring gap with no other symptom. Record it so
        // Diagnostics and the notification can name the cause instead of it being invisible.
        CaptureStats.exactAlarmsDenied = !canExact
        try {
            if (canExact) am.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, pi)
            else am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, pi)
        } catch (e: SecurityException) {
            Log.w(TAG, "Exact alarm denied, falling back to inexact", e)
            CaptureStats.exactAlarmsDenied = true
            am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, pi)
        }
    }

    /** The stream's state right now, for [cfg]'s cadence. */
    private fun streamState(cfg: TrackingConfig, nowMs: Long): StreamState = StreamRules.state(
        nowMs = nowMs,
        armed = SKIP_ON_STREAM_FRESHNESS && streamArmed,
        armedAtMs = streamArmedAtMs,
        lastFixMs = lastStreamFixAtMs,
        lastStreamSaveMs = lastStreamSaveAtMs,
        lastSaveMs = lastAcceptedAtMs,
        intervalMs = effectiveIntervalMs(cfg),
        batchMs = armedBatchMs,
    )

    private fun streamDeadlineMs(cfg: TrackingConfig): Long =
        StreamRules.deadlineMs(alarmIntervalMs(cfg), effectiveIntervalMs(cfg), armedBatchMs)

    /** Time from [nowMs] until the stream's newest evidence goes stale. */
    private fun streamDeadlineDelayMs(cfg: TrackingConfig, nowMs: Long): Long =
        maxOf(
            StreamRules.delayUntilDeadline(
                nowMs, maxOf(lastStreamSaveAtMs, streamArmedAtMs), streamDeadlineMs(cfg), alarmIntervalMs(cfg),
            ),
            MIN_NEXT_FIX_MS,
        )

    /** The dead man's switch: a stream point just landed, so push the backup alarm out to
     *  [streamDeadlineMs] from now. Without this the alarm woke the phone every 15 s screen-off
     *  only to find the stream fresh, and each of those wakes restarted the service and
     *  rebuilt the notification through `startForeground`. Skipped while a fix cycle is
     *  running (it reschedules itself) and outside ordinary all-day capture. */
    private fun pushBackupAlarm() {
        if (!SKIP_ON_STREAM_FRESHNESS || !streamArmed || fixInProgress || capturePaused) return
        val cfg = currentConfig ?: return
        if (cfg.recording || cfg.boosting) return
        val now = SystemClock.elapsedRealtime()
        if (now - lastBackupRearmAtMs < BACKUP_REARM_MIN_GAP_MS) return
        lastBackupRearmAtMs = now
        scheduleNextFix(streamDeadlineMs(cfg))
    }

    private fun cancelNextFix() {
        val am = getSystemService(AlarmManager::class.java) ?: return
        am.cancel(fixPendingIntent(FIX_ALARM_REQUEST_CODE))
        am.cancel(fixPendingIntent(FIX_CATCHUP_REQUEST_CODE))
    }

    private fun fixPendingIntent(requestCode: Int): PendingIntent {
        val intent = Intent(this, LocationTrackingService::class.java).setAction(ACTION_TAKE_FIX)
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
            PendingIntent.getForegroundService(this, requestCode, intent, flags)
        else
            PendingIntent.getService(this, requestCode, intent, flags)
    }

    // ── Location: continuous stream (short intervals only) ─────────────────────

    @Suppress("MissingPermission")
    private fun startLocationUpdates(cfg: TrackingConfig) {
        stopLocationUpdates()
        // Set before arming so the first batch isn't judged against the unbatched age limit.
        val batchMs = streamBatchMs(cfg)
        filter.batchAllowanceMs = batchMs
        streamArmedAtMs = System.currentTimeMillis()
        locationStream = locationSource.requestUpdates(buildRequest(cfg), callbackLooper) { loc ->
            if (!capturePaused) {
                deliveryWork.begin()
                if (streamFixes.trySend(StreamItem.Fix(loc)).isFailure) deliveryWork.end()
            }
        }
        streamArmed = locationStream != null
        // What the provider will really do: the platform source holds nothing back when it
        // merges several providers, and waiting out a window that isn't there would only
        // make a stopped stream slower to notice.
        armedBatchMs = locationStream?.batchMs ?: 0L
        batchGuard.armed(streamArmedAtMs, captureIntervalMs(cfg), armedBatchMs)
        filter.batchAllowanceMs = armedBatchMs
        if (locationStream == null) {
            Log.e(TAG, "Could not arm the ${locationSource.label} stream — relying on the alarm cadence")
        }
    }

    private fun stopLocationUpdates() {
        streamArmed = false
        armedBatchMs = 0L
        locationStream?.cancel()
        locationStream = null
    }

    /** Grab the last known fix immediately so the first point doesn't wait a full interval. */
    @Suppress("MissingPermission")
    private fun seedLastLocation() {
        locationSource.lastKnown { loc ->
            if (loc != null && !capturePaused && filter.accept(loc)) {
                val maxAcc = currentConfig?.maxAccuracyM
                scope.launch { saveOrDwell(loc, maxAcc, SaveSource.SEED) }
            }
        }
    }

    /** How long the provider may hold fixes before delivering them. 0 = deliver as produced.
     *  Screen-off only: with the screen on the wake lock already pins the CPU, so batching
     *  would just delay the live view for no saving. */
    private fun streamBatchMs(cfg: TrackingConfig): Long =
        if (BATCH_SCREEN_OFF_STREAM && batchGuard.mayBatch(System.currentTimeMillis()))
            StreamRules.batchMs(screenOn, captureIntervalMs(cfg))
        else 0L

    private fun buildRequest(cfg: TrackingConfig): FixRequest {
        val intervalMs = captureIntervalMs(cfg)
        // One fix per interval, on time, regardless of movement:
        //  - minUpdateInterval == interval: the provider's default floor, so it won't
        //    deliver (and burn battery on) extra sub-interval fixes.
        //  - maxUpdateDelay == interval: no batching, deliver each fix as produced.
        //  - minUpdateDistance 0 (applied by the source): never gate delivery on
        //    displacement — stationary still logs every interval (those stacked dots are
        //    the dwell feature).
        //  - don't wait for an "accurate" fix; take what comes.
        return FixRequest(
            intervalMs = intervalMs,
            minIntervalMs = intervalMs,
            // Screen-off the provider may batch (see streamBatchMs); the fixes still
            // come at intervalMs, only their delivery to us is grouped.
            maxDelayMs = maxOf(intervalMs, streamBatchMs(cfg)),
            accuracy = accuracyFor(cfg.priority),
        )
    }

    /** Continuous-stream watchdog: re-arm the live stream if fixes stall while it's running.
     *  It only applies while [pinWakeLock] (screen-on) — screen-off the exact-alarm cadence
     *  carries everything, and coroutine delay() is frozen in Doze anyway. The interval-scaled
     *  catch-up alarm + the 15-min heartbeat are the deep-Doze liveness checks. */
    private fun startWatchdog() {
        watchdogJob?.cancel()
        watchdogJob = scope.launch {
            while (isActive) {
                delay(WATCHDOG_CHECK_MS)
                // captureLive: a Boost running through a hand-off still needs its end and
                // stall checks below.
                if (!captureLive) continue
                // Safety valve for a recording the user forgot to stop. It has to live
                // here, not only in the config transform: that transform re-runs only
                // when one of the prefs emits, so a ride left running overnight would
                // never re-evaluate its own age.
                val act = currentConfig?.activity
                if (act != null) {
                    if (act.activeMs() >= ACTIVITY_MAX_MS) {
                        Log.w(TAG, "Recording exceeded ${ACTIVITY_MAX_MS}ms — auto-stopping")
                        runCatching { ActivityCoordinator.stop(applicationContext, prefs) }
                    } else if (screenOn && recorder.active) {
                        // Screen-on the stream delivers every second, so a minute of
                        // silence means it died (a provider hiccup). Screen-off fixes
                        // arrive in batches, and silence there proves nothing.
                        val last = recorder.lastFixAtElapsedMs
                        if (last != 0L && SystemClock.elapsedRealtime() - last > ActivityRecorder.STALL_MS) {
                            Log.w(TAG, "Watchdog: recording stream silent — re-arming")
                            recorder.start(act, screenOn, force = true)
                        }
                    }
                    updateNotification()
                    continue
                }
                flushBoostStats()
                val boostCfg = currentConfig
                if (boostCfg != null && boostCfg.boosting && !isPaused) {
                    if (!Boost.isActive(boostCfg.boostUntilMs, System.currentTimeMillis())) {
                        requestBoostEnd(boostCfg.boostUntilMs)
                    } else if (screenOn && boostStream != null &&
                        SystemClock.elapsedRealtime() - lastBoostFixAtElapsedMs > Boost.STALL_MS) {
                        // Screen-on fixes come every second, so a silent minute means the
                        // stream died. Screen-off they come in batches; silence proves nothing.
                        Log.w(TAG, "Watchdog: Boost stream silent — re-arming")
                        startBoost(screenOn, force = true)
                    }
                    updateNotification()
                    continue
                }
                updateNotification()
                if (!pinWakeLock) continue
                val cfg = currentConfig ?: continue
                val staleThreshold = maxOf(cfg.intervalMs * 4, 90_000L)
                val sinceLast = System.currentTimeMillis() - lastAcceptedAtMs
                if (lastAcceptedAtMs == 0L || sinceLast > staleThreshold) {
                    Log.w(TAG, "Watchdog: no fix for ${sinceLast}ms — re-arming location updates")
                    captureGate.withLock {
                        // The mode may have changed while waiting for the gate.
                        if (pinWakeLock && !capturePaused) startLocationUpdates(cfg)
                    }
                    seedLastLocation()
                }
            }
        }
    }

    /**
     * The single consumer of [pointWrites]: everything that touches disk or the
     * network scheduler, moved off the capture path. One consumer keeps insertion
     * order, so PointDao's monotonic-id cursors are unaffected.
     */
    private fun startStreamConsumer() {
        if (streamJob != null) return
        streamJob = scope.launch {
            for (item in streamFixes) {
                val loc = when (item) {
                    is StreamItem.Fix -> item.loc
                    is StreamItem.Marker -> { item.handled.complete(Unit); continue }
                }
                runCatching {
                    val now = System.currentTimeMillis()
                    CaptureStats.bump(CaptureStats.Counter.STREAM_FIXES)
                    if (StreamRules.isNewDelivery(now, lastStreamFixAtMs)) {
                        CaptureStats.bump(CaptureStats.Counter.STREAM_DELIVERIES)
                    }
                    lastStreamFixAtMs = now
                    if (capturePaused) return@runCatching
                    if (batchGuard.onFix(loc.time, now)) {
                        Log.w(TAG, "Batches bring too few fixes — back to delivering each one")
                        CaptureStats.bump(CaptureStats.Counter.BATCH_FALLBACK)
                        applyCapture()
                    } else if (!screenOn && batchGuard.retryDue(now)) {
                        applyCapture()
                    }
                    val maxAcc = currentConfig?.maxAccuracyM
                    val saved = if (filter.isBehind(loc)) saveLate(loc, maxAcc)
                    else filter.accept(loc) && saveOrDwell(loc, maxAcc, SaveSource.STREAM)
                    if (saved) {
                        lastStreamSaveAtMs = System.currentTimeMillis()
                        pushBackupAlarm()
                    }
                }.onFailure { Log.e(TAG, "Stream fix failed", it) }
                deliveryWork.end()  // its row, if any, is counted by enqueueWrite
            }
        }
    }

    private fun startPointWriter() {
        if (writerJob != null) return
        writerJob = scope.launch {
            for (first in pointWrites) {
                // Take whatever else is already queued so a batched delivery lands in one
                // transaction, one CSV open and one upload check instead of N of each.
                // Nothing waits for more to arrive, so there is no added delay and no
                // window in which a buffered point could be lost.
                val group = ArrayList<PendingWrite>().apply { add(first) }
                while (true) {
                    val next = pointWrites.tryReceive().getOrNull() ?: break
                    group.add(next)
                }
                runCatching { persistPoints(group) }
                    .onFailure { Log.e(TAG, "Point write failed", it) }
                deliveryWork.end(group.size)
            }
        }
    }

    /**
     * The single consumer of [cellScans].
     *
     * A cell scan is several binder calls plus, on API 29+, an async callback with
     * a timeout — strictly more expensive than the battery read that already sits
     * outside [captureLock] for exactly this reason. Running it on the capture path
     * would reproduce the failure the point writer exists to prevent: slow work
     * widening the window in which arriving fixes are judged against stale filter
     * state and rejected outright.
     */
    private fun startCellScanner() {
        if (cellScanJob != null) return
        cellScanJob = scope.launch {
            for (req in cellScans) {
                runCatching {
                    val samples = CellScanner.scan(
                        applicationContext, req.latitude, req.longitude,
                        req.accuracy, req.timestampMs,
                    )
                    if (samples.isNotEmpty()) {
                        db.cellDao().insertAll(samples)
                        // Bumped where the rows actually land, so this counter
                        // is directly comparable to what the server reports.
                        CaptureStats.bump(CaptureStats.Counter.CELL_RECORDED, samples.size)
                    }
                }.onFailure { Log.e(TAG, "Cell scan failed", it) }
            }
        }
    }

    private suspend fun persistPoint(w: PendingWrite) = persistPoints(listOf(w))

    private suspend fun persistPoints(writes: List<PendingWrite>) {
        db.pointDao().insertAll(writes.map { it.point })
        runCatching { CsvPointLogger.appendPoints(applicationContext, writes.map { it.point to it.csv }) }
            .onFailure { Log.e(TAG, "Failed to append point CSV", it) }
        maybeScheduleUpload()
    }

    /** Upload scheduling, formerly the tail of [savePoint]. */
    private suspend fun maybeScheduleUpload() {
        val now = System.currentTimeMillis()
        val minGapMs = if (screenOn) UPLOAD_SCHEDULE_MIN_INTERVAL_MS else UPLOAD_SCREEN_OFF_INTERVAL_MS
        val reachedTimeThreshold = now - lastUploadScheduleAt >= minGapMs
        val unsynced = db.pointDao().unsyncedCount()
        // The two point-count triggers assume one point per 10–30 s. Boost writes one a
        // second, so they would fire on every write: an enqueue per second, and a REPLACE
        // every minute that cancels the healthy upload already in flight. While boosting,
        // upload on the minute and leave the stuck check to the time-based signal alone.
        // Screen-off they are off too: at a 10 s interval the batch trigger would fire every
        // 100 s and undo the longer screen-off gap, and a normal screen-off batch (~30
        // points at 10 s) would sit close to the stuck ceiling.
        val boosting = currentConfig?.boosting == true
        val countTriggers = !boosting && screenOn
        val shouldSchedule = reachedTimeThreshold || (countTriggers && unsynced >= UPLOAD_BATCH_TRIGGER_COUNT)
        if (!shouldSchedule) return
        lastUploadScheduleAt = now
        // Detect a wedged uploader and break it with REPLACE; a KEEP enqueue is
        // silently dropped while a prior job sleeps in WorkManager's exponential
        // backoff, which strands captured points for many minutes after signal
        // returns (the "nothing uploaded for ages while driving" gap). The primary
        // signal is time-based — a non-empty backlog plus no *successful* delivery
        // for UPLOAD_STUCK_AGE_MS — so recovery fires in ~2 min at any interval,
        // not after ~20 min of points pile up. The point count stays as a backstop.
        // Gated on the time threshold so REPLACE recurs at most once per cycle and
        // never interrupts a healthy in-flight flush (which clears in well under it).
        val lastSyncAt = prefs.lastSyncTime.first()
        val lastSyncOk = prefs.lastSyncSuccess.first()
        val deliveryStale = unsynced > 0 &&
            (lastSyncAt == 0L || (!lastSyncOk && now - lastSyncAt >= UPLOAD_STUCK_AGE_MS))
        val backloggedStuck = reachedTimeThreshold &&
            (deliveryStale || (countTriggers && unsynced >= UPLOAD_STUCK_THRESHOLD))
        UploadWorker.scheduleNow(applicationContext, syncOnMobileData, replace = backloggedStuck)
    }

    /**
     * Persist one point. [isDwell] marks a synthetic re-stamp of the last known position
     * rather than a real fix — it must not refresh [lastRealFixAtMs] (or the dwell window
     * below could never expire and an outage would fabricate a parked track forever), and it
     * skips the drift anchor entirely: it already sits at the last position, and its
     * synthetic `speed = 0f` would otherwise let an outage *while moving* plant a false
     * stationary anchor.
     */
    private fun savePoint(rawLoc: android.location.Location, source: SaveSource): Boolean {
        val isDwell = source == SaveSource.DWELL
        val battery = batteryPct()  // a binder call, so outside captureLock
        var stillChanged = false

        synchronized(captureLock) {
            // Re-check under the lock. The caller's accept() happened outside it, so a
            // concurrent save may have committed in between; without this the de-dup
            // window could be bypassed and two points land for one instant.
            if (!filter.accept(rawLoc)) {
                CaptureStats.bump(CaptureStats.Counter.RACE_DROP)
                return false
            }
            // Suppress stationary GPS drift: while parked, snap the wandering fix back onto a
            // stable anchor (speed 0). Pass-through when disabled or genuinely moving.
            // Boost's 1 Hz fixes have their own anchor, with streaks sized for that cadence.
            val anchor = if (source == SaveSource.BOOST) boostAnchor else driftAnchor
            val loc = if (anchor.enabled && !isDwell) anchor.resolve(rawLoc) else rawLoc

            // Speed implied by how far we actually moved since the last accepted fix —
            // a sanity check against GPS speed glitches. lastAcceptedLocation is still
            // the *previous* fix here (it's advanced to `loc` after this point is built).
            val movedSpeed: Float? = lastAcceptedLocation?.let { prev ->
                val dtSec = (loc.time - prev.time) / 1000.0
                if (dtSec > 0) (loc.distanceTo(prev) / dtSec).toFloat() else null
            }
            val point = pointFrom(loc, movedSpeed, battery)
            // Advance the filter and the cadence stamps FIRST, then hand the row to the
            // writer. Committing after the insert meant a slow database widened the
            // window in which arriving fixes were judged against stale state and thrown
            // away. Commit still happens only for points we keep: there is no early
            // return between here and the trySend below, so every commit is matched by
            // exactly one enqueued write.
            filter.commit(loc)
            if (source == SaveSource.BOOST) boostSavedTally.incrementAndGet()
            else CaptureStats.bump(if (isDwell) CaptureStats.Counter.DWELL else CaptureStats.Counter.SAVED)
            lastAcceptedLocation = loc
            lastAcceptedAtMs = System.currentTimeMillis()
            if (!isDwell) {
                lastRealFixAtMs = lastAcceptedAtMs
                // point.speed is already cleaned (jitter-dropped, spike-corrected)
                // above — exactly the value adaptive-interval mode should trust,
                // not the raw Doppler reading.
                lastFixSpeedMps = point.speed ?: 0f
                // A real point is proof the chip is healthy, wherever it came from.
                consecutiveMisses = 0
                stillChanged = updateStillness(loc, lastAcceptedAtMs)
            }
            enqueueWrite(point, source)
            // Offered, not taken: trySend on a conflated channel is non-blocking
            // and allocation-light, and the scanner decides on its own clock
            // whether this position is worth a reading.
            if (currentConfig?.cellLogging == true && !isDwell &&
                System.currentTimeMillis() - loc.time < CELL_MAX_FIX_AGE_MS) {
                cellScans.trySend(
                    CellScanRequest(loc.latitude, loc.longitude, loc.accuracy, loc.time)
                )
            }
            Log.d(TAG, "Saved ${loc.latitude},${loc.longitude} acc=${loc.accuracy}m")
        }
        // Re-arm stream + alarm at the new cadence, outside captureLock (applyCapture
        // seeds a fix, which comes back through here).
        if (stillChanged) {
            val cfg = currentConfig
            if (cfg != null && cfg.slowWhenStill && !cfg.recording && !cfg.boosting && !capturePaused) {
                Log.i(TAG, "Still state → ${if (stillParked) "parked" else "moving"}; re-selecting capture")
                applyCapture()
            }
        }
        updateNotification()
        return true
    }

    /**
     * Save a stream fix that arrived after a newer point was already saved: a batch that
     * reached us late. It only fills a hole ([LocationFilter.acceptLate]). Everything that
     * follows the *newest* point (the filter's window, the drift anchor, the still tracker,
     * the "last fix" stamps, cell readings) is left alone, so it can never run backwards.
     */
    private fun saveLate(loc: android.location.Location, maxAccuracyM: Float?): Boolean {
        if (maxAccuracyM != null && loc.hasAccuracy() && loc.accuracy > maxAccuracyM) {
            CaptureStats.bump(CaptureStats.Counter.ACCURACY_DISCARD)
            return false
        }
        val battery = batteryPct()
        synchronized(captureLock) {
            if (!filter.acceptLate(loc)) return false
            filter.commitLate(loc)
            CaptureStats.bump(CaptureStats.Counter.SAVED)
            CaptureStats.bump(CaptureStats.Counter.LATE_SAVED)
            enqueueWrite(pointFrom(loc, movedSpeed = null, battery), SaveSource.STREAM)
        }
        return true
    }

    /** Battery level, read at most every [BATTERY_READ_MAX_AGE_MS] since it is a binder call. */
    private fun batteryPct(): Int? {
        val nowMs = System.currentTimeMillis()
        if (lastBatteryAtMs == 0L || nowMs - lastBatteryAtMs >= BATTERY_READ_MAX_AGE_MS) {
            val bm = getSystemService(Context.BATTERY_SERVICE) as BatteryManager
            lastBatteryPct = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
                .takeIf { it >= 0 }
            lastBatteryAtMs = nowMs
        }
        return lastBatteryPct
    }

    /** The row for [loc]. [movedSpeed] is the speed its distance from the previous point
     *  implies, when that is known. */
    private fun pointFrom(loc: android.location.Location, movedSpeed: Float?, battery: Int?) = CachedPoint(
        latitude  = loc.latitude,
        longitude = loc.longitude,
        accuracy  = if (loc.hasAccuracy()) loc.accuracy else null,
        altitude  = if (loc.hasAltitude()) loc.altitude else null,
        speed     = when {
            !loc.hasSpeed()                    -> null
            loc.speed < MIN_LOGGED_SPEED_MPS   -> 0f   // stationary: drop GPS jitter speed
            // Reported speed dwarfs what our displacement supports → sensor
            // glitch (e.g. "walking but 20 mph"); use the displacement speed.
            movedSpeed != null &&
                loc.speed > movedSpeed * SPEED_SPIKE_FACTOR &&
                loc.speed - movedSpeed > SPEED_SPIKE_MIN_DELTA_MPS -> movedSpeed
            else                               -> loc.speed
        },
        battery   = battery,
        timestamp = loc.time,
        provider  = loc.provider,
    )

    /** Hand a finished row to the writer (see [pointWrites]). */
    private fun enqueueWrite(point: CachedPoint, source: SaveSource) {
        deliveryWork.begin()
        val queued = pointWrites.trySend(
            PendingWrite(
                point,
                CsvPointLogger.SaveContext(
                    source = source.csv,
                    fixAccuracy = if (source == SaveSource.CYCLE) lastCycleAccuracy?.name?.lowercase().orEmpty() else "",
                    consecutiveMisses = consecutiveMisses,
                    streaming = streamArmed,
                    screenOn = screenOn,
                    // Recordings never pass through this queue (ActivityRecorder
                    // owns capture then); the column is kept for the CSV format.
                    recording = false,
                    fixCount = if (source == SaveSource.CYCLE) lastCycleFixCount else 0,
                ),
            )
        )
        if (queued.isFailure) deliveryWork.end()
    }

    // ── Notification ───────────────────────────────────────────────────────

    private fun buildNotification(): Notification {
        val openIntent = PendingIntent.getActivity(this, 0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)

        // Stop from the notification opens the app to a confirmation dialog rather
        // than stopping silently — stopping turns off a lot of machinery, so it's
        // gated behind an explicit "yes" the same way the in-app button is.
        val stopIntent = PendingIntent.getActivity(this, 3,
            Intent(this, MainActivity::class.java).apply {
                action = MainActivity.ACTION_CONFIRM_STOP
                putExtra(MainActivity.EXTRA_CONFIRM_STOP, true)
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)

        val toggleIntent = if (isPaused) {
            PendingIntent.getService(this, 2,
                Intent(this, LocationTrackingService::class.java).apply { action = ACTION_RESUME },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        } else {
            PendingIntent.getService(this, 2,
                Intent(this, LocationTrackingService::class.java).apply { action = ACTION_PAUSE },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        }

        val body = notificationBody()
        return NotificationCompat.Builder(this, RoamlyApp.CHANNEL_TRACKING)
            .setContentTitle(if (isPaused) "Roamly paused" else "Roamly tracking")
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setSmallIcon(R.drawable.ic_roamly_mark)
            .setContentIntent(openIntent)
            .addAction(
                if (isPaused) android.R.drawable.ic_media_play else android.R.drawable.ic_media_pause,
                if (isPaused) "Resume" else "Pause",
                toggleIntent
            )
            .addAction(android.R.drawable.ic_delete, "Stop", stopIntent)
            .setOngoing(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setSilent(true)
            .build()
    }

    private fun notificationBody(): String {
        // Surface the make-or-break setting right in the ongoing notification: without the
        // battery-optimization exemption, Doze produces the multi-minute gaps this whole
        // service is built to avoid.
        val batteryWarn = if (!TrackingCoordinator.isIgnoringBatteryOptimizations(this))
            "\n⚠ Battery optimization on — tracking may have gaps" else ""
        // The other silent gap source: without exact alarms the Doze cadence collapses to
        // one wake every 9–15 minutes, and nothing else about the app looks wrong.
        val alarmWarn = if (CaptureStats.exactAlarmsDenied)
            "\n⚠ Exact alarms denied — Doze cadence limited to ~15 min" else ""
        val warn = batteryWarn + alarmWarn
        if (isPaused) return "Tracking is paused$warn"
        if (handoffPaused) return "Roamly Tracker is recording — phone GPS resting$warn"
        currentConfig?.activity?.let { act ->
            val mins = (act.activeMs() / 60_000L).coerceAtLeast(0)
            val gps = recorder.lastAccuracyM?.let { " · GPS ±${it.toInt()}m" }
                ?: " · waiting for GPS"
            return "Recording ${act.kind} · ${mins}m$gps$warn"
        }
        currentConfig?.takeIf { it.boosting }?.let { cfg ->
            val left = Boost.remainingLabel(cfg.boostUntilMs, System.currentTimeMillis())
                ?.let { " · $it" } ?: " · until you end it"
            val gps = lastBoostAccuracyM?.let { " · GPS ±${it.toInt()}m" } ?: " · waiting for GPS"
            return "Boost: a point every second$left$gps$warn"
        }
        val loc = lastAcceptedLocation ?: return "Waiting for the next fix$warn"
        val ageSec = ((System.currentTimeMillis() - lastAcceptedAtMs) / 1000L).coerceAtLeast(0)
        val accuracy = if (loc.hasAccuracy()) "${loc.accuracy.toInt()}m" else "unknown accuracy"
        val age = when {
            ageSec < 60 -> "${ageSec}s ago"
            ageSec < 3600 -> "${ageSec / 60}m ago"
            else -> "${ageSec / 3600}h ago"
        }
        return "Last fix $age · $accuracy$warn"
    }

    /** [force] bypasses the throttle for a state change the user must see at once
     *  (pause, resume, a recording starting or stopping). */
    private fun updateNotification(force: Boolean = false) {
        val now = SystemClock.elapsedRealtime()
        val floor = when {
            currentConfig?.let { it.recording || it.boosting } == true -> NOTIFY_RECORDING_MIN_INTERVAL_MS
            !screenOn -> NOTIFY_SCREEN_OFF_MIN_INTERVAL_MS
            else -> NOTIFY_MIN_INTERVAL_MS
        }
        if (!force && now - lastNotifyAtMs < floor) return
        lastNotifyAtMs = now
        getSystemService(NotificationManager::class.java)
            .notify(NOTIFICATION_ID, buildNotification())
    }

    companion object {
        /**
         * Start (or refresh) the tracker. Guarded because on Android 12+ starting a
         * foreground service from the background throws unless the caller is exempt
         * (exact alarm, boot, or battery-optimization allowlist). The Doze heartbeat
         * alarm IS exempt and is the reliable restart path; other callers degrade
         * gracefully instead of crashing if a particular start is disallowed.
         */
        fun start(context: Context) {
            runCatching {
                ContextCompat.startForegroundService(context, Intent(context, LocationTrackingService::class.java))
            }.onFailure { Log.w(TAG, "startForegroundService blocked (will retry via heartbeat)", it) }
        }

        fun stop(context: Context) {
            runCatching {
                context.startService(Intent(context, LocationTrackingService::class.java).apply { action = ACTION_STOP })
            }.onFailure { Log.w(TAG, "stop failed", it) }
        }
    }
}
