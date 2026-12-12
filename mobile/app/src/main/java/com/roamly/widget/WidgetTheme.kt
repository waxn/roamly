package com.roamly.widget

import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.sp
import androidx.glance.text.FontWeight
import androidx.glance.text.TextStyle
import androidx.glance.unit.ColorProvider
import com.roamly.ui.achievements.TIER_METALS_DARK
import com.roamly.ui.achievements.TIER_METALS_LIGHT
import com.roamly.ui.theme.AtlasColors
import com.roamly.ui.theme.DayAtlas
import com.roamly.ui.theme.NightAtlas
import androidx.glance.color.ColorProvider as dayNight

/**
 * The app's "Still Water" palette for the home-screen widgets. RemoteViews
 * cannot read [com.roamly.ui.theme.Atlas], so each token becomes a Glance
 * [ColorProvider] built from the same [NightAtlas]/[DayAtlas] values.
 *
 * [dark] is the app's own theme switch (`UserPreferences.darkMode`): null
 * follows the phone (a day/night provider the launcher resolves itself), true
 * or false pins the widget to Night or Day like the app. Dynamic colour is not
 * used, same as the app.
 */
class WidgetColors(private val dark: Boolean?) {
    private fun pick(token: (AtlasColors) -> Color): ColorProvider = when (dark) {
        null -> dayNight(day = token(DayAtlas), night = token(NightAtlas))
        true -> ColorProvider(token(NightAtlas))
        false -> ColorProvider(token(DayAtlas))
    }

    val bg = pick { it.bg }
    val surface = pick { it.surface }
    val surfaceHigh = pick { it.surfaceHigh }
    val surfaceHighest = pick { it.surfaceHighest }
    val text = pick { it.text }
    val textMuted = pick { it.textMuted }
    val textFaint = pick { it.textFaint }
    val accent = pick { it.accent }
    val accentSoft = pick { it.accentSoft }
    val success = pick { it.success }
    val danger = pick { it.danger }

    /** Locked, then bronze..platinum: the achievements page's tier metals. */
    val tiers: List<ColorProvider> = listOf(textFaint) + TIER_METALS_LIGHT.indices.map { i ->
        when (dark) {
            null -> dayNight(day = TIER_METALS_LIGHT[i], night = TIER_METALS_DARK[i])
            true -> ColorProvider(TIER_METALS_DARK[i])
            false -> ColorProvider(TIER_METALS_LIGHT[i])
        }
    }

    fun tier(t: Int): ColorProvider = tiers[t.coerceIn(0, tiers.lastIndex)]

    // ── Type: the system sans (RemoteViews cannot load Figtree), sized like the app's figures ──

    fun figure(size: Int = 30) = TextStyle(color = text, fontSize = size.sp, fontWeight = FontWeight.Bold)
    fun unit(size: Int = 13) = TextStyle(color = textMuted, fontSize = size.sp, fontWeight = FontWeight.Medium)
    fun label(size: Int = 12) = TextStyle(color = textMuted, fontSize = size.sp, fontWeight = FontWeight.Medium)
    fun body(size: Int = 13) = TextStyle(color = text, fontSize = size.sp, fontWeight = FontWeight.Medium)
    fun faint(size: Int = 11) = TextStyle(color = textFaint, fontSize = size.sp)
}

/** Colours fixed to the map bitmap's own darkness, for chips drawn over the map. */
class MapChipColors(mapIsDark: Boolean) {
    private val atlas = if (mapIsDark) NightAtlas else DayAtlas
    val glass = ColorProvider(atlas.glass.copy(alpha = 0.86f))
    val text = ColorProvider(atlas.text)
    val textMuted = ColorProvider(atlas.textMuted)
    val accent = ColorProvider(atlas.accent)
}

internal val WIDGET_TIER_NAMES = listOf("Locked", "Bronze", "Silver", "Gold", "Platinum")
