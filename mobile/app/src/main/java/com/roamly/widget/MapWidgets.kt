package com.roamly.widget

import android.appwidget.AppWidgetManager
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Bundle
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.glance.GlanceId
import androidx.glance.GlanceModifier
import androidx.glance.Image
import androidx.glance.ImageProvider
import androidx.glance.LocalContext
import androidx.glance.LocalSize
import androidx.glance.action.ActionParameters
import androidx.glance.action.clickable
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.GlanceAppWidgetManager
import androidx.glance.appwidget.GlanceAppWidgetReceiver
import androidx.glance.appwidget.SizeMode
import androidx.glance.appwidget.action.ActionCallback
import androidx.glance.appwidget.action.actionRunCallback
import androidx.glance.appwidget.provideContent
import androidx.glance.layout.Alignment
import androidx.glance.layout.Box
import androidx.glance.layout.Column
import androidx.glance.layout.ContentScale
import androidx.glance.layout.Row
import androidx.glance.layout.Spacer
import androidx.glance.layout.fillMaxHeight
import androidx.glance.layout.fillMaxSize
import androidx.glance.layout.fillMaxWidth
import androidx.glance.layout.height
import androidx.glance.layout.padding
import androidx.glance.layout.width
import androidx.glance.text.FontWeight
import androidx.glance.text.Text
import androidx.glance.text.TextStyle
import com.roamly.ui.kit.Units

/** The map bitmap the refresh worker drew for this widget, or null before the first render. */
private fun loadMap(context: Context, appWidgetId: Int): Bitmap? {
    val f = WidgetStore.mapFile(context, appWidgetId)
    if (!f.exists()) return null
    // RGB_565 halves what crosses the binder to the launcher; the map has no transparency.
    return BitmapFactory.decodeFile(f.path, BitmapFactory.Options().apply { inPreferredConfig = Bitmap.Config.RGB_565 })
}

/** "Nowhere yet" text for an empty period. */
private fun emptyText(p: WidgetPeriod) = when (p) {
    WidgetPeriod.TODAY -> "Nowhere yet today"
    WidgetPeriod.ALL -> "No places yet"
    else -> "Nowhere in ${p.label.lowercase()}"
}

/**
 * Map: the chosen period's track, full bleed, with a chip at the foot giving
 * the period and its distance. Tapping the chip steps to the next period;
 * tapping the map opens the app's map on the same period.
 */
class MapWidget : GlanceAppWidget() {
    override val sizeMode = SizeMode.Exact

    override suspend fun provideGlance(context: Context, id: GlanceId) {
        val initial = loadEnv(context)
        val data = WidgetData(entryPoint(context).disk())
        val appWidgetId = GlanceAppWidgetManager(context).getAppWidgetId(id)
        provideContent {
            val (env, stamp) = currentEnv(initial)
            val c = remember(env.dark) { WidgetColors(env.dark) }
            val ctx = LocalContext.current
            if (!env.signedIn) SignedOut(c, ctx) else {
                val period = WidgetStore.period(ctx, appWidgetId)
                val rendered = remember(stamp) { WidgetStore.rendered(ctx, appWidgetId) }
                val bitmap = remember(stamp) { loadMap(ctx, appWidgetId) }
                val km = remember(stamp, period) { data.kmFor(period) }
                MapContent(c, period, rendered, bitmap, km)
            }
        }
    }

    override suspend fun onDelete(context: Context, glanceId: GlanceId) {
        WidgetStore.forget(context, GlanceAppWidgetManager(context).getAppWidgetId(glanceId))
    }
}

@Composable
private fun MapContent(c: WidgetColors, period: WidgetPeriod, rendered: WidgetStore.Rendered?, bitmap: Bitmap?, km: Double?) {
    val ctx = LocalContext.current
    val chip = MapChipColors(rendered?.dark ?: true)
    Box(
        GlanceModifier.fillMaxSize().widgetGround(c.surfaceHigh).clickable(openApp(ctx, WidgetDest.MAP, period)),
    ) {
        if (bitmap != null) {
            Image(
                ImageProvider(bitmap), contentDescription = "Map of ${period.label.lowercase()}",
                modifier = GlanceModifier.fillMaxSize(), contentScale = ContentScale.Crop,
            )
        }
        val stale = rendered == null || rendered.period != period
        if (!stale && rendered?.empty == true) {
            Box(GlanceModifier.fillMaxSize().padding(bottom = MAP_CHIP_SPACE_DP.dp), contentAlignment = Alignment.Center) {
                Text(emptyText(period), style = TextStyle(color = chip.textMuted, fontSize = 13.sp, fontWeight = FontWeight.Medium))
            }
        }
        Box(GlanceModifier.fillMaxSize().padding(10.dp), contentAlignment = Alignment.BottomStart) {
            PeriodChip(chip, period, km, updating = stale)
        }
    }
}

