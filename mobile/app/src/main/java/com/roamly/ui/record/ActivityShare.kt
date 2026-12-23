package com.roamly.ui.record

import android.content.Intent
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.ContentCopy
import androidx.compose.material.icons.rounded.Link
import androidx.compose.material.icons.rounded.Share
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.roamly.data.api.ActivityShareDto
import com.roamly.data.api.ActivityShareRequest
import com.roamly.data.api.ActivityShareResponse
import com.roamly.data.api.RoamlyApi
import com.roamly.ui.kit.AtlasButton
import com.roamly.ui.kit.AtlasChip
import com.roamly.ui.kit.AtlasSheet
import com.roamly.ui.kit.ButtonKind
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.kit.Feel
import com.roamly.ui.kit.rememberHaptics
import com.roamly.ui.theme.Atlas
import com.roamly.ui.theme.AtlasType
import com.roamly.ui.theme.SquircleRadius
import com.roamly.ui.theme.SquircleShape
import dagger.hilt.android.lifecycle.HiltViewModel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import retrofit2.Response
import javax.inject.Inject

data class ActivityShareState(
    val loading: Boolean = true,
    val busy: Boolean = false,
    val share: ActivityShareDto? = null,
    val error: String? = null,
)

@HiltViewModel
class ActivityShareViewModel @Inject constructor(private val api: RoamlyApi) : ViewModel() {
    private val _state = MutableStateFlow(ActivityShareState())
    val state: StateFlow<ActivityShareState> = _state.asStateFlow()

    fun load(id: Int) { _state.value = ActivityShareState(); run("Couldn't check for a link.") { api.getActivityShare(id) } }
    fun share(id: Int, days: Int?) = run("The link wasn't saved.") { api.shareActivity(id, ActivityShareRequest(days)) }
    fun turnOff(id: Int) = run("The link is still on.") { api.unshareActivity(id) }

    private fun run(failure: String, call: suspend () -> Response<ActivityShareResponse>) {
        viewModelScope.launch {
            _state.update { it.copy(busy = true, error = null) }
            val r = runCatching { call() }.getOrNull()
            val body = r?.takeIf { it.isSuccessful }?.body()
            _state.update {
                if (body != null) ActivityShareState(loading = false, share = body.share)
                else it.copy(loading = false, busy = false, error = if (r?.code() == 404) "$failure Your server may need an update."
                    else "$failure Check your connection and try again.")
            }
        }
    }
}

private val ENDS = listOf(null to "No end", 1 to "1 day", 7 to "7 days", 30 to "30 days")

/** The public link to one activity: make it, send it, set when it ends, turn it off. */
@OptIn(androidx.compose.material3.ExperimentalMaterial3Api::class)
@Composable
fun ActivityShareSheet(id: Int, onClose: () -> Unit, viewModel: ActivityShareViewModel = hiltViewModel()) {
    val state by viewModel.state.collectAsState()
    LaunchedEffect(id) { viewModel.load(id) }
    val c = Atlas.colors
    val context = LocalContext.current
    val clipboard = LocalClipboardManager.current
    val haptics = rememberHaptics()
    var days by remember { mutableStateOf<Int?>(null) }
    AtlasSheet(onDismiss = onClose, title = "Share this activity") {
        Column(Modifier.verticalScroll(rememberScrollState()).padding(horizontal = 24.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Text("Anyone with the link can see this activity: its name, route, date, figures, charts, photos and captions, including anything you edit or add later. " +
                "They don't need an account. Notes, health figures, times of day and the rest of your account stay private.",
                style = MaterialTheme.typography.bodyMedium, color = c.textMuted)
            Text("The route shows exactly where you started and finished. If that is your home, crop both ends in Edit first.",
                style = MaterialTheme.typography.bodyMedium, color = c.text)
            state.error?.let { ErrorNote(it) }
            val share = state.share
            if (state.loading) {
                CircularProgressIndicator(Modifier.size(24.dp), strokeWidth = 2.dp, color = c.accent)
            } else {
                Text(if (share == null) "Link works for" else "Change when it ends", style = MaterialTheme.typography.labelMedium, color = c.textMuted)
                Row(Modifier.horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    ENDS.forEach { (d, label) ->
                        // A live link shows its own end date below; no chip claims to be it.
                        AtlasChip(label, selected = share == null && days == d, onClick = {
                            if (share == null) days = d else if (!state.busy) viewModel.share(id, d)
                        })
                    }
                }
                if (share == null) {
                    AtlasButton("Create link", { viewModel.share(id, days) }, Modifier.fillMaxWidth(), icon = Icons.Rounded.Link,
                        loading = state.busy, feel = Feel.Confirm)
                } else {
                    val shape = SquircleShape(SquircleRadius.control)
                    Box(Modifier.fillMaxWidth().clip(shape).background(c.surfaceHigh).border(1.dp, c.line, shape).padding(14.dp)) {
                        Text(share.url, style = AtlasType.mono, color = c.accent)
                    }
                    Text(share.expiresAt?.let { "Works until ${shortDate(it)}." } ?: "Works until you turn it off.",
                        style = MaterialTheme.typography.bodySmall, color = c.textMuted)
                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        AtlasButton("Copy", { clipboard.setText(AnnotatedString(share.url)); haptics.confirm() }, Modifier.weight(1f),
                            kind = ButtonKind.Secondary, compact = true, icon = Icons.Rounded.ContentCopy)
                        AtlasButton("Send", {
                            val send = Intent(Intent.ACTION_SEND).apply { type = "text/plain"; putExtra(Intent.EXTRA_TEXT, share.url) }
                            context.startActivity(Intent.createChooser(send, "Share activity"))
                        }, Modifier.weight(1f), compact = true, icon = Icons.Rounded.Share)
                    }
                    AtlasButton("Turn off link", { viewModel.turnOff(id) }, kind = ButtonKind.Danger, compact = true, enabled = !state.busy)
                }
            }
            Spacer(Modifier.height(16.dp))
        }
    }
}
