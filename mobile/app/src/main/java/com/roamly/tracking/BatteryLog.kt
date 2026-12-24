package com.roamly.tracking

import android.app.usage.UsageStatsManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.TrafficStats
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager
import android.os.Process
import android.os.SystemClock
import android.os.health.HealthStats
import android.os.health.SystemHealthManager
import android.os.health.UidHealthStats
import android.util.Log
import com.roamly.data.api.RoamlyApi
import com.roamly.data.prefs.UserPreferences
import kotlinx.coroutines.flow.first
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.lang.reflect.Modifier
import java.time.Instant
import java.util.UUID

/**
 * Battery logging (Settings → GPS → "Log battery use", off by default).
 *
 * While it is on, each [UploadWorker] run — a wake-up the phone makes anyway —
 * writes one snapshot at most every [MIN_INTERVAL_MS]: the battery (level,
 * charge counter, current, temperature), the screen / Battery Saver / Doze
 * state, Roamly's own cumulative usage from Android's per-app health stats
 * (CPU, GPS, mobile radio, wakelocks, network), the capture counters, and the
 * tracking settings in effect. The server's Diagnostics → Battery tab turns
 * consecutive snapshots into drain rates per settings combination.
 *
 * It adds no alarm, job, receiver or permission, never runs on the capture
 * path, and does not touch [TrackingDatabase]: snapshots wait in a small JSON
 * lines file until they are sent. Every call is wrapped by the caller, so a
 * failure here can never fail a points upload.
 */
object BatteryLog {
    private const val TAG = "BatteryLog"
    const val MIN_INTERVAL_MS = 5 * 60_000L
    private const val FILE = "battery_samples.jsonl"
    private const val PREFS = "roamly_battery_log"
    private const val KEY_LAST_SAMPLE = "last_sample_ms"
    private const val KEY_LAST_ERROR = "last_upload_error"
    /** Past this the file is cut to its newest half: ~2,000 snapshots, about a week offline. */
    private const val MAX_BYTES = 4_000_000L
    private const val UPLOAD_BATCH = 200
    private const val MAX_BATCHES_PER_RUN = 10
    private val lock = Any()

    /** Due when the last snapshot is at least [MIN_INTERVAL_MS] old, or in the future (clock changed). */
    fun isDue(lastMs: Long, nowMs: Long): Boolean = lastMs <= 0L || lastMs > nowMs || nowMs - lastMs >= MIN_INTERVAL_MS

    /** The newest lines whose total size stays under [maxBytes]. */
    fun keepNewest(lines: List<String>, maxBytes: Long): List<String> {
        var total = 0L
        val kept = ArrayList<String>()
        for (line in lines.asReversed()) {
            total += line.length + 1
            if (total > maxBytes) break
            kept.add(line)
        }
        return kept.asReversed()
    }

    suspend fun sampleIfDue(context: Context, prefs: UserPreferences, deviceId: String) {
        if (!prefs.batteryLoggingEnabled.first()) return
        val app = context.applicationContext
        val sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        if (!isDue(sp.getLong(KEY_LAST_SAMPLE, 0L), now)) return
        val sample = JSONObject()
            .put("client_id", UUID.randomUUID().toString().replace("-", ""))
            .put("device_id", deviceId)
            .put("timestamp", Instant.ofEpochMilli(now).toString())
            .put("app_version", appVersion(app))
            .put("battery", battery(app))
            .put("device", device(app))
            .put("app", appUsage(app))
            .put("settings", settings(app, prefs, now))
        // Its own try: other apps' use is an extra, and must not cost the snapshot.
        val apps = if (!prefs.appUseLoggingEnabled.first()) null else
            runCatching { AppUseLog.collect(app, now) }.onFailure { Log.w(TAG, "App use unavailable", it) }.getOrNull()
        apps?.let { sample.put("apps", it.json) }
        append(app, sample.toString())
        apps?.commit?.invoke()     // only once it is in the file
        sp.edit().putLong(KEY_LAST_SAMPLE, now).apply()
    }

