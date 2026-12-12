package com.roamly.widget

import com.roamly.data.api.AchLevel
import com.roamly.data.api.AchievementsResponse
import com.roamly.data.api.DistanceResponse
import com.roamly.data.api.StatsResponse
import com.roamly.data.cache.DiskCache
import com.roamly.ui.kit.Units
import java.time.DayOfWeek
import java.time.LocalDate
import java.time.temporal.TemporalAdjusters
import java.time.temporal.WeekFields
import java.util.Locale

/** DiskCache keys the widgets add. Stats reuse [DiskCache.STATS], which the Stats screen also fills. */
internal const val CACHE_DISTANCE = "widget_distance_daily"
internal const val CACHE_ACHIEVEMENTS = "widget_achievements"

/** What the stats side of the widgets shows, already cut into calendar windows. */
data class StatsSnapshot(
    val todayKm: Double,
    val weekKm: Double,
    /** The same weekdays of last week, so Tuesday is compared with last Monday–Tuesday. */
    val lastWeekSoFarKm: Double,
    val monthKm: Double,
    val yearKm: Double,
    val totalKm: Double,
    /** One entry per day of the current calendar week (locale's first day first); future days are null. */
    val week: List<Double?>,
    val weekDays: List<DayOfWeek>,
    val todayIndex: Int,
    val countries: Int,
    val cities: Int,
    val hasDistance: Boolean,
    val hasStats: Boolean,
) {
    /** Percent change against [lastWeekSoFarKm], or null when last week had nothing to compare with. */
    val weekTrendPct: Int? get() =
        if (lastWeekSoFarKm < 0.05) null else (((weekKm - lastWeekSoFarKm) / lastWeekSoFarKm) * 100).toInt()

}

data class AchSnapshot(
    val pending: Boolean,
    val level: Int,
    val title: String,
    val xp: Int,
    val nextXp: Int,
    val progress: Float,
    val unlocked: Int,
    val total: Int,
    val tiersEarned: Int,
    val maxTiers: Int,
    val recentName: String?,
    val recentTier: Int,
    val almostName: String?,
    val almostProgress: Float,
    /** The tier the "almost" badge is reaching for, 1..4. */
    val almostNextTier: Int,
)

/** Reads what the refresh worker last cached. Cheap (a few small JSON files); runs inside provideGlance. */
class WidgetData(private val disk: DiskCache) {

    fun daily(): Map<LocalDate, Double> {
        val d = disk.get<DistanceResponse>(CACHE_DISTANCE, DistanceResponse::class.java) ?: return emptyMap()
        val days = d.days ?: return emptyMap()
        val km = d.distances ?: return emptyMap()
        val out = HashMap<LocalDate, Double>(days.size)
        days.forEachIndexed { i, s ->
            val date = runCatching { LocalDate.parse(s.take(10)) }.getOrNull() ?: return@forEachIndexed
            out[date] = (out[date] ?: 0.0) + (km.getOrNull(i) ?: 0.0)
        }
        return out
    }

    fun stats(today: LocalDate = LocalDate.now()): StatsSnapshot {
        val dist = disk.get<DistanceResponse>(CACHE_DISTANCE, DistanceResponse::class.java)
        val stats = disk.get<StatsResponse>(DiskCache.STATS, StatsResponse::class.java)
        val daily = daily()
        fun sum(from: LocalDate, to: LocalDate) =
            daily.entries.sumOf { (d, km) -> if (!d.isBefore(from) && !d.isAfter(to)) km else 0.0 }

        val firstDow = WeekFields.of(Locale.getDefault()).firstDayOfWeek
        val weekStart = today.with(TemporalAdjusters.previousOrSame(firstDow))
        val week = (0L until 7L).map { i ->
            val d = weekStart.plusDays(i)
            if (d.isAfter(today)) null else daily[d] ?: 0.0
        }
        return StatsSnapshot(
            todayKm = daily[today] ?: 0.0,
            weekKm = sum(weekStart, today),
            lastWeekSoFarKm = sum(weekStart.minusWeeks(1), today.minusWeeks(1)),
            monthKm = sum(today.withDayOfMonth(1), today),
            yearKm = sum(today.withDayOfYear(1), today),
            totalKm = dist?.totalKm ?: daily.values.sum(),
            week = week,
            weekDays = (0L until 7L).map { weekStart.plusDays(it).dayOfWeek },
            todayIndex = (today.toEpochDay() - weekStart.toEpochDay()).toInt(),
            countries = stats?.countries ?: 0,
            cities = stats?.cities ?: 0,
            hasDistance = dist != null,
            hasStats = stats != null,
        )
    }

