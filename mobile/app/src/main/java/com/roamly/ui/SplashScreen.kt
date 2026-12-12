package com.roamly.ui

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.size
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Fill
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.TextMeasurer
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.drawText
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.roamly.R
import com.roamly.data.intro.IntroShape
import com.roamly.data.intro.IntroStore
import com.roamly.ui.kit.rememberHaptics
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.sin
import kotlin.random.Random

// The intro is always on OLED black, whatever the app theme, so its colours are fixed.
private val Ink = Color(0xFFE9E7E2)
private val Sand = Color(0xFFD4B48C)   // countries
private val Sky = Color(0xFF8DA9C4)    // US states
private val Teal = Color(0xFF86AFA9)   // regions abroad

/** How long one outline takes from far away to past the camera. */
private const val LIFE_MS = 560
/** The last outline has flown past by here. */
private const val ZIP_END_MS = 1250
/** The longest gap between two outlines, so two or three still read as a sequence. */
private const val MAX_STAGGER_MS = 230
private const val MAX_SHAPES = 8
/** Depth an outline starts at and the one it ends at (it passes the camera near the end). */
private const val Z_FAR = 6f
private const val Z_NEAR = 0.35f

/** One outline's flight: where it is aimed off-centre and how it is tilted. */
private class Fly(
    val shape: IntroShape,
    val start: Int,
    val ox: Float,
    val oy: Float,
    val yaw: Float,
    val pitch: Float,
    val spin: Float,
    val color: Color,
)

private class IntroPlan(val flies: List<Fly>, val logoAt: Int, val total: Int, val streaks: FloatArray)

/**
 * Up to [MAX_SHAPES] places, a few countries first and then states and regions,
 * each set shuffled so no two launches fly the same route. No places → the
 * plain version: streaks and the logo, a little shorter.
 */
private fun plan(shapes: List<IntroShape>, rng: Random): IntroPlan {
    val countries = shapes.filter { it.kind == "country" }.shuffled(rng)
    val rest = shapes.filter { it.kind != "country" }.shuffled(rng)
    val picked = (countries.take(3) + rest + countries.drop(3)).take(MAX_SHAPES)
    val n = picked.size
    val stagger = if (n > 1) min(MAX_STAGGER_MS, (ZIP_END_MS - LIFE_MS) / (n - 1)) else 0
    val flies = picked.mapIndexed { i, s ->
        val last = i == n - 1
        // The last one comes nearly straight at the camera, so it fills the screen as the logo lands.
        val reach = if (last) 0.04f else 0.16f + rng.nextFloat() * 0.3f
        val angle = rng.nextFloat() * 2f * PI.toFloat()
        Fly(
            shape = s,
            start = ZIP_END_MS - LIFE_MS - (n - 1 - i) * stagger,
            ox = cos(angle) * reach,
            oy = sin(angle) * reach,
            yaw = (rng.nextFloat() - 0.5f) * 1.1f,
            pitch = (rng.nextFloat() - 0.5f) * 0.9f,
            spin = (rng.nextFloat() - 0.5f) * 0.5f,
            color = when (s.kind) {
                "country" -> Sand
                "state" -> Sky
                else -> Teal
            },
        )
    }
    // Streaks: angle, starting phase, speed.
    val streaks = FloatArray(48 * 3) { i ->
        when (i % 3) {
            0 -> rng.nextFloat() * 2f * PI.toFloat()
            1 -> rng.nextFloat()
            else -> 0.9f + rng.nextFloat() * 1.3f
        }
    }
    return if (n == 0) IntroPlan(flies, logoAt = 280, total = 1100, streaks = streaks)
    else IntroPlan(flies, logoAt = 1150, total = 1800, streaks = streaks)
}

/** easeOutBack: lands a little past full size and settles. */
private fun overshoot(x: Float): Float {
    val c1 = 1.70158f
    val c3 = c1 + 1f
    val t = x - 1f
    return 1f + c3 * t * t * t + c1 * t * t
}

