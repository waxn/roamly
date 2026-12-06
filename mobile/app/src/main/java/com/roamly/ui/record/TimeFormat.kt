package com.roamly.ui.record

import android.text.format.DateFormat
import androidx.compose.runtime.Composable
import androidx.compose.ui.platform.LocalContext
import java.time.Instant
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

/** The phone's own clock setting: 24-hour, or 12-hour with AM/PM. Read per
 *  composition so a change in system settings shows on the next visit. */
@Composable
internal fun is24Hour(): Boolean = DateFormat.is24HourFormat(LocalContext.current)

internal fun isoToMs(iso: String?): Long? =
    iso?.let { runCatching { OffsetDateTime.parse(it).toInstant().toEpochMilli() }.getOrNull() }

internal fun msToIso(ms: Long): String = Instant.ofEpochMilli(ms).toString()

internal fun clockTime(ms: Long, is24: Boolean): String =
    DateTimeFormatter.ofPattern(if (is24) "HH:mm" else "h:mm a", Locale.getDefault())
        .format(Instant.ofEpochMilli(ms).atZone(ZoneId.systemDefault()))

internal fun clockTimeSeconds(ms: Long, is24: Boolean): String =
    DateTimeFormatter.ofPattern(if (is24) "HH:mm:ss" else "h:mm:ss a", Locale.getDefault())
        .format(Instant.ofEpochMilli(ms).atZone(ZoneId.systemDefault()))

internal fun dayLabel(ms: Long): String =
    DateTimeFormatter.ofPattern("EEE d MMM", Locale.getDefault())
        .format(Instant.ofEpochMilli(ms).atZone(ZoneId.systemDefault()))

/** "Sat 5 Dec · 3:42 PM" — or with an end, "Sat 5 Dec · 3:42 PM – 4:30 PM". */
internal fun whenLabel(startMs: Long, endMs: Long?, is24: Boolean): String {
    val start = dayLabel(startMs) + " · " + clockTime(startMs, is24)
    return if (endMs == null) start else start + " – " + clockTime(endMs, is24)
}
