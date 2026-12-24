package com.roamly.tracking

import android.Manifest
import android.app.AppOpsManager
import android.app.usage.NetworkStats
import android.app.usage.NetworkStatsManager
import android.app.usage.UsageEvents
import android.app.usage.UsageStatsManager
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.os.Build
import android.os.Process
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject

/**
 * Other apps' use for the battery log (Settings → GPS → "Include other apps",
 * off by default, and only with Android's Usage access): time on screen, time
 * with a foreground service running, and data, per app, since the last battery
 * snapshot. Only names, times and amounts; never what happened inside an app.
 *
 * It adds no alarm, job or receiver. Android keeps the events itself, so a
 * stretch with tracking stopped, or the phone restarted, is read back at the
 * next snapshot (up to [AppUse.MAX_LOOKBACK_MS]).
 */
object AppUseLog {
    private const val TAG = "AppUseLog"
    private const val PREFS = "roamly_app_use"
    private const val KEY_UNTIL = "until"
    private const val KEY_NET_UNTIL = "net_until"
    private const val KEY_STATE = "state"
    private const val KEY_CLOCK = "clock_offset"
    private const val KEY_BOOT = "boot"
    /** Android hands events over from its own queue; the last moments may still be on their way. */
    private const val LAG_MS = 1_000L

    /** A block for the snapshot, and [commit] to call once the snapshot is safely written. */
    class Collected(val json: JSONObject, val commit: () -> Unit)