private fun window(ms: Float, from: Int, len: Int) = ((ms - from) / len).coerceIn(0f, 1f)

/**
 * The intro, on OLED black: the outlines of countries, US states and regions
 * the user has been to fly out of the distance and past the camera in tilted
 * perspective, glowing, while light streaks rush outward; then the Roamly mark
 * lands with a haptic tap, the wordmark opens up under it, and it fades into
 * the app. About 1.8 s, or 1.1 s with no places.
 *
 * The places come from [IntroStore], prepared in the background after sign-in:
 * the splash only reads one small file (given at most 150 ms) and never touches
 * the network. Nothing stored → streaks and logo only. Every frame is a
 * function of one linear progress value, so with animations turned off the
 * tween ends at once and the app opens straight away.
 */
@Composable
fun SplashScreen(onFinished: () -> Unit) {
    val context = LocalContext.current
    val haptics = rememberHaptics()
    val measurer = rememberTextMeasurer()
    val progress = remember { Animatable(0f) }
    var plan by remember { mutableStateOf<IntroPlan?>(null) }

    LaunchedEffect(Unit) {
        val read = async(Dispatchers.IO) { IntroStore.load(context.applicationContext) }
        val shapes = withTimeoutOrNull(150) { read.await() } ?: run { read.cancel(); emptyList() }
        val p = plan(shapes, Random(System.nanoTime()))
        plan = p
        launch { delay(p.logoAt + 180L); haptics.click() }
        progress.animateTo(1f, tween(p.total, easing = LinearEasing))
        onFinished()
    }

    val p = plan
    val ms = progress.value * (p?.total ?: 1)
    val logo = if (p == null) 0f else window(ms, p.logoAt, 380)
    val word = if (p == null) 0f else window(ms, p.logoAt + 160, 360)
    val out = if (p == null) 1f else 1f - window(ms, p.total - 260, 260)

    Box(
        Modifier.fillMaxSize().graphicsLayer { alpha = out }.background(Color.Black),
        contentAlignment = Alignment.Center,
    ) {
        if (p != null) {
            Canvas(Modifier.fillMaxSize()) {
                val center = Offset(size.width / 2f, size.height / 2f)
                // A warm pool of light gathering where the mark will land.
                val pool = window(ms, p.logoAt - 250, 500)
                if (pool > 0f) {
                    drawCircle(
                        Brush.radialGradient(listOf(Sand.copy(alpha = 0.2f * pool), Color.Transparent), center, size.minDimension * 0.55f),
                        radius = size.minDimension * 0.55f, center = center,
                    )
                }
                drawStreaks(p, ms)
                p.flies.forEach { drawFly(it, ms, measurer) }
            }
        }
        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Image(
                painter = painterResource(R.drawable.roamly_favicon),
                contentDescription = "Roamly",
                modifier = Modifier.size(92.dp).graphicsLayer {
                    val s = 0.35f + 0.65f * overshoot(logo)
                    scaleX = s; scaleY = s
                    alpha = (logo * 2.5f).coerceIn(0f, 1f)
                },
            )
            Spacer(Modifier.height(18.dp))
            Text(
                "ROAMLY",
                style = MaterialTheme.typography.labelSmall.copy(fontSize = 13.sp, letterSpacing = (2 + 6 * word).sp),
                color = Ink,
                modifier = Modifier.graphicsLayer { alpha = word; translationY = (1f - word) * 24f },
            )
        }
    }
}