/** "7 days · 84 km": tap to step to the next period. */
@Composable
private fun PeriodChip(chip: MapChipColors, period: WidgetPeriod, km: Double?, updating: Boolean, compact: Boolean = false) {
    Row(
        GlanceModifier.rounded(chip.glass, 12.dp)
            .padding(horizontal = if (compact) 8.dp else 11.dp, vertical = if (compact) 4.dp else 6.dp)
            .clickable(actionRunCallback<CyclePeriodAction>()),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(period.short, style = TextStyle(color = chip.text, fontSize = (if (compact) 11 else 12).sp, fontWeight = FontWeight.Bold), maxLines = 1)
        val detail = when {
            updating -> "updating…"
            km != null && !compact -> "${fmtDist(km)} ${Units.distUnit}"
            else -> null
        }
        if (detail != null) {
            Text(
                "  ·  $detail",
                style = TextStyle(color = if (updating) chip.textMuted else chip.accent, fontSize = (if (compact) 11 else 12).sp, fontWeight = FontWeight.Medium),
                maxLines = 1,
            )
        }
    }
}

/** Steps a map or overview widget to its next period and redraws its map. */
class CyclePeriodAction : ActionCallback {
    override suspend fun onAction(context: Context, glanceId: GlanceId, parameters: ActionParameters) {
        val appWidgetId = GlanceAppWidgetManager(context).getAppWidgetId(glanceId)
        WidgetStore.setPeriod(context, appWidgetId, WidgetStore.period(context, appWidgetId).next())
        // Show the new label (marked "updating…") at once; the worker brings the map.
        RoamlyWidgets.repaint(context, WidgetKind.MAP, WidgetKind.OVERVIEW)
        WidgetUpdates.refreshNow(context, mapsOnly = true, appWidgetId = appWidgetId)
    }
}

/**
 * Overview: the map, this week's distance, places, and level, in one widget.
 * A wide, short widget puts the map on the left; a squarer one stacks it on top.
 */
class OverviewWidget : GlanceAppWidget() {
    override val sizeMode = SizeMode.Exact

    override suspend fun provideGlance(context: Context, id: GlanceId) {
        val initial = loadEnv(context)
        val data = WidgetData(entryPoint(context).disk())
        val appWidgetId = GlanceAppWidgetManager(context).getAppWidgetId(id)
        provideContent {
            val (env, stamp) = currentEnv(initial)
            val c = remember(env.dark) { WidgetColors(env.dark) }
            val ctx = LocalContext.current
            if (!env.signedIn) SignedOut(c, ctx) else {
                val period = WidgetStore.period(ctx, appWidgetId)
                val rendered = remember(stamp) { WidgetStore.rendered(ctx, appWidgetId) }
                val bitmap = remember(stamp) { loadMap(ctx, appWidgetId) }
                val stats = remember(stamp) { data.stats() }
                val ach = remember(stamp) { data.achievements() }
                OverviewContent(c, LocalSize.current, period, rendered, bitmap, stats, ach)
            }
        }
    }

    override suspend fun onDelete(context: Context, glanceId: GlanceId) {
        WidgetStore.forget(context, GlanceAppWidgetManager(context).getAppWidgetId(glanceId))
    }
}

