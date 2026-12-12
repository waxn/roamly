package com.roamly.ui.achievements

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.CalendarMonth
import androidx.compose.material.icons.rounded.Explore
import androidx.compose.material.icons.rounded.LocalCafe
import androidx.compose.material.icons.rounded.Speed
import androidx.compose.material.icons.rounded.Terrain
import androidx.compose.material.icons.rounded.Air
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.roamly.data.api.AchBigDay
import com.roamly.data.api.AchExtreme
import com.roamly.data.api.AchPlace
import com.roamly.data.api.AchievementsResponse
import com.roamly.ui.kit.Foldout
import com.roamly.ui.kit.Panel
import com.roamly.ui.kit.PanelTone
import com.roamly.ui.kit.Tag
import com.roamly.ui.kit.Units
import com.roamly.ui.kit.tappable
import com.roamly.ui.kit.Feel
import com.roamly.ui.theme.Atlas
import com.roamly.ui.theme.SquircleShape
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.format.DateTimeFormatter
import kotlin.math.abs

/*
 * The web Achievements page's stats sections, drawn from /api/achievements/app/
 * (the same snapshot keys the page reads): Explorer, Your Regulars, Speed &
 * Distance, Extremes, Big Days, Seasons & Years. No maps: the page's
 * choropleths need the county and region outlines the app endpoint leaves out.
 * A server without the endpoint sends no sections and none of this is drawn.
 */

/** Fold keys for these sections, apart from the badge groups' ids. */
internal val STAT_SECTIONS = listOf("s:explorer", "s:regulars", "s:speed", "s:extremes", "s:bigdays", "s:years")

