package com.roamly.receiver

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow

/**
 * Receives the outcome of a [PackageInstaller] session started by the in-app
 * updater. When the system needs the user to confirm (always, for the first
 * install by this app; not for later updates it can do unattended), it hands us
 * the confirmation screen to launch.
 */
class InstallResultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        if (status == PackageInstaller.STATUS_SUCCESS) return
        if (status != PackageInstaller.STATUS_PENDING_USER_ACTION) {
            // Every STATUS_FAILURE*: the update did not go in. Say so in the update
            // banner rather than leaving it looking like nothing happened.
            val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)
            Log.w("InstallResult", "Update install failed: status=$status $msg")
            failures.value = failureText(status)
            return
        }
        @Suppress("DEPRECATION")
        val confirm: Intent? = if (Build.VERSION.SDK_INT >= 33) {
            intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
        } else {
            intent.getParcelableExtra(Intent.EXTRA_INTENT)
        }
        confirm?.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)?.let { runCatching { context.startActivity(it) } }
    }

    companion object {
        /** The latest failed install, for the update banner; null once shown. */
        val failures = MutableStateFlow<String?>(null)

        internal fun failureText(status: Int): String = when (status) {
            PackageInstaller.STATUS_FAILURE_ABORTED -> "Update cancelled"
            PackageInstaller.STATUS_FAILURE_STORAGE -> "Not enough space to install the update"
            PackageInstaller.STATUS_FAILURE_CONFLICT -> "The update conflicts with the installed app"
            PackageInstaller.STATUS_FAILURE_INCOMPATIBLE -> "This update can't be installed on this phone"
            PackageInstaller.STATUS_FAILURE_BLOCKED -> "Android blocked the update"
            PackageInstaller.STATUS_FAILURE_INVALID -> "The update file was invalid"
            else -> "The update couldn't be installed"
        }
    }
}
