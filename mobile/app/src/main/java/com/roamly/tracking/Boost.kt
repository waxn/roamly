package com.roamly.tracking

/**
 * Boost: a stretch of 1 Hz, satellite-only capture into ordinary history, for a
 * granular track without recording an activity.
 *
 * The state is one stored number, `UserPreferences.boostUntilMs`: when Boost ends,
 * as epoch ms. 0 is off, [UNTIL_STOPPED] has no end, and a time already in the
 * past is off as well, so a phone that slept through the end never resumes a
 * Boost that should have finished. Everything here is pure so it can be tested
 * without a device.
 */
object Boost {
    /** Stored end time meaning "until I end it". */
    const val UNTIL_STOPPED = Long.MAX_VALUE

    /** The lengths offered on the tracking card, in minutes; null = until stopped. */
    val PRESET_MINUTES: List<Int?> = listOf(15, 30, 60, 120, 240, null)

    /** Capture cadence while boosting: as fast as phone GNSS chips report. */
    const val INTERVAL_MS = 1_000L

    /** Screen-off batch window, as for an activity recording: the chip keeps
     *  sampling every second and the CPU wakes about this often to take the batch. */
    const val BATCH_SCREEN_OFF_MS = 20_000L

    /** Screen on, a stream silent this long has died and is re-armed. */
    const val STALL_MS = 60_000L

    fun isActive(untilMs: Long, nowMs: Long): Boolean = untilMs > nowMs

    /** Stored end time for a Boost of [minutes] starting at [nowMs]; null = until stopped. */
    fun untilFor(minutes: Int?, nowMs: Long): Long =
        if (minutes == null) UNTIL_STOPPED else nowMs + minutes * 60_000L

    /** Milliseconds left, or null when Boost has no end. 0 once it has finished. */
    fun remainingMs(untilMs: Long, nowMs: Long): Long? =
        if (untilMs == UNTIL_STOPPED) null else (untilMs - nowMs).coerceAtLeast(0L)

    /** "23 min left", "1 h 05 min left", "45 s left"; null when Boost has no end. */
    fun remainingLabel(untilMs: Long, nowMs: Long): String? {
        val ms = remainingMs(untilMs, nowMs) ?: return null
        val totalS = (ms + 999) / 1000
        return when {
            totalS < 60 -> "$totalS s left"
            totalS < 3600 -> "${(totalS + 59) / 60} min left"
            else -> {
                val m = (totalS + 59) / 60
                "%d h %02d min left".format(m / 60, m % 60)
            }
        }
    }

    /** "15 min", "1 h", "Until I stop" for a preset. */
    fun presetLabel(minutes: Int?): String = when {
        minutes == null -> "Until I stop"
        minutes < 60 -> "$minutes min"
        minutes % 60 == 0 -> "${minutes / 60} h"
        else -> "${minutes / 60} h ${minutes % 60} min"
    }
}