private val DAY = DateTimeFormatter.ofPattern("MMM d, yyyy")
private val MONTHS = listOf("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

/** Whether [r] carries any of the sections (a newer server). */
internal fun hasSections(r: AchievementsResponse?): Boolean =
    r != null && (r.explorer != null || r.places != null || r.speed != null || r.distance != null ||
        r.extremes != null || r.bigDays != null || r.years != null)

@Composable
internal fun StatSections(r: AchievementsResponse, folded: Set<String>, miles: Boolean, onToggle: (String) -> Unit) {
    val f = Fmt(miles)
    if (r.explorer != null) {
        val sub = r.metrics?.cells?.let { "%,d squares stood in".format(it) }
        Foldout("Explorer", "s:explorer" !in folded, { onToggle("s:explorer") }, icon = Icons.Rounded.Explore, badge = sub) {
            Explorer(r)
        }
    }
    r.places?.let { p ->
        val sub = if (p.hasVisits) "${p.distinct} places · ${p.regulars} regulars" else null
        Foldout("Your regulars", "s:regulars" !in folded, { onToggle("s:regulars") }, icon = Icons.Rounded.LocalCafe, badge = sub) {
            Regulars(r)
        }
    }
    if (r.speed != null || r.distance != null) {
        Foldout("Speed & distance", "s:speed" !in folded, { onToggle("s:speed") }, icon = Icons.Rounded.Speed) {
            SpeedDistance(r, f)
        }
    }
    r.extremes?.let {
        Foldout("Extremes", "s:extremes" !in folded, { onToggle("s:extremes") }, icon = Icons.Rounded.Terrain) {
            Extremes(r, f)
        }
    }
    r.bigDays?.let { b ->
        if (b.towns != null || b.states != null || b.countries != null) {
            Foldout("Big days", "s:bigdays" !in folded, { onToggle("s:bigdays") }, icon = Icons.Rounded.Air) {
                BigDayCard("Most towns in a day", b.towns, "towns")
                BigDayCard("Most states or regions in a day", b.states, "states or regions")
                BigDayCard("Most countries in a day", b.countries, "countries")
            }
        }
    }
    r.years?.let { y ->
        if (y.rows.isNotEmpty()) {
            Foldout("Seasons & years", "s:years" !in folded, { onToggle("s:years") }, icon = Icons.Rounded.CalendarMonth) {
                Years(r, f)
            }
        }
    }
}

// ── formatting ───────────────────────────────────────────────────────────────

private class Fmt(val miles: Boolean) {
    fun km(x: Double?, dp: Int = 0): String = when {
        x == null -> "—"
        miles -> "%,.${dp}f mi".format(x * Units.KM_TO_MI)
        else -> "%,.${dp}f km".format(x)
    }
    fun kmh(x: Double?): String = when {
        x == null -> "—"
        miles -> "%,.0f mph".format(x * Units.KM_TO_MI)
        else -> "%,.0f km/h".format(x)
    }
    fun m(x: Double?): String = when {
        x == null -> "—"
        miles -> "%,.0f ft".format(x * Units.M_TO_FT)
        else -> "%,.0f m".format(x)
    }
}

private fun pct(p: Double?): String = p?.let { if (it < 10) "%.1f%%".format(it) else "%.0f%%".format(it) } ?: "—"

private fun day(iso: String?): String {
    if (iso.isNullOrBlank()) return "—"
    return runCatching { OffsetDateTime.parse(iso).toLocalDate().format(DAY) }
        .recoverCatching { LocalDate.parse(iso.take(10)).format(DAY) }
        .getOrDefault(iso)
}

// ── shared pieces ────────────────────────────────────────────────────────────

@Composable
private fun PctBar(fraction: Float, tint: Color = Atlas.colors.accent) {
    Box(Modifier.fillMaxWidth().height(5.dp).clip(SquircleShape(50)).background(Atlas.colors.surfaceHigh)) {
        Box(Modifier.fillMaxWidth(fraction.coerceIn(0f, 1f)).fillMaxHeight().background(tint))
    }
}

/** A "Countries · 12% · 24 of 195" tile with its bar. */
@Composable
private fun PctTile(title: String, value: String, sub: String, fraction: Float?, modifier: Modifier) {
    val c = Atlas.colors
    Panel(modifier, tone = PanelTone.Sunken, padding = PaddingValues(12.dp)) {
        Text(title, style = MaterialTheme.typography.labelSmall, color = c.textMuted, maxLines = 1)
        Spacer(Modifier.height(4.dp))
        Text(value, style = MaterialTheme.typography.headlineSmall, color = c.text, maxLines = 1)
        Text(sub, style = MaterialTheme.typography.labelSmall, color = c.textMuted, maxLines = 2, minLines = 2)
        if (fraction != null) {
            Spacer(Modifier.height(8.dp))
            PctBar(fraction)
        }
    }
}

@Composable
private fun TwoUp(content: List<@Composable (Modifier) -> Unit>) {
    content.chunked(2).forEach { row ->
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            row.forEach { it(Modifier.weight(1f)) }
            if (row.size == 1) Spacer(Modifier.weight(1f))
        }
    }
}

/** A labelled card of rows. */
@Composable
private fun Card(title: String, content: @Composable () -> Unit) {
    val c = Atlas.colors
    Panel(Modifier.fillMaxWidth(), tone = PanelTone.Sunken, padding = PaddingValues(14.dp)) {
        Text(title, style = MaterialTheme.typography.titleSmall, color = c.text)
        Spacer(Modifier.height(8.dp))
        content()
    }
}

