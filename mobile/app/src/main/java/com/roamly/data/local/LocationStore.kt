package com.roamly.data.local

import android.content.Context
import android.util.Log
import com.roamly.data.api.LocationPoint
import com.roamly.data.api.RoamlyApi
import com.roamly.tracking.SyncedLocation
import com.roamly.tracking.SyncedLocationDao
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import javax.inject.Inject
import javax.inject.Singleton

private const val TAG = "LocationStore"

/** Points per page when paging the full history. Kept modest so a big first
 *  sync streams in steadily instead of saturating bandwidth (which would starve
 *  map-tile downloads) or spiking memory. The server caps at 50k. */
private const val SYNC_BATCH = 8_000
/** Brief yield between pages so a long first sync stays a good citizen. */
private const val PAGE_PAUSE_MS = 80L
/** Safety bound on the paging loop. */
private const val MAX_PAGES = 2_000
/** Re-fetch this much of the tail on an incremental sync so a point that shares
 *  the boundary timestamp is never skipped (upsert dedups the overlap). */
private const val OVERLAP_MS = 2_000L
/** Don't re-run a sync more often than this from the convenience entry point. */
private const val SYNC_THROTTLE_MS = 30_000L
/** How long an id has to have been the newest before the sync stops re-reading
 *  past it. Ids are handed out when a row is inserted but become visible when
 *  its transaction commits, so a slow import can commit lower ids *after* a
 *  phone point with a higher one has already been synced. Re-reading the last
 *  few minutes of ids each time (upsert dedups them) catches those. */
private const val ID_SETTLE_MS = 10 * 60_000L
private const val PREFS = "location_store"
/** Speed (m/s) at or above which an overview point is treated as "moving" and
 *  always kept. The tracker floors stationary jitter to exactly 0, so any positive
 *  speed means real motion — this just has to sit above 0. */
private const val MOVE_THRESHOLD_MPS = 0.5

data class SyncState(
    val syncing: Boolean = false,
    val lastSyncMs: Long = 0L,
    val totalPoints: Int = 0,
    val error: String? = null,
)

/**
 * Where the id-ordered sync resumes. [safe] is what the next sync starts after;
 * [latest] is the newest id seen as of [latestAt], promoted to [safe] once it has
 * been the newest for [ID_SETTLE_MS] (see that constant for why).
 */
internal data class IdCursor(val safe: Long = 0L, val latest: Long = 0L, val latestAt: Long = 0L) {
    /** The cursor to start a sync from, at [now]. */
    fun settled(now: Long): IdCursor =
        if (now - latestAt >= ID_SETTLE_MS) copy(safe = maxOf(safe, latest)) else this

    /** After a sync that saw ids up to [maxId]: only a settled cursor takes a new
     *  `latest`, so `latestAt` always says when *that* value was the newest. */
    fun after(maxId: Long, now: Long): IdCursor =
        if (now - latestAt >= ID_SETTLE_MS) copy(latest = maxOf(latest, maxId, safe), latestAt = now) else this
}

/**
 * Local-first mirror of the user's location history.
 *
 * The app keeps a full copy of every point on-device (Room) and only ever asks
 * the server for the *delta* since the last sync. The map, "have I been here?",
 * and any history view then read straight from the local DB — instant,
 * offline-capable, and without hammering the server on every screen.
 *
 * Sync is incremental and idempotent: points are keyed by their server id and
 * paged in **id order** (`sort_key=id`), not time order. A time cursor only ever
 * asked for points newer than the newest one held, so anything inserted later
 * with an older date — a flight's Flightradar24 KML, a CSV import, a restore —
 * never reached the phone. An older server ignores `sort_key=id`; that is seen
 * from the echoed `sort_key` and the time-ordered sync runs instead.
 */