/** Light streaks rushing outward from the centre, as in a jump to warp; they die away as the logo lands. */
private fun DrawScope.drawStreaks(p: IntroPlan, ms: Float) {
    val fade = 1f - window(ms, p.logoAt, 320)
    if (fade <= 0f) return
    val rise = window(ms, 0, 200)
    val cx = size.width / 2f; val cy = size.height / 2f
    val maxR = max(size.width, size.height) * 0.75f
    val width = 1.2.dp.toPx()
    for (i in 0 until p.streaks.size / 3) {
        val a = p.streaks[3 * i]; val phase = p.streaks[3 * i + 1]; val speed = p.streaks[3 * i + 2]
        val d = (phase + ms / 1000f * speed) % 1f
        val r = d * d * maxR
        val len = r * 0.18f + 2f
        val dx = cos(a); val dy = sin(a)
        drawLine(
            Ink.copy(alpha = 0.55f * d * fade * rise),
            Offset(cx + dx * r, cy + dy * r),
            Offset(cx + dx * (r + len), cy + dy * (r + len)),
            strokeWidth = width, cap = StrokeCap.Round,
        )
    }
}

/**
 * One outline in flight. It is treated as a flat card one unit across, tilted by
 * yaw and pitch, at depth z falling exponentially from [Z_FAR] to [Z_NEAR]; each
 * point is projected on its own depth, so the tilt reads as perspective.
 */
private fun DrawScope.drawFly(f: Fly, ms: Float, measurer: TextMeasurer) {
    val u = (ms - f.start) / LIFE_MS
    if (u <= 0f || u >= 1f) return
    val alpha = min(u / 0.2f, 1f) * min((1f - u) / 0.3f, 1f)
    if (alpha <= 0f) return
    val z = Z_FAR * (Z_NEAR / Z_FAR).pow(u)
    // It straightens up a little as it nears, with a slow roll.
    val yaw = f.yaw * (1f - 0.5f * u)
    val pitch = f.pitch * (1f - 0.5f * u)
    val roll = f.spin * u
    val cy0 = cos(yaw); val sy0 = sin(yaw)
    val cp = cos(pitch); val sp = sin(pitch)
    val cr = cos(roll); val sr = sin(roll)
    val focal = size.minDimension * 0.55f
    val cx = size.width / 2f; val cy = size.height / 2f

    val pts = f.shape.pts
    val path = Path()
    var labelY = Float.NEGATIVE_INFINITY
    var labelX = 0f
    var count = 0
    for (i in 0 until pts.size / 2) {
        val x0 = pts[2 * i]; val y0 = pts[2 * i + 1]
        val x = x0 * cr - y0 * sr
        val y = x0 * sr + y0 * cr
        val x1 = x * cy0
        val z1 = x * sy0
        val y1 = y * cp - z1 * sp
        val z2 = y * sp + z1 * cp
        val depth = max(z + z2, 0.06f)
        val sx = cx + (x1 + f.ox) / depth * focal
        val sy = cy + (y1 + f.oy) / depth * focal
        if (count == 0) path.moveTo(sx, sy) else path.lineTo(sx, sy)
        if (sy > labelY) { labelY = sy; labelX = sx }
        count++
    }
    if (count < 3) return
    path.close()
    val near = 1f - z / Z_FAR
    drawPath(path, f.color.copy(alpha = 0.05f * alpha), style = Fill)
    drawPath(path, f.color.copy(alpha = 0.22f * alpha), style = Stroke((5f + 7f * near).dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round))
    drawPath(path, f.color.copy(alpha = alpha), style = Stroke((1.1f + 1.2f * near).dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round))

    // The place's name under its outline while it is still small enough to read alongside.
    val label = window(u * LIFE_MS, 110, 90) * (1f - window(u * LIFE_MS, 330, 90))
    if (label > 0f && f.shape.name.isNotBlank()) {
        val layout = measurer.measure(
            f.shape.name.uppercase(),
            TextStyle(fontSize = 10.sp, letterSpacing = 2.sp, color = Ink),
            maxLines = 1,
        )
        drawText(
            layout,
            topLeft = Offset(labelX - layout.size.width / 2f, labelY + 6.dp.toPx()),
            alpha = 0.75f * label * alpha,
        )
    }
}
