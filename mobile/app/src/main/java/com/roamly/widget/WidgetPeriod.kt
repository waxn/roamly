package com.roamly.widget

import android.content.Context
import java.io.File
import java.time.LocalDate
import java.time.ZoneId

/** The time window a map widget draws. Each is whole calendar days ending today,
 *  so the map and the distance beside it cover the same days. */
enum class WidgetPeriod(val key: String, val label: String, val short: String) {
    TODAY("today", "Today", "Today"),
    WEEK("7d", "Last 7 days", "7 days"),
    MONTH("30d", "Last 30 days", "30 days"),
    YEAR("year", "This year", "This year"),
    ALL("all", "All time", "All time");

    /** First day in the window, or null for all time. */
    fun firstDay(today: LocalDate = LocalDate.now()): LocalDate? = when (this) {
        TODAY -> today
        WEEK -> today.minusDays(6)
        MONTH -> today.minusDays(29)
        YEAR -> today.withDayOfYear(1)
        ALL -> null
    }

    /** Epoch ms the window starts at (local midnight of [firstDay]), or null for all time. */
    fun startMs(zone: ZoneId = ZoneId.systemDefault()): Long? =
        firstDay()?.atStartOfDay(zone)?.toInstant()?.toEpochMilli()

    /** The next period, for the chip that cycles them on the widget. */
    fun next(): WidgetPeriod = entries[(ordinal + 1) % entries.size]

    companion object {
        val DEFAULT = WEEK
        fun of(key: String?): WidgetPeriod = entries.firstOrNull { it.key == key } ?: DEFAULT
    }
}

/**
 * Per-widget settings and render bookkeeping, keyed by appWidgetId, plus the
 * rendered map bitmaps. A plain SharedPreferences file rather than Glance state
 * so the refresh worker and the configuration screen read it without a GlanceId.
 *
 * The maps live in `filesDir/widgets/` (not the cache dir, so the OS does not
 * clear them out from under a placed widget). They show where the account has
 * been, so [clearAll] runs on sign-out.
 */
object WidgetStore {
    private const val FILE = "roamly_widgets"
    private const val LAST_REFRESH = "last_refresh_ms"

    private fun sp(context: Context) = context.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    fun period(context: Context, appWidgetId: Int): WidgetPeriod =
        WidgetPeriod.of(sp(context).getString("period_$appWidgetId", null))

    fun setPeriod(context: Context, appWidgetId: Int, period: WidgetPeriod) {
        sp(context).edit().putString("period_$appWidgetId", period.key).apply()
    }

    /** What the bitmap on disk was drawn for: its period, and whether the basemap is dark. */
    data class Rendered(val period: WidgetPeriod, val dark: Boolean, val empty: Boolean, val atMs: Long)

    fun rendered(context: Context, appWidgetId: Int): Rendered? {
        val p = sp(context)
        val key = p.getString("rendered_$appWidgetId", null) ?: return null
        return Rendered(
            WidgetPeriod.of(key), p.getBoolean("dark_$appWidgetId", true),
            p.getBoolean("empty_$appWidgetId", false), p.getLong("at_$appWidgetId", 0L),
        )
    }

    fun setRendered(context: Context, appWidgetId: Int, period: WidgetPeriod, dark: Boolean, empty: Boolean) {
        sp(context).edit()
            .putString("rendered_$appWidgetId", period.key)
            .putBoolean("dark_$appWidgetId", dark)
            .putBoolean("empty_$appWidgetId", empty)
            .putLong("at_$appWidgetId", System.currentTimeMillis())
            .apply()
    }

    fun lastRefreshMs(context: Context): Long = sp(context).getLong(LAST_REFRESH, 0L)
    fun markRefreshed(context: Context) { sp(context).edit().putLong(LAST_REFRESH, System.currentTimeMillis()).apply() }

    private fun dir(context: Context) = File(context.filesDir, "widgets")

    fun mapFile(context: Context, appWidgetId: Int): File = File(dir(context).apply { mkdirs() }, "map_$appWidgetId.png")

    /** A widget was removed: drop its settings and bitmap. */
    fun forget(context: Context, appWidgetId: Int) {
        val p = sp(context).edit()
        listOf("period_", "rendered_", "dark_", "empty_", "at_").forEach { p.remove("$it$appWidgetId") }
        p.apply()
        File(dir(context), "map_$appWidgetId.png").delete()
    }

    /** Sign-out: forget every map and when they were drawn (periods stay — they are a widget setting, not account data). */
    fun clearAll(context: Context) {
        val p = sp(context)
        val e = p.edit()
        p.all.keys.filter { !it.startsWith("period_") }.forEach { e.remove(it) }
        e.apply()
        dir(context).listFiles()?.forEach { it.delete() }
    }
}
