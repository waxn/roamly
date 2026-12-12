package com.roamly.widget

import android.content.Context
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.glance.ColorFilter
import androidx.glance.GlanceId
import androidx.glance.GlanceModifier
import androidx.glance.Image
import androidx.glance.ImageProvider
import androidx.glance.LocalContext
import androidx.glance.LocalSize
import androidx.glance.action.clickable
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.LinearProgressIndicator
import androidx.glance.appwidget.SizeMode
import androidx.glance.appwidget.provideContent
import androidx.glance.layout.Alignment
import androidx.glance.layout.Column
import androidx.glance.layout.Row
import androidx.glance.layout.Spacer
import androidx.glance.layout.fillMaxHeight
import androidx.glance.layout.fillMaxSize
import androidx.glance.layout.fillMaxWidth
import androidx.glance.layout.height
import androidx.glance.layout.padding
import androidx.glance.layout.size
import androidx.glance.layout.width
import androidx.glance.text.Text
import androidx.glance.unit.ColorProvider
import com.roamly.R

/**
 * Achievements: level, title and progress to the next level; with room, the
 * newest badge tier earned and the badge closest to its next tier.
 */
class AchievementsWidget : GlanceAppWidget() {
    override val sizeMode = SizeMode.Responsive(setOf(SMALL, WIDE))

    override suspend fun provideGlance(context: Context, id: GlanceId) {
        val initial = loadEnv(context)
        val data = WidgetData(entryPoint(context).disk())
        provideContent {
            val (env, stamp) = currentEnv(initial)
            val c = remember(env.dark) { WidgetColors(env.dark) }
            val ctx = LocalContext.current
            val ach = remember(stamp) { data.achievements() }
            val open = openApp(ctx, WidgetDest.ACHIEVEMENTS)
            when {
                !env.signedIn -> SignedOut(c, ctx)
                ach == null -> WidgetMessage(c, "Achievements", "Updating…", open)
                ach.pending -> WidgetMessage(c, "Building your achievements", "The first scan runs on the server", open)
                else -> AchievementsContent(c, ach, LocalSize.current, ctx)
            }
        }
    }

    companion object {
        val SMALL = DpSize(120.dp, 120.dp)
        val WIDE = DpSize(250.dp, 120.dp)
    }
}

@Composable
private fun AchievementsContent(c: WidgetColors, a: AchSnapshot, size: DpSize, context: Context) {
    val wide = size.width >= AchievementsWidget.WIDE.width
    Row(
        GlanceModifier.fillMaxSize().widgetGround(c.bg).clickable(openApp(context, WidgetDest.ACHIEVEMENTS)).padding(16.dp),
    ) {
        Column(GlanceModifier.defaultWeight().fillMaxHeight()) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Medal(c.accent, 14)
                Spacer(GlanceModifier.width(5.dp))
                Text("Level", style = c.label(), maxLines = 1)
            }
            Text(a.level.toString(), style = c.figure(if (size.height < 140.dp) 26 else 30), maxLines = 1)
            Text(a.title.ifBlank { "Explorer" }, style = c.body(13), maxLines = 1)
            Spacer(GlanceModifier.defaultWeight())
            Bar(a.progress, c.accent, c.surfaceHigh)
            Spacer(GlanceModifier.height(4.dp))
            val toGo = (a.nextXp - a.xp).coerceAtLeast(0)
            Text(
                if (a.nextXp > 0) "${fmtCount(toGo)} XP to ${a.level + 1}" else "${fmtCount(a.xp)} XP",
                style = c.faint(11), maxLines = 1,
            )
        }
        if (wide) {
            Spacer(GlanceModifier.width(16.dp))
            // Each block in its own Column: a Glance container holds at most 10 children.
            Column(GlanceModifier.defaultWeight().fillMaxHeight()) {
                if (a.recentName != null) {
                    Column(GlanceModifier.fillMaxWidth().padding(bottom = 8.dp)) {
                        Text("Latest", style = c.label(11), maxLines = 1)
                        Row(verticalAlignment = Alignment.CenterVertically, modifier = GlanceModifier.padding(top = 2.dp)) {
                            Medal(c.tier(a.recentTier), 16)
                            Spacer(GlanceModifier.width(5.dp))
                            Text(a.recentName, style = c.body(13), maxLines = 1)
                        }
                        Text(WIDGET_TIER_NAMES[a.recentTier.coerceIn(0, 4)], style = c.faint(11), maxLines = 1)
                    }
                }
                if (a.almostName != null) {
                    Column(GlanceModifier.fillMaxWidth()) {
                        Text("Almost there", style = c.label(11), maxLines = 1)
                        Text(a.almostName, style = c.body(13), maxLines = 1, modifier = GlanceModifier.padding(top = 2.dp, bottom = 4.dp))
                        Bar(a.almostProgress, c.tier(a.almostNextTier), c.surfaceHigh)
                    }
                }
                Spacer(GlanceModifier.defaultWeight())
                Text("${a.unlocked} of ${a.total} badges", style = c.faint(11), maxLines = 1)
            }
        }
    }
}

@Composable
internal fun Medal(tint: ColorProvider, sizeDp: Int) {
    Image(
        ImageProvider(R.drawable.ic_widget_medal), contentDescription = null,
        modifier = GlanceModifier.size(sizeDp.dp), colorFilter = ColorFilter.tint(tint),
    )
}

@Composable
internal fun Bar(progress: Float, color: ColorProvider, track: ColorProvider, heightDp: Int = 6) {
    LinearProgressIndicator(
        progress = progress.coerceIn(0f, 1f),
        modifier = GlanceModifier.fillMaxWidth().height(heightDp.dp),
        color = color,
        backgroundColor = track,
    )
}

class AchievementsWidgetReceiver : RoamlyWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = AchievementsWidget()
}
