package com.roamly.widget

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.ColorMatrix
import android.graphics.ColorMatrixColorFilter
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.Rect
import android.graphics.Shader
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.unit.DpSize
import com.roamly.data.api.LocationPoint
import com.roamly.ui.kit.NIGHT_TILE_MATRIX
import com.roamly.ui.kit.StaticBasemap
import com.roamly.ui.theme.DayAtlas
import com.roamly.ui.theme.NightAtlas
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.math.ceil
import kotlin.math.floor
import kotlin.math.hypot
import kotlin.math.ln
import kotlin.math.sqrt

/**
 * Draws a period's track into a bitmap for the map widgets: OSM tiles (night-tinted
 * like the main map when its basemap is dark) with the track in the theme's sand
 * accent and a marker on the newest fix. Runs in [WidgetRefreshWorker], never
 * during composition: RemoteViews cannot host a map, so the widget only shows the
 * finished picture.
 *
 * Bitmaps cross the binder to the launcher, so they are kept to [PIXEL_BUDGET]
 * pixels and decoded as RGB_565 by the widget (about 480 KB at most).
 */
object WidgetMapRenderer {
    /** Pixels per bitmap: keeps an RGB_565 copy well under the 1 MB binder limit. */
    private const val PIXEL_BUDGET = 240_000

    /** Street level is too close for a widget; a lone point stops here. */
    private const val MAX_SCALE = 256.0 * (1 shl 15)

    /** More tiles than this means a very large widget at a fine zoom; draw the plain ground instead. */
    private const val MAX_TILES = 30

    /** The bitmap size for a widget area of [size], scaled by [density] but within [PIXEL_BUDGET]. */
    fun pixelSize(size: DpSize, density: Float): Pair<Int, Int> {
        val w = size.width.value.coerceAtLeast(40f)
        val h = size.height.value.coerceAtLeast(40f)
        val scale = minOf(density, sqrt(PIXEL_BUDGET / (w * h)))
        return (w * scale).toInt().coerceAtLeast(1) to (h * scale).toInt().coerceAtLeast(1)
    }

    /**
     * Render [points] into a [width]×[height] bitmap. [pxPerDp] converts the
     * stroke widths; [padBottomDp] leaves room for a chip drawn over the map.
     * [fitAll] fits every point (all time); otherwise a stray far-off fix (the
     * outer 1 % each way) does not get to shrink the rest to a dot.
     */
    suspend fun render(
        context: Context,
        points: List<LocationPoint>,
        width: Int,
        height: Int,
        pxPerDp: Float,
        darkBasemap: Boolean,
        darkTheme: Boolean,
        padBottomDp: Float = 0f,
        fitAll: Boolean = false,
    ): Bitmap {
        val atlas = if (darkTheme) NightAtlas else DayAtlas
        val ground = if (darkBasemap) NightAtlas.surfaceHigh else atlas.surfaceHigh
        val bmp = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bmp)
        canvas.drawColor(ground.toArgb())
        if (points.isEmpty()) return bmp

        // World (Web-Mercator 0..1) coordinates.
        val xs = DoubleArray(points.size) { StaticBasemap.worldX(points[it].lng) }
        val ys = DoubleArray(points.size) { StaticBasemap.worldY(points[it].lat) }
        val (minX, maxX) = bounds(xs, fitAll)
        val (minY, maxY) = bounds(ys, fitAll)

        val pad = 18f * pxPerDp
        val padBottom = pad + padBottomDp * pxPerDp
        val boxW = (width - 2 * pad).coerceAtLeast(8f)
        val boxH = (height - pad - padBottom).coerceAtLeast(8f)
        val spanX = (maxX - minX).coerceAtLeast(1e-9)
        val spanY = (maxY - minY).coerceAtLeast(1e-9)
        val scale = minOf(boxW / spanX, boxH / spanY).coerceAtMost(MAX_SCALE)
        val cx = (minX + maxX) / 2
        val cy = (minY + maxY) / 2
        val ox = pad + boxW / 2.0
        val oy = pad + boxH / 2.0
        fun sx(wx: Double) = (ox + (wx - cx) * scale).toFloat()
        fun sy(wy: Double) = (oy + (wy - cy) * scale).toFloat()

        drawTiles(context, canvas, width, height, scale, cx, cy, ox, oy, darkBasemap)
        // Settle the tiles back so the track reads over busy streets.
        canvas.drawColor(ground.copy(alpha = if (darkBasemap) 0.22f else 0.16f).toArgb())

