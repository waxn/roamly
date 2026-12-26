package com.roamly.ui.settings

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Fingerprint
import androidx.compose.material.icons.rounded.Lock
import androidx.compose.material.icons.rounded.LockOpen
import androidx.compose.material.icons.rounded.Pin
import androidx.compose.material.icons.rounded.VisibilityOff
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import com.roamly.security.BiometricGate
import com.roamly.security.JournalLock
import com.roamly.security.findFragmentActivity
import com.roamly.ui.journals.JournalLockViewModel
import com.roamly.ui.journals.JournalUnlockPanel
import com.roamly.ui.kit.AtlasDialog
import com.roamly.ui.kit.AtlasField
import com.roamly.ui.kit.AtlasSheet
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.kit.ListRow
import com.roamly.ui.kit.RowDivider
import com.roamly.ui.kit.RowGroup
import com.roamly.ui.kit.SectionTitle
import com.roamly.ui.kit.ToggleRow
import com.roamly.ui.theme.Atlas
import kotlinx.coroutines.launch

/** Which form the Privacy section has open. */
private enum class LockForm { CHOOSE, PHONE_PASSWORD, PIN, DISABLE }

/**
 * Settings → Privacy: the journal lock (account-wide, but each phone picks how
 * it unlocks) and hiding quick notes on the map.
 */
@Composable
fun PrivacySettings() {
    val vm: JournalLockViewModel = hiltViewModel()
    val c = Atlas.colors
    val context = LocalContext.current
    val activity = context.findFragmentActivity()
    val scope = rememberCoroutineScope()
    val server by vm.lock.server.collectAsState()
    val status by vm.lock.status.collectAsState()
    val method by vm.prefs.journalUnlockMethod.collectAsState(initial = null)
    val hideNotes by vm.prefs.hideQuickNotes.collectAsState(initial = false)
    var form by remember { mutableStateOf<LockForm?>(null) }
    var unlockFirst by remember { mutableStateOf<(() -> Unit)?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(Unit) { vm.lock.refresh() }

    val enabled = server?.enabled == true
    // Approving a browser's unlock arrives as a notification.
    val notifPermission = androidx.activity.compose.rememberLauncherForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.RequestPermission()) { }
    fun askForNotifications() {
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.TIRAMISU &&
            androidx.core.content.ContextCompat.checkSelfPermission(context, android.Manifest.permission.POST_NOTIFICATIONS) !=
            android.content.pm.PackageManager.PERMISSION_GRANTED
        ) notifPermission.launch(android.Manifest.permission.POST_NOTIFICATIONS)
    }
    val phoneReason = remember(context) { BiometricGate.unavailableReason(context) }

    /** Run [then] now if journals are unlocked here, else after an unlock. */
    fun whenUnlocked(then: () -> Unit) {
        if (!enabled || status == JournalLock.Status.UNLOCKED) then() else unlockFirst = then
    }

    fun enrollPhone(password: String?) {
        val act = activity ?: return
        scope.launch {
            val fail = vm.lock.enrollPhone(act, password)
            if (fail == null) form = null
            else if (fail.message.isNotBlank()) error = fail.message
        }
    }

    SectionTitle("Privacy", Modifier.padding(top = 22.dp))
    RowGroup {
        ToggleRow(
            "Lock journals", enabled, { on ->
                error = null
                if (on) askForNotifications()
                form = if (on) LockForm.CHOOSE else LockForm.DISABLE
            },
            subtitle = if (enabled) "Ask before Journals open, and before Ask reads a journal. Locks again when you leave the app."
            else "Ask for your fingerprint, face or a PIN before Journals open",
            icon = Icons.Rounded.Lock, iconTint = c.accent,
        )
        if (enabled) {
            RowDivider()
            ListRow(
                "Unlock on this phone with",
                subtitle = when (method) {
                    JournalLock.METHOD_PHONE -> "Fingerprint, face or screen lock"
                    JournalLock.METHOD_PIN -> "Roamly PIN"
                    else -> "Not chosen yet"
                },
                icon = if (method == JournalLock.METHOD_PHONE) Icons.Rounded.Fingerprint else Icons.Rounded.Pin,
                iconTint = c.accent,
            ) { error = null; whenUnlocked { form = LockForm.CHOOSE } }
            RowDivider()
            ListRow(if (server?.hasPin == true) "Change the PIN" else "Set a PIN",
                subtitle = "One PIN for the website and every phone set to use it",
                icon = Icons.Rounded.Pin, iconTint = c.accent) { error = null; whenUnlocked { form = LockForm.PIN } }
            if (status == JournalLock.Status.UNLOCKED) {
                RowDivider()
                ListRow("Lock now", icon = Icons.Rounded.LockOpen, iconTint = c.accent) { vm.lock.lock() }
            }
        }
        RowDivider()
        ToggleRow("Hide quick notes on the map", hideNotes, { on ->
            scope.launch { vm.lock.setHideQuickNotes(on)?.let { error = it.message } }
        }, subtitle = "The \"what I did today\" pill. Your notes are kept.", icon = Icons.Rounded.VisibilityOff, iconTint = c.accent)
    }
    error?.let { ErrorNote(it, Modifier.padding(top = 8.dp)) }

    when (form) {
        LockForm.CHOOSE -> AtlasDialog(
            title = "How should this phone unlock journals?",
            onDismiss = { form = null },
            confirmText = "Phone lock",
            onConfirm = {
                if (phoneReason != null) error = phoneReason.also { form = null }
                else if (enabled) { form = null; enrollPhone(null) }
                else form = LockForm.PHONE_PASSWORD
            },
            dismissText = "Roamly PIN",
            onDismissAction = {
                form = if (enabled && server?.hasPin == true) {
                    scope.launch { vm.lock.chooseExistingPin() }
                    null
                } else LockForm.PIN
            },
            body = {
                Text(
                    "Phone lock uses your fingerprint, face, or this phone's own PIN or pattern. " +
                        "A Roamly PIN is one code for the website and any phone set to use it." +
                        if (!enabled) " Either way, the lock covers your journals everywhere you sign in." else "",
                    style = MaterialTheme.typography.bodyMedium, color = c.textMuted,
                )
            },
        )
        LockForm.PHONE_PASSWORD -> PasswordDialog(
            title = "Confirm it's you", confirm = "Continue", totp = false,
            onDismiss = { form = null },
        ) { password, _ -> enrollPhone(password); null }
        LockForm.PIN -> PinDialog(onDismiss = { form = null }) { pin, password ->
            vm.lock.usePin(pin, password).also { if (it == null) form = null }
        }
        LockForm.DISABLE -> PasswordDialog(
            title = "Turn off the journal lock?", confirm = "Turn off", totp = server?.totpEnabled == true,
            onDismiss = { form = null },
            note = "This removes the PIN and every phone set up to unlock, on all your devices.",
        ) { password, totp -> vm.lock.disable(password, totp).also { if (it == null) form = null } }
        null -> Unit
    }

    unlockFirst?.let { then ->
        AtlasSheet(onDismiss = { unlockFirst = null }) {
            JournalUnlockPanel(vm, Modifier.fillMaxWidth()) {
                unlockFirst = null
                then()
            }
        }
    }
}