    fun hasAccess(context: Context): Boolean {
        val ops = context.getSystemService(Context.APP_OPS_SERVICE) as? AppOpsManager ?: return false
        val uid = Process.myUid()
        val mode = runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) ops.unsafeCheckOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, uid, context.packageName)
            else @Suppress("DEPRECATION") ops.checkOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, uid, context.packageName)
        }.getOrDefault(AppOpsManager.MODE_ERRORED)
        // "Default" is the state before the switch in Android's settings was ever touched:
        // the permission itself then decides (it can be granted over adb).
        return if (mode == AppOpsManager.MODE_DEFAULT)
            context.checkSelfPermission(Manifest.permission.PACKAGE_USAGE_STATS) == PackageManager.PERMISSION_GRANTED
        else mode == AppOpsManager.MODE_ALLOWED
    }

    /** Forget where the record stopped, so the next one starts at that moment:
     *  the switch was turned off, or the account is leaving. */
    fun clear(context: Context) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().clear().apply()
    }

    /** Null when Android cannot answer yet (locked since a restart): nothing is
     *  committed then, so the next snapshot covers this stretch too. */
    fun collect(context: Context, now: Long): Collected? {
        val app = context.applicationContext
        val sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        if (!hasAccess(app)) {
            // Whatever happens until access is back was not allowed to be read.
            return Collected(JSONObject().put("access", false)) { clear(app) }
        }
        val to = now - LAG_MS
        val last = sp.getLong(KEY_UNTIL, 0L)
        val clock = System.currentTimeMillis() - SystemClock.elapsedRealtime()
        val boot = Settings.Global.getInt(app.contentResolver, Settings.Global.BOOT_COUNT, 0)
        val clockMoved = AppUse.clockMoved(sp.getLong(KEY_CLOCK, clock), clock, sp.getInt(KEY_BOOT, boot) == boot)
        if (last <= 0L || last > to || clockMoved) {     // first run, or the clock was set
            // Look back only for what is open right now, such as a VPN that started days
            // ago; the times before this moment are dropped, not kept or sent.
            val back = to - AppUse.MAX_LOOKBACK_MS
            val open = AppUse.tally(events(app, back, to) ?: return null, UseState(), back, to).end
            return Collected(JSONObject().put("access", true)) {
                sp.edit().putLong(KEY_UNTIL, to).putLong(KEY_NET_UNTIL, AppUse.nextBlock(to)).putString(KEY_STATE, json(open).toString())
                    .putLong(KEY_CLOCK, clock).putInt(KEY_BOOT, boot).apply()
            }
        }
        val from = maxOf(last, to - AppUse.MAX_LOOKBACK_MS)
        val start = if (from == last) state(sp.getString(KEY_STATE, null)) else UseState()
        val events = events(app, from, to) ?: return null
        val tally = AppUse.tally(events, start, from, to)

        val out = JSONObject().put("access", true).put("since", from).put("until", to)
        val use = JSONObject()
        tally.apps.forEach { (pkg, t) -> use.put(pkg, JSONArray().put(t.screenMs).put(t.serviceMs)) }
        out.put("use", use)
        val packages = tally.apps.keys.toMutableSet()

        // Its own try: data is an extra, and must not cost the times.
        val span = AppUse.netSpan(sp.getLong(KEY_NET_UNTIL, to), now)
        val net = span?.let { s ->
            runCatching { net(app, s.first, s.last) }.onFailure { Log.w(TAG, "Data per app unavailable", it) }.getOrNull()
        }
        if (span != null && net != null) {
            val by = JSONObject()
            net.forEach { (pkg, b) -> by.put(pkg, JSONArray().put(b[0]).put(b[1])) }
            out.put("net", JSONObject().put("since", span.first).put("until", span.last).put("by", by))
            packages += net.keys
        }
        out.put("names", names(app, packages))
        return Collected(out) {
            val e = sp.edit().putLong(KEY_UNTIL, to).putString(KEY_STATE, json(tally.end).toString())
                .putLong(KEY_CLOCK, clock).putInt(KEY_BOOT, boot)
            if (span != null && net != null) e.putLong(KEY_NET_UNTIL, span.last)
            e.apply()
        }
    }

    private fun events(app: Context, from: Long, to: Long): List<UseEvent>? {
        val usm = app.getSystemService(Context.USAGE_STATS_SERVICE) as? UsageStatsManager ?: return null
        val it = usm.queryEvents(from, to) ?: return null
        val out = ArrayList<UseEvent>()
        val e = UsageEvents.Event()
        while (it.hasNextEvent()) {
            it.getNextEvent(e)
            when (e.eventType) {
                AppUse.RESUMED, AppUse.PAUSED, AppUse.STOPPED, AppUse.SCREEN_ON, AppUse.SCREEN_OFF,
                AppUse.SERVICE_START, AppUse.SERVICE_STOP, AppUse.SHUTDOWN, AppUse.STARTUP ->
                    out += UseEvent(e.timeStamp, e.eventType, e.packageName ?: "", e.className ?: "")
            }
        }
        return out
    }

    /** Bytes received and sent per app over whole blocks, on Wi-Fi and mobile
     *  together. See [AppUse.ownerOf] for an id several packages share. */
    @Suppress("DEPRECATION")
    private fun net(app: Context, from: Long, to: Long): Map<String, LongArray> {
        val nsm = app.getSystemService(Context.NETWORK_STATS_SERVICE) as NetworkStatsManager
        val byUid = HashMap<Int, LongArray>()
        for (type in intArrayOf(ConnectivityManager.TYPE_WIFI, ConnectivityManager.TYPE_MOBILE)) {
            // Mobile needs a subscriber id before Android 10, which apps may not read: Wi-Fi only there.
            val stats = runCatching { nsm.querySummary(type, null, from, to) }.getOrElse {
                if (type == ConnectivityManager.TYPE_WIFI) throw it else null
            } ?: continue
            stats.use {
                val b = NetworkStats.Bucket()
                while (it.hasNextBucket()) {
                    it.getNextBucket(b)
                    val sum = byUid.getOrPut(b.uid) { LongArray(2) }
                    sum[0] += b.rxBytes
                    sum[1] += b.txBytes
                }
            }
        }
        val out = HashMap<String, LongArray>()
        for ((uid, sum) in byUid) {
            if (sum[0] + sum[1] <= 0L) continue
            val pkg = app.packageManager.getPackagesForUid(uid)?.let { AppUse.ownerOf(it.asList()) } ?: continue
            out[pkg] = sum
        }
        return out
    }

    private fun names(app: Context, packages: Set<String>): JSONObject {
        val pm = app.packageManager
        val out = JSONObject()
        for (pkg in packages) {
            // Apps without a launcher icon are hidden from us; the page shows their package name.
            runCatching { pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0)).toString() }.getOrNull()
                ?.takeIf { it.isNotBlank() && it != pkg }?.let { out.put(pkg, it.take(60)) }
        }
        return out
    }

    private fun json(s: UseState) = JSONObject()
        .put("front", JSONArray(s.front.toList())).put("services", JSONArray(s.services.toList()))
        .put("paused", JSONArray(s.paused.toList())).put("screen_on", s.screenOn)

    private fun state(text: String?): UseState = runCatching {
        val o = JSONObject(text ?: return UseState())
        fun set(k: String) = o.optJSONArray(k)?.let { a -> (0 until a.length()).mapTo(HashSet()) { a.getString(it) } } ?: emptySet<String>()
        UseState(set("front"), set("services"), set("paused"), o.optBoolean("screen_on", true))
    }.getOrDefault(UseState())
}
