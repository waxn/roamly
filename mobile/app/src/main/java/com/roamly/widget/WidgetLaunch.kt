package com.roamly.widget

import android.content.Intent
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * "Open this screen" handed from a tapped widget to the UI. MainActivity
 * [offer]s the intent, RoamlyNavHost navigates once signed in and [consume]s
 * it. Same pattern as QuickNoteLaunch.
 */
object WidgetLaunch {
    const val EXTRA_DEST = "widget_dest"
    const val EXTRA_PERIOD = "widget_period"

    data class Request(val dest: WidgetDest, val period: WidgetPeriod?)

    private val _requested = MutableStateFlow<Request?>(null)
    val requested: StateFlow<Request?> = _requested.asStateFlow()

    /** Take the request off [intent], removing the extras so a recreate does not replay it. */
    fun offer(intent: Intent?) {
        val dest = intent?.getStringExtra(EXTRA_DEST) ?: return
        val period = intent.getStringExtra(EXTRA_PERIOD)
        intent.removeExtra(EXTRA_DEST)
        intent.removeExtra(EXTRA_PERIOD)
        val d = runCatching { WidgetDest.valueOf(dest) }.getOrNull() ?: return
        _requested.value = Request(d, period?.let { WidgetPeriod.of(it) })
    }

    fun consume() { _requested.value = null }
}