@Composable
private fun PasswordDialog(
    title: String,
    confirm: String,
    totp: Boolean,
    onDismiss: () -> Unit,
    note: String? = null,
    submit: suspend (password: String, totp: String?) -> JournalLock.Failure?,
) {
    val c = Atlas.colors
    val scope = rememberCoroutineScope()
    var password by remember { mutableStateOf("") }
    var code by remember { mutableStateOf("") }
    var error by remember { mutableStateOf<String?>(null) }
    AtlasDialog(
        title = title, onDismiss = onDismiss, confirmText = confirm, holdToConfirm = false,
        onConfirm = { scope.launch { submit(password, code.ifBlank { null })?.let { error = it.message.ifBlank { null } } } },
        body = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                note?.let { Text(it, style = MaterialTheme.typography.bodyMedium, color = c.textMuted) }
                AtlasField(password, { password = it }, Modifier.fillMaxWidth(), label = "Account password",
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password))
                if (totp) AtlasField(code, { code = it.take(12) }, Modifier.fillMaxWidth(), label = "Authenticator or backup code",
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number))
                error?.let { ErrorNote(it) }
            }
        },
    )
}

@Composable
private fun PinDialog(onDismiss: () -> Unit, submit: suspend (pin: String, password: String) -> JournalLock.Failure?) {
    val c = Atlas.colors
    val scope = rememberCoroutineScope()
    var pin by remember { mutableStateOf("") }
    var pin2 by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var error by remember { mutableStateOf<String?>(null) }
    AtlasDialog(
        title = "Journal PIN", onDismiss = onDismiss, confirmText = "Save",
        onConfirm = {
            when {
                pin.length !in 4..8 -> error = "A PIN is 4 to 8 digits."
                pin != pin2 -> error = "The two PINs don't match."
                else -> scope.launch { submit(pin, password)?.let { error = it.message.ifBlank { null } } }
            }
        },
        body = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text("One PIN for the website and every phone set to use it. A new PIN locks them all again.",
                    style = MaterialTheme.typography.bodyMedium, color = c.textMuted)
                val digits = KeyboardOptions(keyboardType = KeyboardType.NumberPassword)
                AtlasField(pin, { v -> pin = v.filter(Char::isDigit).take(8) }, Modifier.fillMaxWidth(), label = "New PIN",
                    visualTransformation = PasswordVisualTransformation(), keyboardOptions = digits)
                AtlasField(pin2, { v -> pin2 = v.filter(Char::isDigit).take(8) }, Modifier.fillMaxWidth(), label = "Repeat the PIN",
                    visualTransformation = PasswordVisualTransformation(), keyboardOptions = digits)
                AtlasField(password, { password = it }, Modifier.fillMaxWidth(), label = "Account password",
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password))
                error?.let { ErrorNote(it) }
            }
        },
    )
}