    /** Send what is waiting. Anything but a 2xx keeps the file for the next run;
     *  an older server without the endpoint is bounded by [MAX_BYTES]. */
    suspend fun upload(context: Context, api: RoamlyApi) {
        val app = context.applicationContext
        val sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        repeat(MAX_BATCHES_PER_RUN) {
            val batch = synchronized(lock) { readLines(app) }
                .filter { runCatching { JSONObject(it) }.isSuccess }
                .take(UPLOAD_BATCH)
            if (batch.isEmpty()) {
                synchronized(lock) { if (readLines(app).isEmpty()) file(app).delete() }
                return
            }
            val body = "{\"samples\":[${batch.joinToString(",")}]}"
                .toRequestBody("application/json".toMediaTypeOrNull())
            val resp = api.pushBatterySamples(body)
            resp.body()?.close()
            resp.errorBody()?.close()
            if (!resp.isSuccessful) {
                sp.edit().putString(KEY_LAST_ERROR, "HTTP ${resp.code()}").apply()
                return
            }
            sp.edit().remove(KEY_LAST_ERROR).apply()
            // Remove exactly what was sent: a snapshot may have been appended meanwhile.
            val sent = batch.toHashSet()
            synchronized(lock) { writeLines(app, readLines(app).filter { it !in sent }) }
            if (batch.size < UPLOAD_BATCH) return
        }
    }

    /** Snapshots still on the phone, for Diagnostics. */
    fun pending(context: Context): Int = synchronized(lock) { readLines(context.applicationContext).size }

    fun lastUploadError(context: Context): String =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(KEY_LAST_ERROR, "") ?: ""

    /** Sign-out: the waiting snapshots belong to the account that is leaving. */
    fun clear(context: Context) {
        synchronized(lock) { file(context.applicationContext).delete() }
        AppUseLog.clear(context.applicationContext)
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().clear().apply()
    }

    // ── buffer ───────────────────────────────────────────────────────────────

    private fun file(app: Context) = File(app.filesDir, FILE)

    private fun readLines(app: Context): List<String> {
        val f = file(app)
        if (!f.exists()) return emptyList()
        return runCatching { f.readLines().filter { it.isNotBlank() } }.getOrDefault(emptyList())
    }

    private fun writeLines(app: Context, lines: List<String>) {
        val f = file(app)
        if (lines.isEmpty()) { f.delete(); return }
        val tmp = File(app.filesDir, "$FILE.tmp")
        tmp.writeText(lines.joinToString("\n", postfix = "\n"))
        if (!tmp.renameTo(f)) { f.delete(); tmp.renameTo(f) }
    }

    private fun append(app: Context, line: String) {
        synchronized(lock) {
            val f = file(app)
            f.appendText(line + "\n")
            if (f.length() > MAX_BYTES) writeLines(app, keepNewest(readLines(app), MAX_BYTES / 2))
        }
    }

    // ── snapshot parts ───────────────────────────────────────────────────────

    private fun appVersion(app: Context): String = runCatching {
        app.packageManager.getPackageInfo(app.packageName, 0).versionName ?: ""
    }.getOrDefault("")

