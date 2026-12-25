package com.roamly

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * Counts the times the app came back to the front after being away for a
 * while, so a screen can treat it as "the app was opened" rather than as a
 * tab switch. The map uses it to refit to the whole history instead of
 * reopening on wherever the camera was left, which after a locate is a spot
 * the phone may long since have left.
 *
 * "A while" is [AWAY_MS]: a share sheet or file picker also stops the
 * Activity, and coming back from one is not opening the app.
 */
object AppReturns {
    const val AWAY_MS = 30_000L

    private val _count = MutableStateFlow(0)
    val count: StateFlow<Int> = _count

    private var stoppedAt = 0L

    fun stopped(now: Long = System.currentTimeMillis()) { stoppedAt = now }

    fun started(now: Long = System.currentTimeMillis()) {
        if (stoppedAt != 0L && now - stoppedAt >= AWAY_MS) _count.value += 1
        stoppedAt = 0L
    }
}
