package com.roamly.security

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.roamly.MainActivity
import com.roamly.R
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * "Unlock journals in Firefox on Linux?": a browser asked this account's
 * phones to approve its journal unlock. The push (type journal_unlock) posts
 * [notify]; tapping it, or the app finding an open request when it comes to
 * the front, puts the request in [pending] for the approval dialog.
 */
object JournalApprovals {
    const val CHANNEL = "roamly_security"
    const val EXTRA_REQUEST_ID = "journal_unlock_request_id"
    const val EXTRA_LABEL = "journal_unlock_label"

    data class Request(val id: Int, val label: String)

    private val _pending = MutableStateFlow<Request?>(null)
    val pending: StateFlow<Request?> = _pending

    fun offer(request: Request) { _pending.value = request }

    /** True while this phone is confirming (fingerprint prompt up): the request
     *  must not be closed under it because a poll no longer lists it. */
    @Volatile var busy = false

    fun done(context: Context) {
        _pending.value?.let { NotificationManagerCompat.from(context).cancel(notificationId(it.id)) }
        _pending.value = null
    }

    /** From MainActivity: a tapped approval notification. */
    fun offer(intent: Intent?) {
        val id = intent?.getIntExtra(EXTRA_REQUEST_ID, -1) ?: -1
        if (id <= 0) return
        offer(Request(id, intent?.getStringExtra(EXTRA_LABEL).orEmpty().ifBlank { "a browser" }))
        intent?.removeExtra(EXTRA_REQUEST_ID)
    }

    fun createChannel(manager: NotificationManager) {
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, "Security", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "When a browser asks this phone to unlock your journals"
            }
        )
    }

    fun notify(context: Context, id: Int, label: String) {
        val open = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra(EXTRA_REQUEST_ID, id)
            putExtra(EXTRA_LABEL, label)
        }
        val pi = PendingIntent.getActivity(
            context, notificationId(id), open,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val n = NotificationCompat.Builder(context, CHANNEL)
            .setSmallIcon(R.drawable.ic_roamly_mark)
            .setContentTitle("Unlock journals?")
            .setContentText("$label wants to open your journals. Tap to confirm it's you.")
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setTimeoutAfter(2 * 60_000L)
            .setContentIntent(pi)
            .build()
        runCatching { NotificationManagerCompat.from(context).notify(notificationId(id), n) }
    }

    private fun notificationId(id: Int) = 0x4A4C0000 + (id and 0xFFFF)
}