@Singleton
class LocationStore @Inject constructor(
    private val dao: SyncedLocationDao,
    private val api: RoamlyApi,
    @ApplicationContext private val context: Context,
) {
    private val prefs by lazy { context.getSharedPreferences(PREFS, Context.MODE_PRIVATE) }

    private fun loadCursor() = IdCursor(
        safe = prefs.getLong("id_safe", 0L),
        latest = prefs.getLong("id_latest", 0L),
        latestAt = prefs.getLong("id_latest_at", 0L),
    )

    private fun saveCursor(c: IdCursor) = prefs.edit()
        .putLong("id_safe", c.safe).putLong("id_latest", c.latest).putLong("id_latest_at", c.latestAt)
        .apply()

    private val syncMutex = Mutex()

    private val _state = MutableStateFlow(SyncState())
    val state: StateFlow<SyncState> = _state

    /** Run a sync only if one hasn't completed recently (rapid tab switches). */
    suspend fun syncIfDue(): Result<Int> {
        val last = _state.value.lastSyncMs
        if (last != 0L && System.currentTimeMillis() - last < SYNC_THROTTLE_MS && !_state.value.syncing) {
            return Result.success(0)
        }
        return sync()
    }

    /**
     * Pull every point newer than what we hold. On a fresh install this downloads
     * the whole history once; afterwards it's just the handful of new points since
     * the last open. Concurrent callers share the single in-flight run.
     */
    suspend fun sync(): Result<Int> = syncMutex.withLock {
        // All paging/JSON-mapping/DB work runs off the main thread — a full first
        // sync can be tens of thousands of points and must never touch the UI thread.
        withContext(Dispatchers.IO) { syncLocked() }
    }

    private suspend fun syncLocked(): Result<Int> {
        _state.value = _state.value.copy(syncing = true, error = null)
        try {
            val now = System.currentTimeMillis()
            val cursor = loadCursor().settled(now)
            var after = cursor.safe
            var maxId = cursor.safe
            var added = 0
            var page = 0
            while (page++ < MAX_PAGES) {
                val resp = api.getLocations(
                    all = 1,
                    limit = SYNC_BATCH,
                    sortKey = "id",
                    sortDir = "asc",
                    beforeValue = after.toString(),
                )
                if (!resp.isSuccessful) {
                    val msg = "sync failed: HTTP ${resp.code()}"
                    // Partial progress still counts as a win, and the cursor
                    // keeps it: maxId is only what actually arrived.
                    if (added > 0) saveCursor(cursor.after(maxId, now))
                    return finish(added, if (added > 0) null else msg)
                }
                val body = resp.body() ?: break
                // An older server doesn't know sort_key=id and answers in time
                // order: fall back to the time-ordered sync.
                if (body.sortKey != "id") return syncByTimestamp()
                val rows = body.devices.flatMap { dev ->
                    dev.locations.mapNotNull { it.toRow(dev.deviceId) }
                }
                if (rows.isNotEmpty()) {
                    dao.upsertAll(rows)
                    added += rows.size
                }
                body.devices.forEach { d -> d.locations.forEach { if (it.id > maxId) maxId = it.id.toLong() } }
                if (!body.hasMore || body.nextBeforeValue == null) break
                after = body.nextBeforeValue.toLongOrNull() ?: break
                delay(PAGE_PAUSE_MS)
            }
            saveCursor(cursor.after(maxId, now))
            return finish(added, null)
        } catch (e: Exception) {
            Log.w(TAG, "sync error", e)
            return finish(0, e.message ?: "sync error")
        }
    }

    /** The time-ordered sync, for a server without `sort_key=id`. It cannot see
     *  points inserted with an older date than the newest one held. */
    private suspend fun syncByTimestamp(): Result<Int> {
        try {
            val haveAny = dao.count() > 0
            var cursorVal: String? =
                if (haveAny) isoOf((dao.maxTimestampMs() ?: 0L) - OVERLAP_MS) else null
            var cursorId: Int? = null
            var added = 0
            var page = 0
            while (page++ < MAX_PAGES) {
                val resp = api.getLocations(
                    all = 1,
                    limit = SYNC_BATCH,
                    sortDir = "asc",
                    beforeValue = cursorVal,
                    beforeId = cursorId,
                )
                if (!resp.isSuccessful) {
                    val msg = "sync failed: HTTP ${resp.code()}"
                    // Partial progress still counts as a win.
                    return finish(added, if (added > 0) null else msg)
                }
                val body = resp.body() ?: break
                val rows = body.devices.flatMap { dev ->
                    dev.locations.mapNotNull { it.toRow(dev.deviceId) }
                }
                if (rows.isNotEmpty()) {
                    dao.upsertAll(rows)
                    added += rows.size
                }
                if (!body.hasMore || body.nextBeforeValue == null) break
                cursorVal = body.nextBeforeValue
                cursorId = body.nextBeforeId
                delay(PAGE_PAUSE_MS)
            }
            return finish(added, null)
        } catch (e: Exception) {
            Log.w(TAG, "sync error", e)
            return finish(0, e.message ?: "sync error")
        }
    }

    private suspend fun finish(added: Int, error: String?): Result<Int> {
        _state.value = SyncState(
            syncing = false,
            lastSyncMs = System.currentTimeMillis(),
            totalPoints = dao.count(),
            error = error,
        )
        return if (error == null) Result.success(added) else Result.failure(Exception(error))
    }

    // ── Queries (instant, local) ────────────────────────────────────────────

    suspend fun count(): Int = dao.count()

    /**
     * Overview points for a time window, decimated so the heatmap stays smooth no
     * matter how dense the history is. [hours] = null means all-time.
     */
    suspend fun periodOverview(hours: Int?, maxPoints: Int): List<LocationPoint> = withContext(Dispatchers.IO) {
        val sinceMs = sinceMsFor(hours)
        val total = dao.countInPeriod(sinceMs)
        val rows = if (total > maxPoints) {
            val stride = (total / maxPoints).coerceAtLeast(2)
            // Keep moving points + a strided sample of the rest so walks stay dense
            // and sedentary spots stay thin. If movement alone still overflows the
            // cap (e.g. a very long drive), apply a second uniform stride in memory.
            val moving = dao.inPeriodMovementAware(sinceMs, stride, MOVE_THRESHOLD_MPS)
            if (moving.size > maxPoints) {
                val stride2 = (moving.size / maxPoints).coerceAtLeast(2)
                moving.filterIndexed { i, _ -> i % stride2 == 0 }
            } else {
                moving
            }
        } else {
            dao.inPeriod(sinceMs)
        }
        rows.map { it.toPoint() }
    }

    /** Full-resolution points in a viewport, within the active time window. */
    suspend fun bbox(
        minLat: Double, maxLat: Double, minLng: Double, maxLng: Double,
        hours: Int?, limit: Int,
    ): List<LocationPoint> = withContext(Dispatchers.IO) {
        dao.inBbox(minLat, maxLat, minLng, maxLng, sinceMsFor(hours), limit).map { it.toPoint() }
    }

    /** Points within an explicit time window — for custom date range and day views. */
    suspend fun timeRange(startMs: Long, endMs: Long, maxPoints: Int): List<LocationPoint> = withContext(Dispatchers.IO) {
        val total = dao.countInTimeRange(startMs, endMs)
        if (total > maxPoints) {
            val stride = (total / maxPoints).coerceAtLeast(2)
            // Fallback: fetch all then decimate in memory (range queries don't support stride easily)
            dao.inTimeRange(startMs, endMs, total).filterIndexed { i, _ -> i % stride == 0 }.map { it.toPoint() }
        } else {
            dao.inTimeRange(startMs, endMs, maxPoints).map { it.toPoint() }
        }
    }

    /**
     * "Have I been here?" straight from the local store: reads only time and
     * position of points within ~200 m, buckets them by day in memory and
     * never loads the ~11 km neighbourhood (hundreds of thousands of rows when
     * you are at home, which is what made it crawl). Null when the store is empty.
     */
    suspend fun haveIBeenHere(lat: Double, lng: Double): com.roamly.ui.map.NearHereResult? = withContext(Dispatchers.IO) {
        if (dao.anyRow() == null) return@withContext null
        val zone = java.time.ZoneId.systemDefault()
        val todayStart = java.time.LocalDate.now().atStartOfDay(zone).toInstant().toEpochMilli()
        val offMs = zone.rules.getOffset(java.time.Instant.now()).totalSeconds * 1000L
        val k = kotlin.math.cos(Math.toRadians(lat)).coerceAtLeast(0.2)
        val spotDeg = 200.0 / 111_320.0                       // 200 m, in degrees of latitude
        val r2 = spotDeg * spotDeg
        val padLat = spotDeg; val padLng = spotDeg / k
        val days = dao.nearDays(lat, lng, k, r2, offMs, todayStart, lat - padLat, lat + padLat, lng - padLng, lng + padLng)

        // Dwell time (gaps capped at an hour) for the newest days only: it needs the
        // individual timestamps, which is cheap for 30 days and not worth it for years.
        val recent = days.take(30)
        val spent = HashMap<Long, Long>()
        if (recent.isNotEmpty()) {
            val fromMs = recent.last().day * 86_400_000L - offMs
            val times = dao.nearTimes(lat, lng, k, r2, fromMs, todayStart, lat - padLat, lat + padLat, lng - padLng, lng + padLng)
            var prev = -1L
            for (t in times) {
                val d = (t + offMs) / 86_400_000L
                if (prev >= 0 && (prev + offMs) / 86_400_000L == d) spent[d] = (spent[d] ?: 0L) + minOf(t - prev, 3_600_000L)
                prev = t
            }
        }
        val out = days.map { r ->
            com.roamly.ui.map.NearHereDay(
                date = java.time.LocalDate.ofEpochDay(r.day), pointCount = r.n,
                closestMeters = kotlin.math.sqrt(r.d2) * 111_320.0, lat = r.lat, lng = r.lng,
                timeSpentSeconds = ((spent[r.day] ?: 0L) / 1000L).toInt(),
            )
        }
        val wideLat = 0.05; val wideLng = 0.05 / k
        val label = dao.anyLabel(lat - padLat, lat + padLat, lng - padLng, lng + padLng)
            ?: dao.anyLabel(lat - wideLat, lat + wideLat, lng - wideLng, lng + wideLng)
        val region = listOfNotNull(label?.city?.takeIf { it.isNotBlank() }, label?.state?.takeIf { it.isNotBlank() }).joinToString(", ").ifBlank { null }
        val regionPoints = if (out.isNotEmpty()) days.sumOf { it.n } else label?.city?.let {
            dao.countCityInBox(it, lat - wideLat, lat + wideLat, lng - wideLng, lng + wideLng)
        } ?: 0
        com.roamly.ui.map.NearHereResult(
            region = region, veryCloseDays = out.size, totalRegionPoints = regionPoints,
            closestMeters = out.minOfOrNull { it.closestMeters }, days = out,
        )
    }

    /** All-time points around a spot — powers an accurate "have I been here?". */
    suspend fun allTimeAround(
        lat: Double, lng: Double, padDegrees: Double,
    ): List<LocationPoint> = withContext(Dispatchers.IO) {
        dao.allTimeInBbox(lat - padDegrees, lat + padDegrees, lng - padDegrees, lng + padDegrees)
            .map { it.toPoint() }
    }

    /** Drop a point from the local mirror after it's been deleted on the server. */
    suspend fun deletePoint(id: Int) = withContext(Dispatchers.IO) { dao.deleteById(id) }

    suspend fun clear() {
        dao.deleteAll()
        prefs.edit().clear().apply()
    }

    // ── Mapping / helpers ────────────────────────────────────────────────────

    private fun sinceMsFor(hours: Int?): Long =
        if (hours == null) Long.MIN_VALUE else System.currentTimeMillis() - hours * 3_600_000L

    private fun SyncedLocation.toPoint() = LocationPoint(
        id = id, lat = lat, lng = lng, timestamp = timestampIso,
        altitude = altitude, accuracy = accuracy, speed = speed, battery = battery,
        city = city, state = state, country = country, countryCode = countryCode,
        deviceId = deviceId, flag = flag, transportMode = transportMode,
    )

    private fun LocationPoint.toRow(deviceId: String): SyncedLocation? {
        val ms = parseIsoMs(timestamp) ?: return null
        return SyncedLocation(
            id = id, lat = lat, lng = lng, timestampMs = ms, timestampIso = timestamp,
            deviceId = deviceId, altitude = altitude, accuracy = accuracy, speed = speed,
            battery = battery, city = city, state = state, country = country,
            countryCode = countryCode, flag = flag, transportMode = transportMode,
        )
    }

    // Explicit +00:00 offset (pattern XXX), not "Z" — Django's
    // datetime.fromisoformat only accepts "Z" on Python 3.11+, so this stays safe
    // on any server version when used as the incremental-sync cursor.
    private val cursorFmt = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSSXXX")

    private fun isoOf(ms: Long): String =
        OffsetDateTime.ofInstant(java.time.Instant.ofEpochMilli(ms), ZoneOffset.UTC).format(cursorFmt)

    private fun parseIsoMs(ts: String?): Long? {
        if (ts.isNullOrBlank()) return null
        return try {
            OffsetDateTime.parse(ts).toInstant().toEpochMilli()
        } catch (_: Exception) {
            try {
                java.time.LocalDateTime.parse(ts).toInstant(ZoneOffset.UTC).toEpochMilli()
            } catch (_: Exception) {
                null
            }
        }
    }
}
