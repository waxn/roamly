package com.roamly.security

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * "Unlock journals in Firefox on Linux?": a browser asked this account's
 * phones to approve its journal unlock. No notification: the browser tells
 * the user to open the app, and while the app is in front MainActivity finds
 * the request (a push, when one arrives, does the same) and puts it in
 * [pending] for JournalApprovalHost's dialog.
 */
object JournalApprovals {
    data class Request(val id: Int, val label: String)

    private val _pending = MutableStateFlow<Request?>(null)
    val pending: StateFlow<Request?> = _pending

    fun offer(request: Request) { _pending.value = request }

    /** True while this phone is confirming (fingerprint prompt up): the request
     *  must not be closed under it because a poll no longer lists it. */
    @Volatile var busy = false

    fun done() { _pending.value = null }
}
