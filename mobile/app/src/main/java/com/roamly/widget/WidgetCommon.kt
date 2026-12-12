package com.roamly.widget

import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.compose.runtime.Composable
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.intPreferencesKey
import androidx.datastore.preferences.core.longPreferencesKey
import androidx.glance.ColorFilter
import androidx.glance.GlanceModifier
import androidx.glance.ImageProvider
import androidx.glance.action.Action
import androidx.glance.action.clickable
import androidx.glance.appwidget.action.actionStartActivity
import androidx.glance.appwidget.appWidgetBackground
import androidx.glance.appwidget.cornerRadius
import androidx.glance.background
import androidx.glance.currentState
import androidx.glance.layout.Alignment
import androidx.glance.layout.Box
import androidx.glance.layout.Column
import androidx.glance.layout.Spacer
import androidx.glance.layout.fillMaxSize
import androidx.glance.layout.height
import androidx.glance.layout.padding
import androidx.glance.text.Text
import androidx.glance.text.TextAlign
import androidx.glance.text.TextStyle
import androidx.glance.unit.ColorProvider
import com.roamly.MainActivity
import com.roamly.R
import com.roamly.data.cache.DiskCache
import com.roamly.data.prefs.UserPreferences
import dagger.hilt.EntryPoint
import dagger.hilt.InstallIn
import dagger.hilt.android.EntryPointAccessors
import dagger.hilt.components.SingletonComponent
import kotlinx.coroutines.flow.first

/** Glance classes are built by the framework, not Hilt; they reach the graph through this. */
@EntryPoint
@InstallIn(SingletonComponent::class)
interface WidgetEntryPoint {
    fun disk(): DiskCache
    fun prefs(): UserPreferences
}

internal fun entryPoint(context: Context): WidgetEntryPoint =
    EntryPointAccessors.fromApplication(context.applicationContext, WidgetEntryPoint::class.java)

/** What every widget needs to know about the app before drawing: signed in, and its theme switch. */
internal data class WidgetEnv(val signedIn: Boolean, val dark: Boolean?)

internal suspend fun loadEnv(context: Context): WidgetEnv {
    val prefs = entryPoint(context).prefs()
    return WidgetEnv(!prefs.sessionId.first().isNullOrBlank(), prefs.darkMode.first())
}

// Glance state per widget. A repaint writes these before update(): Glance keeps a
// running session's composition, so content that read nothing from state would not
// recompose and would keep showing what it read when the session started.
internal val KEY_STAMP = longPreferencesKey("stamp")
internal val KEY_SIGNED_IN = booleanPreferencesKey("signed_in")
/** -1 follow the phone, 0 Day, 1 Night. */
internal val KEY_DARK = intPreferencesKey("dark")

internal fun WidgetEnv.darkCode() = when (dark) { null -> -1; true -> 1; false -> 0 }

/** The env as last written to this widget's state (falling back to [initial]), plus the repaint stamp. */
@Composable
internal fun currentEnv(initial: WidgetEnv): Pair<WidgetEnv, Long> {
    val stamp = currentState(KEY_STAMP) ?: 0L
    val signedIn = currentState(KEY_SIGNED_IN) ?: initial.signedIn
    val dark = when (currentState(KEY_DARK)) { null -> initial.dark; -1 -> null; 1 -> true; else -> false }
    return WidgetEnv(signedIn, dark) to stamp
}

// ── Opening the app ─────────────────────────────────────────────────────────

/** Where a widget tap lands, handed to RoamlyNavHost through [WidgetLaunch]. */
enum class WidgetDest { STATS, ACHIEVEMENTS, MAP }

internal fun openApp(context: Context, dest: WidgetDest, period: WidgetPeriod? = null): Action =
    actionStartActivity(
        Intent(context, MainActivity::class.java).apply {
            // A distinct action per target keeps each widget's PendingIntent its own.
            action = "com.roamly.widget.OPEN_${dest.name}_${period?.key ?: ""}"
            putExtra(WidgetLaunch.EXTRA_DEST, dest.name)
            period?.let { putExtra(WidgetLaunch.EXTRA_PERIOD, it.key) }
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        },
    )

// ── Shapes ──────────────────────────────────────────────────────────────────

/** The widget's own ground: the launcher's corner radius on Android 12+, a 20 dp drawable before. */
internal fun GlanceModifier.widgetGround(color: ColorProvider): GlanceModifier =
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        appWidgetBackground().background(color).cornerRadius(android.R.dimen.system_app_widget_background_radius)
    } else {
        appWidgetBackground().background(ImageProvider(R.drawable.widget_round_bg), colorFilter = ColorFilter.tint(color))
    }

/** A rounded fill for chips and bars (corner radius needs Android 12; older phones get the drawable). */
internal fun GlanceModifier.rounded(color: ColorProvider, radius: Dp = 10.dp): GlanceModifier =
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) background(color).cornerRadius(radius)
    else background(ImageProvider(R.drawable.widget_chip_bg), colorFilter = ColorFilter.tint(color))

// ── Shared states ───────────────────────────────────────────────────────────

/** A centred two-line note filling the widget: signed out, still loading, nothing yet. */
@Composable
internal fun WidgetMessage(c: WidgetColors, title: String, body: String, onClick: Action) {
    Box(
        GlanceModifier.fillMaxSize().widgetGround(c.bg).clickable(onClick).padding(16.dp),
        contentAlignment = Alignment.Center,
    ) {
        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Text(title, style = TextStyle(color = c.text, fontSize = c.body().fontSize, fontWeight = c.body().fontWeight, textAlign = TextAlign.Center), maxLines = 2)
            Spacer(GlanceModifier.height(4.dp))
            Text(body, style = TextStyle(color = c.textMuted, fontSize = c.label().fontSize, textAlign = TextAlign.Center), maxLines = 3)
        }
    }
}

@Composable
internal fun SignedOut(c: WidgetColors, context: Context) =
    WidgetMessage(c, "Roamly", "Open the app to sign in", openApp(context, WidgetDest.MAP))

/**
 * How the overview splits its area: a wide, short widget puts the map on the
 * left; anything squarer stacks the map over a [PANEL_H] strip of figures. The
 * refresh worker renders the map bitmap for [map], so both sides must agree.
 */
internal data class OverviewLayout(val side: Boolean, val map: DpSize) {
    companion object {
        val PANEL_H = 94.dp
        fun of(size: DpSize): OverviewLayout =
            if (size.width >= size.height * 1.7f) OverviewLayout(true, DpSize(size.width * 0.48f, size.height))
            else OverviewLayout(false, DpSize(size.width, (size.height - PANEL_H).coerceAtLeast(56.dp)))
    }
}
