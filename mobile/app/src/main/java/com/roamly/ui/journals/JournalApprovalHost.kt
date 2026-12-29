package com.roamly.ui.journals

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.activity.compose.LocalActivity
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Fingerprint
import androidx.compose.material.icons.rounded.Lock
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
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
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.fragment.app.FragmentActivity
import androidx.hilt.navigation.compose.hiltViewModel
import com.roamly.security.JournalApprovals
import com.roamly.security.JournalLock
import com.roamly.security.findFragmentActivity
import com.roamly.ui.kit.AtlasDialog
import com.roamly.ui.kit.AtlasField
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.theme.Atlas
import kotlinx.coroutines.launch

/**
 * The "approve on my phone" dialog: a browser asked to unlock journals. This
 * phone confirms with its own unlock (fingerprint/face/screen lock, or the
 * Roamly PIN), and the browser's poll picks the approval up.
 */
@Composable
fun JournalApprovalHost() {
    val request by JournalApprovals.pending.collectAsState()
    val req = request ?: return
    val vm: JournalLockViewModel = hiltViewModel()
    val c = Atlas.colors
    val context = LocalContext.current
    // LocalActivity first: the dialog's own context can be a wrapper.
    val activity = (LocalActivity.current as? FragmentActivity) ?: context.findFragmentActivity()
    val scope = rememberCoroutineScope()
    val server by vm.lock.server.collectAsState()
    // LOADING until DataStore answers, so the PIN field doesn't flash up on a
    // phone that is set up for its own lock.
    val token by remember { vm.prefs.journalDeviceToken }.collectAsState(initial = LOADING)
    var usePin by remember(req.id) { mutableStateOf(false) }
    var pin by remember(req.id) { mutableStateOf("") }
    var error by remember(req.id) { mutableStateOf<String?>(null) }
    var busy by remember(req.id) { mutableStateOf(false) }
    LaunchedEffect(Unit) { if (vm.lock.server.value == null) vm.lock.refresh() }
    if (token == LOADING) return

    // An enrolled phone approves with its own lock; anything else needs the PIN.
    val phone = token != null && !usePin
    val hasPin = server?.hasPin == true
    val canApprove = phone || hasPin

    fun approve() {
        if (busy) return
        error = null
        if (!phone && pin.length < 4) { error = "Enter your journal PIN."; return }
        if (phone && activity == null) {
            error = "Couldn't show the fingerprint prompt." + if (hasPin) " Use your PIN instead." else ""
            if (hasPin) usePin = true
            return
        }
        busy = true
        JournalApprovals.busy = true
        scope.launch {
            val fail = if (phone) vm.lock.approveWithPhone(activity!!, req.id, req.label)
            else vm.lock.approveWithPin(req.id, pin)
            busy = false
            JournalApprovals.busy = false
            if (fail == null) JournalApprovals.done(context)
            else error = fail.message.ifBlank { null }
        }
    }

    AtlasDialog(
        title = "Unlock journals on ${req.label}?",
        icon = if (phone) Icons.Rounded.Fingerprint else Icons.Rounded.Lock,
        onDismiss = { JournalApprovals.done(context) },
        confirmText = when { !canApprove -> null; phone -> "Confirm it's me"; else -> "Approve" },
        onConfirm = ::approve,
        dismissText = "Deny",
        onDismissAction = {
            scope.launch { vm.lock.deny(req.id) }
            JournalApprovals.done(context)
        },
        body = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(
                    "Someone signed in as you asked to open your journals in ${req.label}. " +
                        "Only approve it if that was you, just now.",
                    style = MaterialTheme.typography.bodyMedium, color = c.textMuted,
                )
                when {
                    phone -> {
                        Text("You'll confirm with your fingerprint, face or screen lock.",
                            style = MaterialTheme.typography.bodySmall, color = c.textMuted)
                        if (hasPin) TextButton(onClick = { usePin = true; error = null }) {
                            Text("Use my PIN instead", color = c.accent)
                        }
                    }
                    hasPin -> {
                        AtlasField(
                            pin, { v -> pin = v.filter(Char::isDigit).take(8) }, Modifier.fillMaxWidth(),
                            label = "Journal PIN", visualTransformation = PasswordVisualTransformation(),
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword, imeAction = ImeAction.Done),
                            keyboardActions = KeyboardActions(onDone = { approve() }),
                        )
                        if (token == null) Text(
                            "To approve with your fingerprint instead, turn on Phone lock in Settings → Privacy.",
                            style = MaterialTheme.typography.bodySmall, color = c.textMuted,
                        )
                    }
                    else -> Text(
                        "This phone isn't set up to approve. Turn on Phone lock in Settings → Privacy, " +
                            "or unlock in the browser with your password.",
                        style = MaterialTheme.typography.bodyMedium, color = c.text,
                    )
                }
                error?.let { ErrorNote(it) }
            }
        },
    )
}

private const val LOADING = "\u0000loading"