        // Draw devices separately, each in time order, so two phones never zigzag into one line.
        val accent = (if (darkBasemap) NightAtlas.accent else DayAtlas.accent).toArgb()
        val glow = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            style = Paint.Style.STROKE; strokeCap = Paint.Cap.ROUND; strokeJoin = Paint.Join.ROUND
            strokeWidth = 7f * pxPerDp; color = accent; alpha = 64
        }
        val line = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            style = Paint.Style.STROKE; strokeCap = Paint.Cap.ROUND; strokeJoin = Paint.Join.ROUND
            strokeWidth = 2.2f * pxPerDp; color = accent
        }
        val dot = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL; color = accent; alpha = 190 }
        // A hop longer than this is a gap (a flight, a phone left off), not a road travelled.
        val maxHop = maxOf(28f * pxPerDp, 0.07f * hypot(width.toFloat(), height.toFloat()))

        val order = points.indices.groupBy { points[it].deviceId }.values.map { idx -> idx.sortedBy { points[it].timestamp } }
        val path = Path()
        val lonely = ArrayList<Int>()
        for (idx in order) {
            var prev = -1
            var runLen = 0
            for (i in idx) {
                val x = sx(xs[i]); val y = sy(ys[i])
                if (prev >= 0 && hypot(x - sx(xs[prev]), y - sy(ys[prev])) <= maxHop) {
                    path.lineTo(x, y); runLen++
                } else {
                    if (prev >= 0 && runLen == 0) lonely += prev
                    path.moveTo(x, y); runLen = 0
                }
                prev = i
            }
            if (prev >= 0 && runLen == 0) lonely += prev
        }
        canvas.drawPath(path, glow)
        canvas.drawPath(path, line)
        val r = 1.8f * pxPerDp
        lonely.forEach { canvas.drawCircle(sx(xs[it]), sy(ys[it]), r, dot) }

        if (padBottomDp > 0f) {
            // Fade the foot of the map into the ground so the chip over it stays legible.
            val top = height - (padBottomDp + 26f) * pxPerDp
            val fade = Paint().apply {
                shader = LinearGradient(
                    0f, top, 0f, height.toFloat(),
                    ground.copy(alpha = 0f).toArgb(), ground.copy(alpha = 0.72f).toArgb(), Shader.TileMode.CLAMP,
                )
            }
            canvas.drawRect(0f, top, width.toFloat(), height.toFloat(), fade)
        }

        // The newest fix: where you are (or last were).
        val last = points.indices.maxByOrNull { points[it].timestamp }
        if (last != null) {
            val x = sx(xs[last]); val y = sy(ys[last])
            val halo = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = accent; alpha = 60 }
            canvas.drawCircle(x, y, 10f * pxPerDp, halo)
            canvas.drawCircle(x, y, 5.2f * pxPerDp, Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.White.toArgb() })
            canvas.drawCircle(x, y, 3.4f * pxPerDp, Paint(Paint.ANTI_ALIAS_FLAG).apply { color = accent })
        }
        return bmp
    }

    /** min/max of [v], trimmed to the 1st–99th percentile unless [all] (or there are too few to trim). */
    private fun bounds(v: DoubleArray, all: Boolean): Pair<Double, Double> {
        if (all || v.size < 60) return v.min() to v.max()
        val s = v.sorted()
        return s[(s.size * 0.01).toInt()] to s[(s.size * 0.99).toInt().coerceAtMost(s.lastIndex)]
    }

    private suspend fun drawTiles(
        context: Context, canvas: Canvas, width: Int, height: Int,
        scale: Double, cx: Double, cy: Double, ox: Double, oy: Double, dark: Boolean,
    ) {
        // The zoom whose tiles are drawn at least 1:1 (sharp, never upscaled).
        val z = ceil(ln(scale / 256.0) / ln(2.0)).toInt().coerceIn(1, 17)
        val n = 1 shl z
        val x0 = floor((cx - ox / scale) * n).toInt()
        val x1 = floor((cx + (width - ox) / scale) * n).toInt()
        val y0 = floor((cy - oy / scale) * n).toInt().coerceAtLeast(0)
        val y1 = floor((cy + (height - oy) / scale) * n).toInt().coerceAtMost(n - 1)
        val wanted = buildList { for (ty in y0..y1) for (tx in x0..x1) add(tx to ty) }
        if (wanted.isEmpty() || wanted.size > MAX_TILES) return

        val loaded = withTimeoutOrNull(20_000L) {
            coroutineScope {
                wanted.map { (tx, ty) ->
                    async { Triple(tx, ty, StaticBasemap.load(context, StaticBasemap.Tile(z, Math.floorMod(tx, n), ty))) }
                }.awaitAll()
            }
        } ?: return

        val paint = Paint(Paint.FILTER_BITMAP_FLAG).apply {
            colorFilter = ColorMatrixColorFilter(
                if (dark) ColorMatrix(NIGHT_TILE_MATRIX)
                // Day: the calm paper look — OSM's colours pulled most of the way to grey.
                else ColorMatrix().apply { setSaturation(0.35f) },
            )
        }
        val px = scale / n
        loaded.forEach { (tx, ty, img) ->
            val tile = img?.asAndroidBitmap() ?: return@forEach
            val left = floor(ox + (tx.toDouble() / n - cx) * scale).toInt()
            val top = floor(oy + (ty.toDouble() / n - cy) * scale).toInt()
            // +1 px so neighbouring tiles overlap rather than leave hairline seams.
            val side = ceil(px).toInt() + 1
            canvas.drawBitmap(tile, null, Rect(left, top, left + side, top + side), paint)
        }
    }
}