    /** Kilometres in [period]'s days (lifetime total for all time). */
    fun kmFor(period: WidgetPeriod, today: LocalDate = LocalDate.now()): Double? {
        val daily = daily()
        if (daily.isEmpty()) return null
        val from = period.firstDay(today) ?: return disk.get<DistanceResponse>(CACHE_DISTANCE, DistanceResponse::class.java)?.totalKm ?: daily.values.sum()
        return daily.entries.sumOf { (d, km) -> if (!d.isBefore(from) && !d.isAfter(today)) km else 0.0 }
    }

    fun achievements(): AchSnapshot? {
        val r = disk.get<AchievementsResponse>(CACHE_ACHIEVEMENTS, AchievementsResponse::class.java) ?: return null
        // Gson fills absent fields with null whatever the Kotlin type says, hence orEmpty() on non-null types.
        val game = r.game ?: return AchSnapshot(
            pending = r.status == "pending", level = 0, title = "", xp = 0, nextXp = 0, progress = 0f,
            unlocked = 0, total = 0, tiersEarned = 0, maxTiers = 0, recentName = null, recentTier = 0,
            almostName = null, almostProgress = 0f, almostNextTier = 1,
        )
        val badges = game.badges.orEmpty()
        val almost = game.almost.orEmpty().firstNotNullOfOrNull { id -> badges.firstOrNull { it.id == id } }
        val recent = game.recent.orEmpty().firstOrNull()
        val lv: AchLevel? = game.level
        return AchSnapshot(
            pending = false,
            level = lv?.level ?: 0,
            title = lv?.title.orEmpty(),
            xp = lv?.xp ?: 0,
            nextXp = lv?.nextXp ?: 0,
            progress = (lv?.progress ?: 0.0).toFloat().coerceIn(0f, 1f),
            unlocked = game.unlocked,
            total = game.total,
            tiersEarned = game.tiersEarned,
            maxTiers = game.maxTiers,
            recentName = recent?.name?.takeIf { it.isNotBlank() },
            recentTier = recent?.tier ?: 0,
            almostName = almost?.name?.takeIf { it.isNotBlank() },
            almostProgress = (almost?.progress ?: 0.0).toFloat().coerceIn(0f, 1f),
            almostNextTier = ((almost?.tier ?: 0) + 1).coerceIn(1, 4),
        )
    }
}

// ── Formatting shared by the widgets ────────────────────────────────────────

/** A distance in the user's unit, without the unit: "84.2", "1,204". */
internal fun fmtDist(km: Double): String {
    val v = Units.dist(km)
    return when {
        v >= 1000 -> "%,.0f".format(v)
        v >= 100 -> "%.0f".format(v)
        else -> "%.1f".format(v)
    }
}

/** 12,345 → "12.3k"; small numbers stay exact. */
internal fun fmtCount(n: Int): String = when {
    n >= 1_000_000 -> "%.1fM".format(n / 1_000_000f)
    n >= 10_000 -> "%.1fk".format(n / 1_000f)
    else -> "%,d".format(n)
}

/** "M", "T", "W"… in the phone's language. */
internal fun dayInitial(d: DayOfWeek): String =
    d.getDisplayName(java.time.format.TextStyle.NARROW_STANDALONE, Locale.getDefault())
