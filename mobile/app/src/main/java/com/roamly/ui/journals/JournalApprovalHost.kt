package com.roamly.ui.journals

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Lock
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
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
    val activity = context.findFragmentActivity()
    val scope = rememberCoroutineScope()
    val method by vm.prefs.journalUnlockMethod.collectAsState(initial = null)
    val phone = method == JournalLock.METHOD_PHONE
    var pin by remember(req.id) { mutableStateOf("") }
    var error by remember(req.id) { mutableStateOf<String?>(null) }
    var busy by remember(req.id) { mutableStateOf(false) }

    fun approve() {
        if (busy) return
        busy = true
        error = null
        scope.launch {
            val fail = if (phone && activity != null) vm.lock.approveWithPhone(activity, req.id, req.label)
            else vm.lock.approveWithPin(req.id, pin)
            busy = false
            if (fail == null) JournalApprovals.done(context)
            else error = fail.message.ifBlank { null }
        }
    }

    AtlasDialog(
        title = "Unlock journals on ${req.label}?",
        icon = Icons.Rounded.Lock,
        onDismiss = { JournalApprovals.done(context) },
        confirmText = if (phone) "Confirm it's me" else "Approve",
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
                if (!phone) {
                    AtlasField(
                        pin, { v -> pin = v.filter(Char::isDigit).take(8) }, Modifier.fillMaxWidth(),
                        label = "Journal PIN", visualTransformation = PasswordVisualTransformation(),
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                    )
                }
                error?.let { ErrorNote(it) }
            }
        },
    )
}
