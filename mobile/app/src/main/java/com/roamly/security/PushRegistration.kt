package com.roamly.security

import android.content.Context
import android.os.Build
import android.util.Log
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import com.roamly.data.repository.FamilyRepository
import com.roamly.data.repository.Result
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

/**
 * Makes sure the server has this install's push token, once per app run.
 *
 * FamilyPushService.onNewToken only fires when Firebase mints or rotates the
 * token, and skips registration when nobody is signed in at that moment (a
 * fresh install), so most phones never registered and got no push at all:
 * no "Unlock journals?" approvals, no family alerts. Re-registering is
 * idempotent on the server. A no-op in a build without google-services.json.
 */
object PushRegistration {
    @Volatile private var done = false

    fun ensure(context: Context, family: FamilyRepository, scope: CoroutineScope) {
        if (done) return
        if (runCatching { FirebaseApp.getApps(context).isEmpty() }.getOrDefault(true)) return
        runCatching {
            FirebaseMessaging.getInstance().token.addOnSuccessListener { token ->
                if (token.isNullOrBlank()) return@addOnSuccessListener
                scope.launch {
                    val label = "${Build.MANUFACTURER} ${Build.MODEL}".trim()
                    if (family.registerPushToken(token, label) is Result.Success) done = true
                }
            }
        }.onFailure { Log.w("PushRegistration", "Could not read the push token", it) }
    }
}
