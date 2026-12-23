package com.roamly.tracking

/**
 * Counts held in memory and handed out for storing at most every [flushEveryMs].
 *
 * Several counters are bumped for every location fix, and each bump used to rewrite the
 * whole preferences file. The price of batching them is that a killed process loses the
 * counts since the last write, which for diagnostics is nothing. Not thread-safe:
 * [CaptureStats] calls it under its own lock.
 */
internal class CounterTally<K>(private val flushEveryMs: Long) {
    private val pending = LinkedHashMap<K, Long>()
    private var lastFlushMs = 0L

    /** Add [by] to [key]. True when it is time to [take] and store. */
    fun add(key: K, by: Long, nowMs: Long): Boolean {
        pending[key] = (pending[key] ?: 0L) + by
        // The second half: a clock set back must not postpone the write until it catches up.
        return nowMs - lastFlushMs >= flushEveryMs || nowMs < lastFlushMs
    }

    fun pending(key: K): Long = pending[key] ?: 0L

    /** Everything counted since the last call, and start again from nothing. */
    fun take(nowMs: Long): Map<K, Long> {
        lastFlushMs = nowMs
        return LinkedHashMap(pending).also { pending.clear() }
    }
}