@Composable
private fun OverviewContent(
    c: WidgetColors, size: DpSize, period: WidgetPeriod, rendered: WidgetStore.Rendered?,
    bitmap: Bitmap?, s: StatsSnapshot, a: AchSnapshot?,
) {
    val ctx = LocalContext.current
    val layout = OverviewLayout.of(size)
    val chip = MapChipColors(rendered?.dark ?: true)
    val stale = rendered == null || rendered.period != period

    val openStats = openApp(ctx, WidgetDest.STATS)
    if (layout.side) {
        Row(GlanceModifier.fillMaxSize().widgetGround(c.bg)) {
            MapPane(GlanceModifier.width(layout.map.width).fillMaxHeight(), period, bitmap, chip, stale)
            Column(GlanceModifier.defaultWeight().fillMaxHeight().clickable(openStats).padding(14.dp)) {
                Text("This week", style = c.label(), maxLines = 1)
                Row(verticalAlignment = Alignment.Bottom) {
                    Text(fmtDist(s.weekKm), style = c.figure(26), maxLines = 1)
                    Spacer(GlanceModifier.width(3.dp))
                    Text(Units.distUnit, style = c.unit(13), maxLines = 1, modifier = GlanceModifier.padding(bottom = 4.dp))
                }
                Text(
                    "${fmtCount(s.countries)} ${if (s.countries == 1) "country" else "countries"} · ${fmtCount(s.cities)} ${if (s.cities == 1) "city" else "cities"}",
                    style = c.label(12), maxLines = 1,
                )
                Spacer(GlanceModifier.defaultWeight())
                LevelLine(c, a)
            }
        }
    } else {
        Column(GlanceModifier.fillMaxSize().widgetGround(c.bg)) {
            MapPane(GlanceModifier.fillMaxWidth().height(layout.map.height), period, bitmap, chip, stale)
            Column(
                GlanceModifier.fillMaxWidth().defaultWeight().clickable(openStats)
                    .padding(start = 14.dp, end = 14.dp, top = 10.dp, bottom = 12.dp),
            ) {
                Row(GlanceModifier.fillMaxWidth()) {
                    Figure(c, fmtDist(s.weekKm), Units.distUnit, "This week", GlanceModifier.defaultWeight())
                    Figure(c, fmtCount(s.countries), null, if (s.countries == 1) "Country" else "Countries", GlanceModifier.defaultWeight())
                    Figure(c, fmtCount(s.cities), null, if (s.cities == 1) "City" else "Cities", GlanceModifier.defaultWeight())
                }
                Spacer(GlanceModifier.defaultWeight())
                LevelLine(c, a)
            }
        }
    }
}

@Composable
private fun MapPane(modifier: GlanceModifier, period: WidgetPeriod, bitmap: Bitmap?, chip: MapChipColors, stale: Boolean) {
    val ctx = LocalContext.current
    Box(modifier.clickable(openApp(ctx, WidgetDest.MAP, period))) {
        if (bitmap != null) {
            Image(
                ImageProvider(bitmap), contentDescription = "Map of ${period.label.lowercase()}",
                modifier = GlanceModifier.fillMaxSize(), contentScale = ContentScale.Crop,
            )
        }
        Box(GlanceModifier.fillMaxSize().padding(8.dp), contentAlignment = Alignment.TopStart) {
            PeriodChip(chip, period, null, updating = stale, compact = true)
        }
    }
}

/** "Level 12  Wayfarer  64%" over a thin XP bar; nothing until achievements have loaded. */
@Composable
private fun LevelLine(c: WidgetColors, a: AchSnapshot?) {
    if (a != null && !a.pending && a.level > 0) {
        Row(GlanceModifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Medal(c.accent, 12)
            Spacer(GlanceModifier.width(4.dp))
            Text("Level ${a.level}", style = TextStyle(color = c.text, fontSize = 12.sp, fontWeight = FontWeight.Bold), maxLines = 1)
            if (a.title.isNotBlank()) {
                Text("  ${a.title}", style = c.label(12), maxLines = 1, modifier = GlanceModifier.defaultWeight())
            } else {
                Spacer(GlanceModifier.defaultWeight())
            }
            Text("${(a.progress * 100).toInt()}%", style = c.faint(11), maxLines = 1)
        }
        Spacer(GlanceModifier.height(4.dp))
        Bar(a.progress, c.accent, c.surfaceHigh, heightDp = 4)
    }
}

/**
 * Every Roamly widget's receiver: keeps the periodic refresh alive while any
 * widget is placed, stops it when the last one goes, and redraws a map widget's
 * bitmap when the launcher resizes it.
 */
abstract class RoamlyWidgetReceiver : GlanceAppWidgetReceiver() {
    override fun onUpdate(context: Context, appWidgetManager: AppWidgetManager, appWidgetIds: IntArray) {
        super.onUpdate(context, appWidgetManager, appWidgetIds)
        WidgetUpdates.refreshIfStale(context)
    }

    override fun onAppWidgetOptionsChanged(context: Context, appWidgetManager: AppWidgetManager, appWidgetId: Int, newOptions: Bundle) {
        super.onAppWidgetOptionsChanged(context, appWidgetManager, appWidgetId, newOptions)
        if (this is MapWidgetReceiver || this is OverviewWidgetReceiver) {
            WidgetUpdates.refreshNow(context, mapsOnly = true, appWidgetId = appWidgetId)
        }
    }

    override fun onDisabled(context: Context) {
        super.onDisabled(context)
        // onDisabled is per widget type; the refresh stops only when no Roamly widget of any type is left.
        if (!RoamlyWidgets.anyPlaced(context)) WidgetUpdates.cancel(context)
    }
}

class MapWidgetReceiver : RoamlyWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = MapWidget()
}

class OverviewWidgetReceiver : RoamlyWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = OverviewWidget()
}