/** One line of a card: name (and a muted note under it) on the left, a figure on the right. */
@Composable
private fun Line(name: String, value: String, sub: String? = null) {
    val c = Atlas.colors
    Row(Modifier.fillMaxWidth().padding(vertical = 5.dp), verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            Text(name, style = MaterialTheme.typography.bodyMedium, color = c.text, maxLines = 1, overflow = TextOverflow.Ellipsis)
            if (!sub.isNullOrBlank()) {
                Text(sub, style = MaterialTheme.typography.labelSmall, color = c.textMuted, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        }
        Spacer(Modifier.width(10.dp))
        Text(value, style = MaterialTheme.typography.labelLarge, color = c.text, maxLines = 1)
    }
}

/** The first [first] items, and a "Show all N" line that opens the rest. */
@Composable
private fun <T> Expandable(items: List<T>, first: Int, row: @Composable (T) -> Unit) {
    var all by remember { mutableStateOf(false) }
    (if (all) items else items.take(first)).forEach { row(it) }
    if (items.size > first) {
        Text(
            if (all) "Show fewer" else "Show all ${items.size}",
            style = MaterialTheme.typography.labelLarge, color = Atlas.colors.accent,
            modifier = Modifier.padding(top = 6.dp).clip(SquircleShape(8.dp))
                .tappable(feel = Feel.Tick) { all = !all }.padding(horizontal = 4.dp, vertical = 4.dp),
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun Chips(items: List<String>) {
    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        items.forEach { Tag(it) }
    }
}

@Composable
private fun Note(text: String) {
    Text(text, style = MaterialTheme.typography.bodySmall, color = Atlas.colors.textMuted)
}

// ── sections ─────────────────────────────────────────────────────────────────

@Composable
private fun Explorer(r: AchievementsResponse) {
    val ex = r.explorer ?: return
    val us = ex.us
    val tiles = buildList<@Composable (Modifier) -> Unit> {
        add { m -> PctTile("Countries", pct(ex.countriesPct), "${ex.countriesV} of ${ex.countriesT}", ex.countriesPct?.let { (it / 100).toFloat() }, m) }
        if (us != null) {
            add { m -> PctTile("US states", pct(us.statesPct), "${us.statesV} of ${us.statesT}", us.statesPct?.let { (it / 100).toFloat() }, m) }
            if (us.hasCounties) add { m -> PctTile("US counties", pct(us.countiesPct), "%,d of %,d".format(us.countiesV, us.countiesT), us.countiesPct?.let { (it / 100).toFloat() }, m) }
            if (us.hasTowns) {
                val extra = if (us.cousubT > 0) " · +%,d townships".format(us.cousubV) else ""
                add { m -> PctTile("US towns", pct(us.townsPct), "%,d of %,d".format(us.townsV, us.townsT) + extra, us.townsPct?.let { (it / 100).toFloat() }, m) }
            } else r.metrics?.towns?.let { t ->
                add { m -> PctTile("Towns", "%,d".format(t), "in your history", null, m) }
            }
        }
    }
    TwoUp(tiles)
    val home = us?.homeState
    val homePct = r.metrics?.homeStateTownPct
    if (home != null && homePct != null) Note("In $home you have been to ${pct(homePct)} of its towns.")
    if (ex.countries.isNotEmpty()) {
        Card("Countries") {
            Expandable(ex.countries.sortedByDescending { it.days }, 8) { c ->
                Line(c.name, "%,d d".format(c.days), "First visit ${day(c.first)}")
            }
        }
    }
    val rows = us?.rows.orEmpty()
    if (rows.isNotEmpty()) {
        Card("By state") {
            Expandable(rows, 8) { s ->
                val towns = if (s.placeT > 0) "${s.placeV}/${s.placeT} towns" else "${s.placeV} towns"
                val counties = if (s.countyT > 0) " · ${s.countyV}/${s.countyT} counties" else ""
                val tot = s.placeT + s.cousubT
                Line(s.state, if (tot > 0) pct((s.placeV + s.cousubV) * 100.0 / tot) else "—", towns + counties)
            }
        }
    }
    ex.abroad.filter { it.detailed }.forEach { a ->
        Card("${a.name} · %,d days".format(a.days)) {
            Line("Regions", pct(a.adm1Pct), "${a.adm1V} of ${a.adm1T}")
            if (a.adm2T > 0) Line("Districts", pct(a.adm2Pct), "%,d of %,d".format(a.adm2V, a.adm2T))
            if (a.visitedRegions.isNotEmpty()) {
                Spacer(Modifier.height(6.dp))
                Chips(a.visitedRegions)
            }
        }
    }
    val waiting = ex.abroad.filter { !it.detailed }
    if (waiting.isNotEmpty() && ex.minDays > 0) {
        Card("Unlock regions abroad") {
            Note("Spend more than a week in a country and Roamly downloads its regions and districts, so you can collect those too.")
            Spacer(Modifier.height(6.dp))
            waiting.take(12).forEach { a ->
                Line(a.name, if (a.needsDays > 0) "${a.days}/${ex.minDays} days" else "soon")
                PctBar((a.days.toFloat() / ex.minDays).coerceAtMost(1f))
            }
        }
    }
}

private val CATEGORIES = listOf("store" to "Stores", "grocery" to "Groceries", "cafe" to "Cafés", "food" to "Food", "bar" to "Bars", "fuel" to "Fuel")

@Composable
private fun Regulars(r: AchievementsResponse) {
    val p = r.places ?: return
    if (!p.hasVisits) {
        Note("No named places yet. Your regulars come from visits matched to downloaded places of interest (Match POIs to Points, in Settings on the web).")
        return
    }
    Note("${p.newThisYear} new this year")
    fun sub(i: AchPlace) = listOfNotNull(i.city.ifBlank { null }, if (i.hours > 0) "%.1f h".format(i.hours) else null).joinToString(" · ")
    val records = buildList<@Composable (Modifier) -> Unit> {
        p.tops["store"]?.firstOrNull()?.let { s -> add { m -> PctTile("Store you go to most", s.name, "${s.visits} visits", null, m) } }
        p.chains.firstOrNull()?.let { ch -> add { m -> PctTile("Chain loyalty", ch.name, "${ch.branches} branches · ${ch.visits} visits", null, m) } }
        p.commute?.let { cm -> add { m -> PctTile("Commute", "${cm.count}×", "${cm.from} → ${cm.to}", null, m) } }
    }
    TwoUp(records)
    if (p.overall.isNotEmpty()) {
        Card("Most-visited places") {
            Expandable(p.overall, 5) { i -> Line(i.name, "${i.visits}×", sub(i)) }
        }
    }
    CATEGORIES.forEach { (key, label) ->
        val items = p.tops[key].orEmpty()
        if (items.isNotEmpty()) {
            Card(label) { Expandable(items, 3) { i -> Line(i.name, "${i.visits}×", sub(i)) } }
        }
    }
    if (p.chains.size > 1) {
        Card("Chains you hop between") {
            Expandable(p.chains, 4) { ch -> Line(ch.name, "${ch.branches} branches", "${ch.visits} visits") }
        }
    }
}

@Composable
private fun SpeedDistance(r: AchievementsResponse, f: Fmt) {
    val s = r.speed
    val d = r.distance
    if (s != null) {
        Card("Top ground speed") {
            Text(f.kmh(s.max?.kmh), style = MaterialTheme.typography.headlineMedium, color = Atlas.colors.accent)
            Note(s.max?.let { "On ${day(it.ts)}. From five readings in a row that agree with how far you moved, so one glitch can't set the record." }
                ?: "No trustworthy speed readings yet.")
            Spacer(Modifier.height(6.dp))
            Line("Walking", f.kmh(s.byMode["walk"]?.kmh))
            Line("Cycling", f.kmh(s.byMode["cycle"]?.kmh))
            Line("Vehicle", f.kmh(s.byMode["vehicle"]?.kmh))
            Line("Flying", f.kmh(s.plane?.kmh))
        }
    }
    if (d != null) {
        Card("Odometer") {
            Text(f.km(d.totalKm), style = MaterialTheme.typography.headlineMedium, color = Atlas.colors.text)
            Spacer(Modifier.height(6.dp))
            Line("Around the Earth", "%.2f×".format(d.earthLaps))
            Line("To the Moon", "%.1f%%".format(d.moonPct))
            Line("Average day", f.km(d.avgDayKm, 1))
            Line("Biggest day", d.bestDay?.let { f.km(it.km) } ?: "—", d.bestDay?.let { day(it.date) })
            Line("Longest moving streak", d.moveStreak?.let { "$it days" } ?: "—")
            Spacer(Modifier.height(8.dp))
            PctBar((d.earthLaps % 1).toFloat())
            Note("Progress on your next lap of the Earth")
        }
    }
}

@Composable
private fun Extremes(r: AchievementsResponse, f: Fmt) {
    val e = r.extremes ?: return
    fun lat(x: AchExtreme?) = x?.let { "%.3f°%s".format(abs(it.v), if (it.v >= 0) "N" else "S") } ?: "—"
    fun lon(x: AchExtreme?) = x?.let { "%.3f°%s".format(abs(it.v), if (it.v >= 0) "E" else "W") } ?: "—"
    Card("Compass") {
        Line("Northernmost", lat(e.n), e.n?.place)
        Line("Southernmost", lat(e.s), e.s?.place)
        Line("Easternmost", lon(e.e), e.e?.place)
        Line("Westernmost", lon(e.w), e.w?.place)
    }
    Card("Up, down and away") {
        Line("Highest on the ground", f.m(e.hi?.v), e.hi?.place)
        Line("Lowest", f.m(e.lo?.v), e.lo?.place)
        Line("Farthest from home", f.km(e.far?.v))
        val n = e.n
        val s = e.s
        Line("North–south span", if (n != null && s != null) f.km((n.v - s.v) * 111.2) else "—")
        Spacer(Modifier.height(4.dp))
        Note("Altitude uses accurate fixes only, and flights don't count.")
    }
}

@Composable
private fun BigDayCard(title: String, b: AchBigDay?, unit: String) {
    Card(title) {
        if (b == null) { Note("—"); return@Card }
        Line("${b.count} $unit", day(b.date))
        if (b.items.isNotEmpty()) {
            Spacer(Modifier.height(6.dp))
            Chips(b.items.take(18))
        }
    }
}

@Composable
private fun Years(r: AchievementsResponse, f: Fmt) {
    val y = r.years ?: return
    val c = Atlas.colors
    val year = LocalDate.now().year
    val diff = y.ytdKm - y.lastYtdKm
    Card("This year vs last year, to date") {
        Line("$year", f.km(y.ytdKm))
        Line("${year - 1}", f.km(y.lastYtdKm))
        Line("Difference", (if (diff >= 0) "+" else "−") + f.km(abs(diff)))
        if (y.personalBests.isNotEmpty()) {
            Spacer(Modifier.height(4.dp))
            Note("Personal bests this year: ${y.personalBests.joinToString(", ")}")
        }
    }
    val seasons = listOf("spring" to "Spring", "summer" to "Summer", "autumn" to "Autumn", "winter" to "Winter")
        .map { (k, label) -> label to (y.seasons[k] ?: 0.0) }
    val top = seasons.maxOf { it.second }
    if (top > 0) {
        Card("Seasons") {
            seasons.forEach { (label, km) ->
                Line(label, f.km(km))
                PctBar((km / top).toFloat(), c.accent.copy(alpha = 0.8f))
            }
            y.busiestMonth?.let { bm ->
                Spacer(Modifier.height(6.dp))
                Note("Busiest month ever: ${MONTHS.getOrElse(bm.month - 1) { "" }} ${bm.year}, ${f.km(bm.km)}.")
            }
        }
    }
    Card("Year by year") {
        y.rows.takeLast(10).reversed().forEach { row ->
            Line("${row.year}", f.km(row.km),
                "%,d towns · %,d new · %d countries · best day %s".format(row.towns, row.newTowns, row.countries, f.km(row.bestDayKm)))
        }
    }
}
