package com.roamly.tracking

import android.app.ActivityManager
import android.app.ApplicationExitInfo
import android.content.Context
import android.os.Build

/**
 * Why Android last ended Roamly's process, for Diagnostics.
 *
 * The case that matters most is Android 18's per-process memory limit, which
 * applies to a location foreground service with no visible UI: going over it
 * throttles and swaps the process, and if that is not enough the process ends.
 * API 37.2 and later report that as REASON_MEMORY_LIMITER (17); 37.0 and 37.1
 * report REASON_OTHER with "MemoryLimiter" in the description.
 */
object ExitHistory {
    data class Exit(val time: Long, val label: String, val memoryLimit: Boolean)

    // ApplicationExitInfo.REASON_MEMORY_LIMITER, added in API 37.2.
    private const val REASON_MEMORY_LIMITER = 17

    fun recent(context: Context, max: Int = 5): List<Exit> {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return emptyList()
        val am = context.getSystemService(ActivityManager::class.java) ?: return emptyList()
        return runCatching { am.getHistoricalProcessExitReasons(context.packageName, 0, max) }
            .getOrDefault(emptyList())
            .map { info ->
                val limiter = info.reason == REASON_MEMORY_LIMITER ||
                    (info.reason == ApplicationExitInfo.REASON_OTHER && info.description?.contains("MemoryLimiter") == true)
                Exit(info.timestamp, if (limiter) "Memory limit" else label(info.reason), limiter)
            }
    }

    private fun label(reason: Int): String = when (reason) {
        ApplicationExitInfo.REASON_EXIT_SELF -> "Exited"
        ApplicationExitInfo.REASON_SIGNALED -> "Killed"
        ApplicationExitInfo.REASON_LOW_MEMORY -> "Low memory"
        ApplicationExitInfo.REASON_CRASH, ApplicationExitInfo.REASON_CRASH_NATIVE -> "Crash"
        ApplicationExitInfo.REASON_ANR -> "Not responding"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "Failed to start"
        ApplicationExitInfo.REASON_PERMISSION_CHANGE -> "Permission changed"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "Too much battery or CPU"
        ApplicationExitInfo.REASON_USER_REQUESTED, ApplicationExitInfo.REASON_USER_STOPPED -> "Stopped by you"
        ApplicationExitInfo.REASON_DEPENDENCY_DIED -> "Dependency ended"
        ApplicationExitInfo.REASON_FREEZER -> "Frozen"
        ApplicationExitInfo.REASON_PACKAGE_STATE_CHANGE -> "App disabled"
        ApplicationExitInfo.REASON_PACKAGE_UPDATED -> "App updated"
        else -> "Other"
    }
}
