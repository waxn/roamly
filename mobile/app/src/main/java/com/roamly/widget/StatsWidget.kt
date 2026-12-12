package com.roamly.widget

import android.content.Context
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.glance.GlanceId
import androidx.glance.GlanceModifier
import androidx.glance.LocalContext
import androidx.glance.LocalSize
import androidx.glance.action.clickable
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.SizeMode
import androidx.glance.appwidget.provideContent
import androidx.glance.background
import androidx.glance.layout.Alignment
import androidx.glance.layout.Box
import androidx.glance.layout.Column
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
import androidx.glance.text.TextAlign
import androidx.glance.text.TextStyle
import com.roamly.ui.kit.Units

/**
 * Stats: this week's distance against the same days last week, a bar per day
 * of the week, and (given the room) the month, the year and the places count.
 */
class StatsWidget : GlanceAppWidget() {
    override val sizeMode = SizeMode.Responsive(setOf(SMALL, WIDE, LARGE))

    override suspend fun provideGlance(context: Context, id: GlanceId) {
        val initial = loadEnv(context)
        val data = WidgetData(entryPoint(context).disk())
        provideContent {
            val (env, stamp) = currentEnv(initial)
            val c = remember(env.dark) { WidgetColors(env.dark) }
            val ctx = LocalContext.current
            val stats = remember(stamp) { data.stats() }
            when {
                !env.signedIn -> SignedOut(c, ctx)
                !stats.hasDistance && !stats.hasStats ->
                    WidgetMessage(c, "Your week", "Updating…", openApp(ctx, WidgetDest.STATS))
                else -> StatsContent(c, stats, LocalSize.current, ctx)
            }
        }
    }

    companion object {
        val SMALL = DpSize(120.dp, 120.dp)
        val WIDE = DpSize(250.dp, 120.dp)
        val LARGE = DpSize(250.dp, 230.dp)
    }
}

@Composable
private fun StatsContent(c: WidgetColors, s: StatsSnapshot, size: DpSize, context: Context) {
    val wide = size.width >= StatsWidget.WIDE.width
    val tall = size.height >= StatsWidget.LARGE.height
    Column(
        GlanceModifier.fillMaxSize().widgetGround(c.bg).clickable(openApp(context, WidgetDest.STATS)).padding(16.dp),
    ) {
        if (wide) {
            Row(GlanceModifier.fillMaxWidth().height(if (tall) 104.dp else 88.dp)) {
                Column(GlanceModifier.defaultWeight().fillMaxHeight()) { WeekHero(c, s, figure = 30) }
                Spacer(GlanceModifier.width(14.dp))
                Column(GlanceModifier.defaultWeight().fillMaxHeight()) {
                    WeekBars(c, s, height = if (tall) 104.dp else 88.dp, labels = true)
                }
            }
        } else {
            WeekHero(c, s, figure = 26)
            Spacer(GlanceModifier.defaultWeight())
            WeekBars(c, s, height = 20.dp, labels = false)
        }
        if (wide && tall) {
            Spacer(GlanceModifier.defaultWeight())
            Box(GlanceModifier.fillMaxWidth().height(1.dp).background(c.surfaceHighest)) {}
            Spacer(GlanceModifier.height(12.dp))
            Row(GlanceModifier.fillMaxWidth()) {
                Figure(c, fmtDist(s.monthKm), Units.distUnit, "This month", GlanceModifier.defaultWeight(), size = 16)
                Figure(c, fmtDist(s.yearKm), Units.distUnit, "This year", GlanceModifier.defaultWeight(), size = 16)
                Figure(c, fmtCount(s.countries), null, if (s.countries == 1) "Country" else "Countries", GlanceModifier.defaultWeight(), size = 16)
                Figure(c, fmtCount(s.cities), null, if (s.cities == 1) "City" else "Cities", GlanceModifier.defaultWeight(), size = 16)
            }
        }
    }
}

/** "This week", the distance, and how it compares with the same days last week. */
@Composable
private fun WeekHero(c: WidgetColors, s: StatsSnapshot, figure: Int) {
    Text("This week", style = c.label(), maxLines = 1)
    Spacer(GlanceModifier.height(2.dp))
    Row(verticalAlignment = Alignment.Bottom) {
        Text(fmtDist(s.weekKm), style = c.figure(figure), maxLines = 1)
        Spacer(GlanceModifier.width(4.dp))
        Text(Units.distUnit, style = c.unit(14), maxLines = 1, modifier = GlanceModifier.padding(bottom = 5.dp))
    }
    val pct = s.weekTrendPct
    val (text, color) = when {
        pct != null && pct > 0 -> "▲ $pct% on last week" to c.success
        pct != null && pct < 0 -> "▼ ${-pct}% on last week" to c.danger
        pct != null -> "Level with last week" to c.textMuted
        s.todayKm > 0.05 -> "${fmtDist(s.todayKm)} ${Units.distUnit} today" to c.textMuted
        else -> "No distance yet" to c.textFaint
    }
    Text(text, style = TextStyle(color = color, fontSize = 12.sp, fontWeight = FontWeight.Medium), maxLines = 1)
}

/** One bar per day of the calendar week: today in the accent, days to come as stubs. */
@Composable
private fun WeekBars(c: WidgetColors, s: StatsSnapshot, height: Dp, labels: Boolean) {
    val labelH = if (labels) 16.dp else 0.dp
    val room = (height - labelH - 3.dp).value.coerceAtLeast(4f)
    val max = s.week.filterNotNull().maxOrNull()?.takeIf { it > 0.05 } ?: 1.0
    Row(GlanceModifier.fillMaxWidth().height(height), verticalAlignment = Alignment.Bottom) {
        s.week.forEachIndexed { i, km ->
            // Gaps as padding, not Spacers: a Glance container holds at most 10 children.
            Column(
                GlanceModifier.defaultWeight().fillMaxHeight().padding(horizontal = 2.dp),
                verticalAlignment = Alignment.Bottom,
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                val barH = if (km == null) 3.dp else (3f + room * (km / max).toFloat()).dp
                val fill = when {
                    i == s.todayIndex -> c.accent
                    km == null -> c.surfaceHigh
                    else -> c.surfaceHighest
                }
                Box(GlanceModifier.fillMaxWidth().height(barH).rounded(fill, 3.dp)) {}
                if (labels) {
                    Text(
                        dayInitial(s.weekDays[i]),
                        style = TextStyle(
                            color = if (i == s.todayIndex) c.text else c.textFaint,
                            fontSize = 10.sp, textAlign = TextAlign.Center,
                        ),
                        maxLines = 1,
                        modifier = GlanceModifier.fillMaxWidth().height(labelH).padding(top = 3.dp),
                    )
                }
            }
        }
    }
}

@Composable
internal fun Figure(c: WidgetColors, value: String, unit: String?, label: String, modifier: GlanceModifier, size: Int = 18) {
    Column(modifier) {
        Row(verticalAlignment = Alignment.Bottom) {
            Text(value, style = c.figure(size), maxLines = 1)
            if (unit != null) {
                Spacer(GlanceModifier.width(2.dp))
                Text(unit, style = c.unit(11), maxLines = 1, modifier = GlanceModifier.padding(bottom = 2.dp))
            }
        }
        Text(label, style = c.label(11), maxLines = 1)
    }
}

class StatsWidgetReceiver : RoamlyWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = StatsWidget()
}
