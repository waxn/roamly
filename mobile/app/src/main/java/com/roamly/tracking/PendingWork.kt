package com.roamly.tracking

/**
 * Counts work in flight and reports when there starts to be some and when the last of it is
 * done. Both callbacks run under the lock, so a new item can never slip in between "nothing
 * left" and [onIdle].
 */
class PendingWork(private val onBusy: () -> Unit, private val onIdle: () -> Unit) {
    private var count = 0

    @Synchronized
    fun begin() {
        if (count++ == 0) onBusy()
    }

    @Synchronized
    fun end(items: Int = 1) {
        if (count == 0) return
        count = maxOf(count - items, 0)
        if (count == 0) onIdle()
    }
}
