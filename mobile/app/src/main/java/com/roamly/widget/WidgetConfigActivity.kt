package com.roamly.widget

import android.appwidget.AppWidgetManager
import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Check
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.roamly.data.prefs.UserPreferences
import com.roamly.ui.kit.AtlasButton
import com.roamly.ui.kit.PushedScreen
import com.roamly.ui.kit.ListRow
import com.roamly.ui.kit.RowDivider
import com.roamly.ui.kit.RowGroup
import com.roamly.ui.theme.Atlas
import com.roamly.ui.theme.RoamlyTheme
import dagger.hilt.android.AndroidEntryPoint
import javax.inject.Inject

/**
 * Picks the period a Map or Overview widget draws. The launcher opens it when
 * the widget is reconfigured (long-press → settings); placing one skips it
 * (`configuration_optional`) and starts on [WidgetPeriod.DEFAULT].
 */
@AndroidEntryPoint
class WidgetConfigActivity : ComponentActivity() {
    @Inject lateinit var prefs: UserPreferences

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val appWidgetId = intent?.extras?.getInt(AppWidgetManager.EXTRA_APPWIDGET_ID, AppWidgetManager.INVALID_APPWIDGET_ID)
            ?: AppWidgetManager.INVALID_APPWIDGET_ID
        // Backing out leaves the widget as it was (or unplaced, on a launcher that configures first).
        setResult(RESULT_CANCELED, Intent().putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, appWidgetId))
        if (appWidgetId == AppWidgetManager.INVALID_APPWIDGET_ID) {
            finish()
            return
        }
        enableEdgeToEdge()
        setContent {
            val prefDark by prefs.darkMode.collectAsState(initial = null)
            RoamlyTheme(darkTheme = prefDark ?: isSystemInDarkTheme()) {
                var selected by remember { mutableStateOf(WidgetStore.period(this, appWidgetId)) }
                PushedScreen(title = "Map widget", onBack = { finish() }, subtitle = "The stretch of time it shows") {
                    Column(Modifier.padding(horizontal = 16.dp).navigationBarsPadding()) {
                        Spacer(Modifier.height(8.dp))
                        RowGroup {
                            WidgetPeriod.entries.forEachIndexed { i, p ->
                                if (i > 0) RowDivider(inset = 16.dp)
                                ListRow(
                                    title = p.label,
                                    showChevron = false,
                                    trailing = if (p == selected) {
                                        { Icon(Icons.Rounded.Check, null, tint = Atlas.colors.accent, modifier = Modifier.size(20.dp)) }
                                    } else null,
                                ) { selected = p }
                            }
                        }
                        Spacer(Modifier.height(10.dp))
                        Text(
                            "Tap the period on the widget to step through these without opening this screen.",
                            style = MaterialTheme.typography.bodySmall, color = Atlas.colors.textMuted,
                            modifier = Modifier.padding(horizontal = 4.dp),
                        )
                        Spacer(Modifier.height(20.dp))
                        AtlasButton("Done", onClick = { save(appWidgetId, selected) }, modifier = Modifier.fillMaxWidth())
                    }
                }
            }
        }
    }

    private fun save(appWidgetId: Int, period: WidgetPeriod) {
        WidgetStore.setPeriod(this, appWidgetId, period)
        WidgetUpdates.refreshNow(this, mapsOnly = true, appWidgetId = appWidgetId)
        WidgetUpdates.refreshIfStale(this)
        setResult(RESULT_OK, Intent().putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, appWidgetId))
        finish()
    }
}
