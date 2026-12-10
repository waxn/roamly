package com.roamly.notify

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.roamly.MainActivity
import com.roamly.R

/**
 * Problems the app can only fix with the user's help, raised from background
 * work where there is no screen to show them on: a notification, plus (for the
 * sign-in one) a flag the You tab reads, so a dismissed notification is not the
 * only trace of uploads that have quietly stopped.
 */
object AppNotices {
    const val CHANNEL = "roamly_account"
    private const val PREFS = "roamly_notices"
    private const val KEY_SIGN_IN_SINCE = "sign_in_needed_since"
    private const val ID_SIGN_IN = 5101
    private const val ID_BACKGROUND_LOCATION = 5102
    private const val ID_LOCAL_NETWORK = 5103

    fun createChannel(manager: NotificationManager) {
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, "Uploads and account", NotificationManager.IMPORTANCE_DEFAULT).apply {
                description = "When uploads stop because you need to sign in again, or tracking needs a permission"
            }
        )
    }

    private fun prefs(context: Context) = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    /** The server refused this phone's credentials (401/403). Idempotent. */
    fun signInNeeded(context: Context) {
        val p = prefs(context)
        if (p.getLong(KEY_SIGN_IN_SINCE, 0L) == 0L) {
            p.edit().putLong(KEY_SIGN_IN_SINCE, System.currentTimeMillis()).apply()
        }
        post(context, ID_SIGN_IN, "Sign in to Roamly again",
            "Your server stopped accepting this phone. Uploads are waiting and will resume once you sign in.")
    }

    /** Set by [signInNeeded], cleared by a successful upload or a sign-in. */
    fun isSignInNeeded(context: Context): Boolean = prefs(context).getLong(KEY_SIGN_IN_SINCE, 0L) > 0L

    fun clearSignIn(context: Context) {
        if (isSignInNeeded(context)) prefs(context).edit().remove(KEY_SIGN_IN_SINCE).apply()
        cancel(context, ID_SIGN_IN)
    }

    /** Tracking could not start from the background without "Allow all the time". */
    fun backgroundLocationNeeded(context: Context) {
        post(context, ID_BACKGROUND_LOCATION, "Tracking stopped",
            "Android won't let Roamly track in the background. Open Roamly, or set location to “Allow all the time” in its app settings.")
    }

    fun clearBackgroundLocation(context: Context) = cancel(context, ID_BACKGROUND_LOCATION)

    /** Android 17+ is blocking the server on the local network (see [com.roamly.net.LocalNetwork]). */
    fun localNetworkNeeded(context: Context) {
        post(context, ID_LOCAL_NETWORK, "Uploads are blocked",
            "Android is blocking Roamly from your server on the local network. Open Roamly's app settings and allow Nearby devices.")
    }

    fun clearLocalNetwork(context: Context) = cancel(context, ID_LOCAL_NETWORK)

    private fun post(context: Context, id: Int, title: String, text: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        context.getSystemService(NotificationManager::class.java)?.let { createChannel(it) }
        val open = PendingIntent.getActivity(
            context, id, Intent(context, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val n = NotificationCompat.Builder(context, CHANNEL)
            .setSmallIcon(R.drawable.ic_roamly_mark)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setContentIntent(open)
            .setAutoCancel(true)
            .setOnlyAlertOnce(true)
            .build()
        runCatching { NotificationManagerCompat.from(context).notify(id, n) }
    }

    private fun cancel(context: Context, id: Int) {
        runCatching { NotificationManagerCompat.from(context).cancel(id) }
    }
}