    private fun battery(app: Context): JSONObject {
        val o = JSONObject()
        val bm = app.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        // The sticky ACTION_BATTERY_CHANGED broadcast: no receiver is registered.
        val intent = runCatching { app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED)) }.getOrNull()
        if (intent != null) {
            val level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
            val scale = intent.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
            if (level >= 0 && scale > 0) o.put("level", level * 100.0 / scale)
            o.put("status", statusName(intent.getIntExtra(BatteryManager.EXTRA_STATUS, -1)))
            o.put("plugged", pluggedName(intent.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0)))
            val temp = intent.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE)
            if (temp != Int.MIN_VALUE) o.put("temperature_c", temp / 10.0)
            val volt = intent.getIntExtra(BatteryManager.EXTRA_VOLTAGE, -1)
            if (volt > 0) o.put("voltage_mv", volt)
        }
        if (bm != null) {
            if (!o.has("level")) bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY).takeIf { it in 0..100 }?.let { o.put("level", it) }
            if (!o.has("status")) o.put("status", statusName(bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_STATUS)))
            // Unsupported properties come back as MIN_VALUE (0 on some older phones).
            bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW).takeIf { it != Int.MIN_VALUE && it != 0 }?.let { o.put("current_now", it) }
            bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_AVERAGE).takeIf { it != Int.MIN_VALUE && it != 0 }?.let { o.put("current_avg", it) }
            bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER).takeIf { it != Int.MIN_VALUE && it > 0 }?.let { o.put("charge_counter_uah", it) }
            bm.getLongProperty(BatteryManager.BATTERY_PROPERTY_ENERGY_COUNTER).takeIf { it != Long.MIN_VALUE && it > 0 }?.let { o.put("energy_nwh", it) }
        }
        return o
    }

    private fun statusName(s: Int) = when (s) {
        BatteryManager.BATTERY_STATUS_CHARGING -> "charging"
        BatteryManager.BATTERY_STATUS_DISCHARGING -> "discharging"
        BatteryManager.BATTERY_STATUS_FULL -> "full"
        BatteryManager.BATTERY_STATUS_NOT_CHARGING -> "not_charging"
        else -> "unknown"
    }

    private fun pluggedName(p: Int) = when {
        p and BatteryManager.BATTERY_PLUGGED_AC != 0 -> "ac"
        p and BatteryManager.BATTERY_PLUGGED_USB != 0 -> "usb"
        p and BatteryManager.BATTERY_PLUGGED_WIRELESS != 0 -> "wireless"
        p != 0 -> "dock"
        else -> ""
    }

    private fun device(app: Context): JSONObject {
        val o = JSONObject()
            .put("model", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
            .put("android", Build.VERSION.RELEASE ?: "")
            .put("sdk", Build.VERSION.SDK_INT)
        val pm = app.getSystemService(Context.POWER_SERVICE) as? PowerManager
        if (pm != null) {
            o.put("screen_on", pm.isInteractive)
            o.put("power_save", pm.isPowerSaveMode)
            o.put("device_idle", pm.isDeviceIdleMode)
            o.put("battery_exempt", pm.isIgnoringBatteryOptimizations(app.packageName))
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            runCatching {
                (app.getSystemService(Context.USAGE_STATS_SERVICE) as? UsageStatsManager)?.appStandbyBucket
            }.getOrNull()?.let { o.put("standby_bucket", bucketName(it)) }
        }
        return o
    }

    private fun bucketName(b: Int) = when (b) {
        UsageStatsManager.STANDBY_BUCKET_ACTIVE -> "active"
        UsageStatsManager.STANDBY_BUCKET_WORKING_SET -> "working_set"
        UsageStatsManager.STANDBY_BUCKET_FREQUENT -> "frequent"
        UsageStatsManager.STANDBY_BUCKET_RARE -> "rare"
        45 -> "restricted"   // STANDBY_BUCKET_RESTRICTED, API 30
        else -> b.toString()
    }

    private fun appUsage(app: Context): JSONObject {
        val uid = Process.myUid()
        val o = JSONObject()
            .put("process_cpu_ms", Process.getElapsedCpuTime())
            .put("process_start_ms", Process.getStartElapsedRealtime())
            .put("elapsed_ms", SystemClock.elapsedRealtime())
        TrafficStats.getUidTxBytes(uid).takeIf { it != TrafficStats.UNSUPPORTED.toLong() }?.let { o.put("uid_tx_bytes", it) }
        TrafficStats.getUidRxBytes(uid).takeIf { it != TrafficStats.UNSUPPORTED.toLong() }?.let { o.put("uid_rx_bytes", it) }
        runCatching { health(app) }.onFailure { Log.w(TAG, "Health stats unavailable", it) }.getOrNull()
            ?.let { o.put("health", it) }
        val capture = JSONObject()
        CaptureStats.snapshot().forEach { (counter, n) -> if (n != 0L) capture.put(counter.key, n) }
        o.put("capture", capture)
        o.put("capture_since_ms", CaptureStats.since)
        return o
    }

    /** android.os.health constant values → their names, so the server sees
     *  "TIMER_GPS_SENSOR" rather than a bare number. */
    private val keyNames: Map<Int, String> by lazy {
        runCatching {
            UidHealthStats::class.java.fields
                .filter { Modifier.isStatic(it.modifiers) && it.type == Int::class.javaPrimitiveType }
                .associate { it.getInt(null) to it.name }
        }.getOrDefault(emptyMap())
    }

    private fun name(key: Int) = keyNames[key] ?: "KEY_$key"

    /** Roamly's own row in Android's battery accounting (no permission needed for
     *  the app's own uid). Zeroes are left out; maps keyed by wakelock or sensor
     *  name are summed, since only the totals are needed. */
    private fun health(app: Context): JSONObject? {
        val shm = app.getSystemService(Context.SYSTEM_HEALTH_SERVICE) as? SystemHealthManager ?: return null
        val hs: HealthStats = shm.takeMyUidSnapshot()
        val m = JSONObject()
        for (i in 0 until hs.getMeasurementKeyCount()) {
            val k = hs.getMeasurementKeyAt(i)
            val v = hs.getMeasurement(k)
            if (v != 0L) m.put(name(k), v)
        }
        val t = JSONObject()
        for (i in 0 until hs.getTimerKeyCount()) {
            val k = hs.getTimerKeyAt(i)
            val count = hs.getTimerCount(k)
            val ms = hs.getTimerTime(k)
            if (count != 0 || ms != 0L) t.put(name(k), JSONArray().put(count).put(ms))
        }
        val tm = JSONObject()
        for (i in 0 until hs.getTimersKeyCount()) {
            val k = hs.getTimersKeyAt(i)
            val timers = hs.getTimers(k)
            var count = 0L
            var ms = 0L
            for (stat in timers.values) { count += stat.count; ms += stat.time }
            if (timers.isNotEmpty()) tm.put(name(k), JSONArray().put(count).put(ms).put(timers.size))
        }
        val mm = JSONObject()
        for (i in 0 until hs.getMeasurementsKeyCount()) {
            val k = hs.getMeasurementsKeyAt(i)
            val total = hs.getMeasurements(k).values.sum()
            if (total != 0L) mm.put(name(k), total)
        }
        return JSONObject().put("m", m).put("t", t).put("tm", tm).put("mm", mm)
    }

    private suspend fun settings(app: Context, prefs: UserPreferences, now: Long): JSONObject {
        val activity = prefs.activitySession.first()
        return JSONObject()
            .put("tracking_enabled", prefs.trackingEnabled.first())
            .put("tracking_active", prefs.isTrackingActive.first())
            .put("tracking_paused", prefs.trackingPaused.first())
            .put("interval_s", prefs.trackingIntervalSecs.first())
            .put("priority", prefs.locationPriority.first())
            .put("max_accuracy_m", prefs.maxAccuracyM.first())
            .put("min_distance_m", prefs.minDistanceM.first())
            .put("adaptive_interval", prefs.adaptiveIntervalEnabled.first())
            .put("slow_when_still", prefs.slowWhenStill.first())
            .put("suppress_drift", prefs.suppressStationaryDrift.first())
            .put("cell_logging", prefs.cellLoggingEnabled.first())
            .put("sync_on_mobile_data", prefs.syncOnMobileData.first())
            .put("boost", Boost.isActive(prefs.boostUntilMs.first(), now))
            .put("recording", activity?.kind ?: "")
            .put("simple_mode", prefs.simpleModeEnabled.first())
            .put("health_sync", prefs.healthEnabled.first())
            .put("tracker_paired", prefs.trackerBleAddress.first() != null)
            .put("location_source", runCatching { LocationSource.get(app).describe() }.getOrDefault(""))
    }
}
