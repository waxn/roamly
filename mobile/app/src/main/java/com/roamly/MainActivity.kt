package com.roamly

import android.content.Intent
import android.os.Bundle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.Text
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.ui.Modifier
import androidx.fragment.app.FragmentActivity
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.roamly.data.local.LocationStore
import com.roamly.data.prefs.UserPreferences
import com.roamly.notes.QuickNoteLaunch
import com.roamly.notes.QuickNoteReminder
import com.roamly.tracking.TrackingCoordinator
import com.roamly.tracking.TrackingDatabase
import com.roamly.tracking.UploadWorker
import com.roamly.ui.RoamlyNavHost
import com.roamly.ui.theme.RoamlyTheme
import dagger.hilt.android.AndroidEntryPoint
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import javax.inject.Inject

@AndroidEntryPoint
// A FragmentActivity (a ComponentActivity) because BiometricPrompt needs one.
class MainActivity : FragmentActivity() {

    @Inject lateinit var prefs: UserPreferences
    @Inject lateinit var locationStore: LocationStore
    @Inject lateinit var db: TrackingDatabase
    @Inject lateinit var journalLock: com.roamly.security.JournalLock
    @Inject lateinit var familyRepository: com.roamly.data.repository.FamilyRepository

    /** True when the user tapped "Stop" in the tracking notification — drives the
     *  in-app confirmation dialog so the notification stop is gated too. */
    private val confirmStop = mutableStateOf(false)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        // A fresh Activity in a process that outlived the last one (the tracking
        // service keeps it) is the app being opened again; onDestroy isn't
        // guaranteed on a swipe-away, so lock journals here too.
        if (savedInstanceState == null) journalLock.appClosed()
        handleIntent(intent)
        // Only on a fresh launch: a recreated Activity (rotation, sign-out)
        // still carries the original intent and must not reopen the scanner.
        if (savedInstanceState == null) com.roamly.flights.IncomingShare.offer(intent)
        watchJournalUnlockRequests()
        setContent {
            val prefDarkMode by prefs.darkMode.collectAsState(initial = null)
            val haptics by prefs.hapticsEnabled.collectAsState(initial = true)
            com.roamly.ui.kit.HapticSettings.enabled = haptics
            val systemDark = isSystemInDarkTheme()
            val darkMode = prefDarkMode ?: systemDark
            // Bar icons follow the app's theme, not the phone's: forcing Day on a
            // phone in dark mode would otherwise leave white icons on a light page.
            androidx.compose.runtime.LaunchedEffect(darkMode) {
                val style = if (darkMode) androidx.activity.SystemBarStyle.dark(android.graphics.Color.TRANSPARENT)
                else androidx.activity.SystemBarStyle.light(android.graphics.Color.TRANSPARENT, android.graphics.Color.TRANSPARENT)
                enableEdgeToEdge(statusBarStyle = style, navigationBarStyle = style)
            }
            RoamlyTheme(darkTheme = darkMode) {
                Box(modifier = Modifier.fillMaxSize()) {
                    RoamlyNavHost()
                    com.roamly.ui.journals.JournalApprovalHost()

                    if (confirmStop.value) {
                        com.roamly.ui.kit.AtlasDialog(
                            title = "Stop tracking?",
                            onDismiss = { confirmStop.value = false },
                            confirmText = "Stop",
                            onConfirm = {
                                confirmStop.value = false
                                lifecycleScope.launch {
                                    TrackingCoordinator.stopCompletely(applicationContext, prefs)
                                }
                            },
                            dismissText = "Keep tracking",
                            destructive = true,
                            body = {
                                Text(
                                    "This turns location tracking completely off — including the " +
                                        "background keep-alive and starting on reboot. It stays off " +
                                        "until you turn it back on. Cached points still upload."
                                )
                            },
                        )
                    }
                }
            }
        }
    }

    /**
     * While the app is in front and the journal lock is on, look for a browser
     * waiting on this phone's approval every few seconds, so the dialog comes
     * up in real time even when the push is slow or the server has none set
     * up. A request that went away (approved elsewhere, denied, expired)
     * closes the dialog.
     */
    private fun watchJournalUnlockRequests() {
        val approvals = com.roamly.security.JournalApprovals
        lifecycleScope.launch {
            repeatOnLifecycle(androidx.lifecycle.Lifecycle.State.STARTED) {
                while (true) {
                    if (!prefs.sessionId.first().isNullOrBlank()) {
                        if (journalLock.status.value == com.roamly.security.JournalLock.Status.UNKNOWN) journalLock.refresh()
                        val on = journalLock.status.value == com.roamly.security.JournalLock.Status.LOCKED ||
                            journalLock.status.value == com.roamly.security.JournalLock.Status.UNLOCKED
                        if (on) {
                            val open = journalLock.pendingRequests()
                            val shown = approvals.pending.value
                            if (shown == null) {
                                open.firstOrNull()?.let {
                                    approvals.offer(com.roamly.security.JournalApprovals.Request(it.id, it.label.ifBlank { "a browser" }))
                                }
                            } else if (open.none { it.id == shown.id } && !approvals.busy) {
                                approvals.done()
                            }
                        }
                    }
                    kotlinx.coroutines.delay(UNLOCK_POLL_MS)
                }
            }
        }
    }

    override fun onStart() {
        super.onStart()
        AppReturns.started()
    }

    override fun onStop() {
        super.onStop()
        // A rotation isn't leaving the app.
        if (!isChangingConfigurations) AppReturns.stopped()
    }

    override fun onDestroy() {
        // Closed, not rotated: journals lock until the next unlock.
        if (isFinishing) journalLock.appClosed()
        super.onDestroy()
    }

    override fun onResume() {
        super.onResume()
        // Every time the app comes to the foreground, pull the delta from the
        // server into the local store (throttled). Keeps on-device history fresh
        // without the screens having to call the server themselves.
        lifecycleScope.launch {
            if (!prefs.sessionId.first().isNullOrBlank()) locationStore.syncIfDue()
        }
        // Home-screen widgets catch up with what the app is about to show (no-op without one placed).
        com.roamly.widget.WidgetUpdates.refreshIfStale(this)
        // Also force a *push* of any unsynced backlog. WorkManager can leave the upload
        // job asleep in exponential backoff (e.g. connectivity dropped mid-drive), which
        // a plain KEEP enqueue can't break — so opening the app would otherwise show
        // fresh local points that never reach the server. replace=true cancels the stuck
        // job and runs immediately; it's a no-op cost when the backlog is already empty.
        // Tracking that should be running but may not be (it can't come back from
        // the background without "Allow all the time"): the app is in front now,
        // which is enough to start it. A repeat start of a running service is a
        // cheap no-op. (tracking_active is no guide: a killed process never clears it.)
        lifecycleScope.launch { TrackingCoordinator.resumeTrackingIfNeeded(this@MainActivity, prefs) }
        lifecycleScope.launch {
            if (prefs.sessionId.first().isNullOrBlank()) return@launch
            com.roamly.security.PushRegistration.ensure(this@MainActivity, familyRepository, lifecycleScope)
        }
        lifecycleScope.launch {
            if (db.pointDao().unsyncedCount() > 0) {
                UploadWorker.scheduleNow(this@MainActivity, prefs.syncOnMobileData.first(), replace = true)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
        com.roamly.flights.IncomingShare.offer(intent)
    }

    private fun handleIntent(intent: Intent?) {
        // A home-screen widget was tapped: RoamlyNavHost opens its screen.
        com.roamly.widget.WidgetLaunch.offer(intent)
        if (intent?.getBooleanExtra(EXTRA_CONFIRM_STOP, false) == true) {
            confirmStop.value = true
        }
        if (intent?.getBooleanExtra(QuickNoteReminder.EXTRA_OPEN_QUICK_NOTE, false) == true) {
            // Consume the extra so a recreate (rotation, sign-out) doesn't reopen it.
            intent?.removeExtra(QuickNoteReminder.EXTRA_OPEN_QUICK_NOTE)
            QuickNoteReminder.dismiss(this)
            QuickNoteLaunch.request()
        }
    }

    companion object {
        const val ACTION_CONFIRM_STOP = "com.roamly.CONFIRM_STOP"
        const val EXTRA_CONFIRM_STOP = "confirm_stop"
        private const val UNLOCK_POLL_MS = 2_000L
    }
}
