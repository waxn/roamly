package com.roamly.ui.update

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.SystemUpdate
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.roamly.data.api.VersionInfo
import com.roamly.ui.kit.AtlasDialog
import com.roamly.ui.kit.Foldout
import com.roamly.ui.theme.Atlas

/** Separates the written summary from the commit list in a release body (see mobile-release.yml). */
private const val COMMITS_MARKER = "<!-- commits -->"

/** One displayable line of the release notes. */
private sealed class NoteLine {
    data class Heading(val text: String) : NoteLine()
    data class Bullet(val text: String) : NoteLine()
    data class Plain(val text: String) : NoteLine()
}

/** Reduce GitHub-flavoured release notes to headings, bullets and plain lines. */
private fun parseNotes(raw: String): List<NoteLine> {
    fun clean(s: String) = s
        .replace(Regex("\\[([^\\]]+)]\\([^)]*\\)"), "$1")
        .replace("**", "").replace("`", "").trim()
    return raw.lines().mapNotNull { line ->
        val t = line.trim()
        when {
            t.isEmpty() -> null
            t.startsWith("**Full Changelog**", ignoreCase = true) -> null
            t.startsWith("#") -> clean(t.trimStart('#')).takeIf { it.isNotEmpty() }?.let(NoteLine::Heading)
            t.startsWith("* ") || t.startsWith("- ") ->
                clean(t.drop(2)).takeIf { it.isNotEmpty() }?.let(NoteLine::Bullet)
            else -> clean(t).takeIf { it.isNotEmpty() }?.let(NoteLine::Plain)
        }
    }
}

/**
 * "What's new" for the available build, centred over the app, with Install at
 * the bottom. Close just dismisses it; Install starts the download.
 */
@Composable
fun ChangelogDialog(
    info: VersionInfo,
    currentVersion: String,
    onInstall: () -> Unit,
    onClose: () -> Unit,
) {
    val c = Atlas.colors
    // Body = written summary, then COMMITS_MARKER, then one commit subject per line.
    val (lines, commits) = remember(info.releaseNotes) {
        val parts = info.releaseNotes.split(COMMITS_MARKER, limit = 2)
        parseNotes(parts[0]) to parseNotes(parts.getOrElse(1) { "" })
    }
    var showCommits by remember { mutableStateOf(false) }
    AtlasDialog(
        title = "What's new in ${info.versionName}",
        onDismiss = onClose,
        confirmText = "Install",
        onConfirm = onInstall,
        dismissText = "Close",
        icon = Icons.Rounded.SystemUpdate,
        body = {
            Column(
                Modifier.heightIn(max = 360.dp).verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                if (currentVersion.isNotBlank()) {
                    Text("You have $currentVersion", style = MaterialTheme.typography.bodySmall, color = c.textFaint)
                }
                if (lines.isEmpty() && commits.isEmpty()) {
                    Text(
                        "No release notes were published for this version.",
                        style = MaterialTheme.typography.bodyMedium, color = c.textMuted,
                    )
                }
                lines.forEach { l ->
                    when (l) {
                        is NoteLine.Heading -> Text(
                            l.text, style = MaterialTheme.typography.titleSmall,
                            fontWeight = FontWeight.SemiBold, color = c.text, modifier = Modifier.padding(top = 4.dp),
                        )
                        is NoteLine.Bullet -> Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Text("•", style = MaterialTheme.typography.bodyMedium, color = c.accent)
                            Text(l.text, style = MaterialTheme.typography.bodyMedium, color = c.text)
                        }
                        is NoteLine.Plain -> Text(l.text, style = MaterialTheme.typography.bodyMedium, color = c.textMuted)
                    }
                }
                if (commits.isNotEmpty()) {
                    Foldout(
                        title = "All changes", open = showCommits, onToggle = { showCommits = !showCommits },
                        badge = commits.size.toString(),
                    ) {
                        Column(verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.padding(top = 6.dp)) {
                            commits.forEach { l ->
                                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    Text("•", style = MaterialTheme.typography.bodySmall, color = c.textFaint)
                                    Text(
                                        (l as? NoteLine.Bullet)?.text ?: (l as? NoteLine.Plain)?.text.orEmpty(),
                                        style = MaterialTheme.typography.bodySmall, color = c.textMuted,
                                    )
                                }
                            }
                        }
                    }
                }
            }
        },
    )
}
