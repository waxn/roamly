package com.roamly.ui.journals

import android.view.WindowManager
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Fingerprint
import androidx.compose.material.icons.rounded.Lock
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.ViewModel
import com.roamly.data.prefs.UserPreferences
import com.roamly.security.JournalLock
import com.roamly.security.findFragmentActivity
import com.roamly.ui.kit.AtlasButton
import com.roamly.ui.kit.AtlasField
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.kit.IconTile
import com.roamly.ui.theme.Atlas
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import javax.inject.Inject

/** Hands the singletons to composables (no state of its own). */
@HiltViewModel
class JournalLockViewModel @Inject constructor(
    val lock: JournalLock,
    val prefs: UserPreferences,
) : ViewModel()

/**
 * Shows [content] only while journals are unlocked (or the lock is off), and
 * the unlock panel otherwise. While unlocked with the lock on, the window is
 * FLAG_SECURE so the Recents thumbnail and screenshots don't show journal text.
 */
@Composable
fun JournalLockGate(content: @Composable () -> Unit) {
    val vm: JournalLockViewModel = hiltViewModel()
    val status by vm.lock.status.collectAsState()
    LaunchedEffect(Unit) { vm.lock.refresh() }
    when (status) {
        JournalLock.Status.UNKNOWN -> Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
            CircularProgressIndicator(color = Atlas.colors.accent)
        }
        JournalLock.Status.OFF -> content()
        JournalLock.Status.UNLOCKED -> {
            SecureWindow()
            content()
        }
        JournalLock.Status.LOCKED -> JournalUnlockPanel(vm, Modifier.fillMaxSize())
    }
}

@Composable
private fun SecureWindow() {
    val activity = LocalContext.current.findFragmentActivity() ?: return
    DisposableEffect(activity) {
        activity.window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        onDispose { activity.window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE) }
    }
}

/** PIN, this phone's own lock, or the password (+ 2FA), whichever applies. */
@Composable
fun JournalUnlockPanel(vm: JournalLockViewModel, modifier: Modifier = Modifier, onUnlocked: () -> Unit = {}) {
    val c = Atlas.colors
    val activity = LocalContext.current.findFragmentActivity()
    val scope = rememberCoroutineScope()
    val server by vm.lock.server.collectAsState()
    val method by vm.prefs.journalUnlockMethod.collectAsState(initial = null)
    var pin by rememberSaveable { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var totp by rememberSaveable { mutableStateOf("") }
    var usePassword by rememberSaveable { mutableStateOf(false) }
    var busy by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    var info by remember { mutableStateOf<String?>(null) }

    val phone = method == JournalLock.METHOD_PHONE
    val hasPin = server?.hasPin == true
    val lockedOut = server?.pinLockedOut == true

    fun run(block: suspend () -> JournalLock.Failure?) {
        if (busy) return
        busy = true
        error = null
        info = null
        scope.launch {
            val fail = block()
            busy = false
            if (fail == null) {
                pin = ""; password = ""; totp = ""
                onUnlocked()
            } else {
                if (fail.need == "password") usePassword = true
                error = fail.message.ifBlank { null }
            }
        }
    }

    fun unlockPhone() {
        if (activity != null) run { vm.lock.unlockWithPhone(activity) }
    }

    // Phone lock: ask straight away, as the phone's own lock screen would.
    LaunchedEffect(phone) { if (phone) unlockPhone() }

    Column(
        modifier
            .verticalScroll(rememberScrollState())
            .imePadding()
            .padding(horizontal = 28.dp, vertical = 32.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        IconTile(Icons.Rounded.Lock, tint = c.accent, size = 64.dp, iconSize = 30.dp)
        Spacer(Modifier.height(4.dp))
        Text("Journals are locked", style = MaterialTheme.typography.titleLarge, color = c.text)
        Text(
            when {
                usePassword -> "Unlock with your account password" + if (server?.totpEnabled == true) " and a code from your authenticator app." else "."
                phone -> "Use your fingerprint, face or screen lock."
                hasPin && !lockedOut -> "Enter your journal PIN."
                else -> "Unlock with your account password."
            },
            style = MaterialTheme.typography.bodyMedium, color = c.textMuted, textAlign = TextAlign.Center,
        )
        error?.let { ErrorNote(it) }
        info?.let { Text(it, style = MaterialTheme.typography.bodyMedium, color = c.textMuted, textAlign = TextAlign.Center) }

        if (usePassword || (!phone && (!hasPin || lockedOut))) {
            AtlasField(
                value = password, onValueChange = { password = it }, label = "Password",
                modifier = Modifier.fillMaxWidth(),
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, imeAction = ImeAction.Done),
            )
            if (server?.totpEnabled == true) {
                AtlasField(
                    value = totp, onValueChange = { totp = it.take(12) }, label = "Authenticator or backup code",
                    modifier = Modifier.fillMaxWidth(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number, imeAction = ImeAction.Done),
                )
            }
            AtlasButton(
                "Unlock", onClick = { run { vm.lock.unlockWithPassword(password, totp) } },
                modifier = Modifier.fillMaxWidth(), enabled = password.isNotEmpty(), loading = busy,
            )
            if (phone || (hasPin && !lockedOut)) {
                TextButton(onClick = { usePassword = false; error = null }) { Text("Back", color = c.accent) }
            }
        } else if (phone) {
            AtlasButton("Unlock", onClick = ::unlockPhone, icon = Icons.Rounded.Fingerprint,
                modifier = Modifier.fillMaxWidth(), loading = busy)
        } else {
            AtlasField(
                value = pin, onValueChange = { v -> pin = v.filter(Char::isDigit).take(8) }, label = "PIN",
                modifier = Modifier.fillMaxWidth(),
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword, imeAction = ImeAction.Done),
                keyboardActions = KeyboardActions(onDone = {
                    if (pin.length >= 4) run { unlockPin(vm, pin) }
                }),
            )
            AtlasButton(
                "Unlock", onClick = { run { unlockPin(vm, pin) } },
                modifier = Modifier.fillMaxWidth(), enabled = pin.length >= 4, loading = busy,
            )
        }

        if (!usePassword && (phone || (hasPin && !lockedOut))) {
            TextButton(onClick = { usePassword = true; error = null }) { Text("Use my password", color = c.accent) }
        }
        if (hasPin && server?.emailAvailable == true && !phone) {
            TextButton(onClick = {
                scope.launch {
                    error = null
                    val fail = vm.lock.emailPinReset()
                    if (fail == null) info = "Check your email for a link to set a new PIN."
                    else { error = fail.message; if (fail.need == "password") usePassword = true }
                }
            }) { Text("Forgot PIN?", color = c.accent) }
        }
        if (method == null && hasPin) {
            Text(
                "To unlock with your fingerprint instead, go to Settings → Privacy after unlocking.",
                style = MaterialTheme.typography.bodySmall, color = c.textMuted, textAlign = TextAlign.Center,
            )
        }
    }
}

/** A PIN that works on a phone that hadn't chosen a method makes this phone a PIN phone. */
private suspend fun unlockPin(vm: JournalLockViewModel, pin: String): JournalLock.Failure? {
    val fail = vm.lock.unlockWithPin(pin)
    if (fail == null && vm.prefs.journalUnlockMethod.first() == null) vm.lock.chooseExistingPin()
    return fail
}
