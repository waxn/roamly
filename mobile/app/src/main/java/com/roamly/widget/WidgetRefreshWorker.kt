package com.roamly.widget

import android.appwidget.AppWidgetManager
import android.content.ComponentName
import android.content.Context
import android.graphics.Bitmap
import android.util.Log
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.GlanceAppWidgetManager
import androidx.glance.appwidget.GlanceAppWidgetReceiver
import androidx.glance.appwidget.state.updateAppWidgetState
import androidx.hilt.work.HiltWorker
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.roamly.data.api.RoamlyApi
import com.roamly.data.cache.DiskCache
import com.roamly.data.local.LocationStore
import com.roamly.data.prefs.UserPreferences
import dagger.assisted.Assisted
import dagger.assisted.AssistedInject
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import java.io.FileOutputStream
import java.util.concurrent.TimeUnit

private const val TAG = "WidgetRefresh"

/**
 * Keeps the home-screen widgets current. Fetches what they show (lifetime stats,
 * the daily distance series, the achievements badge summary) into [DiskCache],
 * pulls the location delta into [LocationStore], draws each map widget's bitmap
 * from that local copy, then repaints every widget. The widgets themselves only
 * ever read those caches, so a repaint is instant and works offline.
 *
 * Runs every [PERIOD_MIN] minutes while at least one widget is placed (and never
 * otherwise), whenever the app comes to the front and has not refreshed for
 * [STALE_MS], and straight away when a widget is added, resized or set to a new
 * period. Only network reads and its own files: nothing here touches the
 * tracking database.
 */
@HiltWorker
class WidgetRefreshWorker @AssistedInject constructor(
    @Assisted appContext: Context,
    @Assisted params: WorkerParameters,
    private val api: RoamlyApi,
    private val prefs: UserPreferences,
    private val disk: DiskCache,
    private val store: LocationStore,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val ctx = applicationContext
        if (!RoamlyWidgets.anyPlaced(ctx)) {
            WidgetUpdates.cancel(ctx)
            return Result.success()
        }
        if (prefs.sessionId.first().isNullOrBlank()) {
            // Signed out: the widgets draw their "open Roamly" state.
            RoamlyWidgets.repaintAll(ctx)
            return Result.success()
        }
        val mapsOnly = inputData.getBoolean(KEY_MAPS_ONLY, false)
        val onlyId = inputData.getInt(KEY_WIDGET_ID, AppWidgetManager.INVALID_APPWIDGET_ID)

        if (!mapsOnly) coroutineScope {
            val placed = RoamlyWidgets.placedKinds(ctx)
            if (WidgetKind.STATS in placed || WidgetKind.OVERVIEW in placed) launch {
                runCatching { api.getStats(all = 1) }.getOrNull()?.takeIf { it.isSuccessful }?.body()
                    ?.let { disk.write(DiskCache.STATS, it) }
            }
            // Every kind shows a distance somewhere.
            launch {
                runCatching { api.getDistance() }.getOrNull()?.takeIf { it.isSuccessful }?.body()
                    ?.let { disk.write(CACHE_DISTANCE, it) }
            }
            if (WidgetKind.ACHIEVEMENTS in placed || WidgetKind.OVERVIEW in placed) launch {
                // Badges only (`only=game`): the full payload carries every map polygon.
                runCatching { api.getAchievements() }.getOrNull()?.takeIf { it.isSuccessful }?.body()
                    ?.let { disk.write(CACHE_ACHIEVEMENTS, it) }
            }
            launch { runCatching { store.syncIfDue() } }
        }
        // Paint the figures first; the maps can take a few seconds of tile fetching.
        if (!mapsOnly) RoamlyWidgets.repaint(ctx, WidgetKind.STATS, WidgetKind.ACHIEVEMENTS)

        renderMaps(ctx, onlyId.takeIf { it != AppWidgetManager.INVALID_APPWIDGET_ID })
        // A maps-only pass for every widget is a theme change: the figure widgets need the new colours too.
        if (mapsOnly && onlyId == AppWidgetManager.INVALID_APPWIDGET_ID) RoamlyWidgets.repaintAll(ctx)
        else RoamlyWidgets.repaint(ctx, WidgetKind.MAP, WidgetKind.OVERVIEW)
        WidgetStore.markRefreshed(ctx)
        return Result.success()
    }

    private suspend fun renderMaps(ctx: Context, onlyId: Int?) {
        val manager = GlanceAppWidgetManager(ctx)
        val darkPref = prefs.darkMode.first()
        val systemDark = (ctx.resources.configuration.uiMode and android.content.res.Configuration.UI_MODE_NIGHT_MASK) ==
            android.content.res.Configuration.UI_MODE_NIGHT_YES
        val darkTheme = darkPref ?: systemDark
        val basemap = prefs.mapBasemap.first()
        // Same rule as the main map: "Dark" (its default) is always night-tinted, "Auto" follows the theme.
        val darkBasemap = basemap == "Dark" || (basemap == "Auto" && darkTheme)
        val density = ctx.resources.displayMetrics.density

        for (kind in listOf(WidgetKind.MAP, WidgetKind.OVERVIEW)) {
            val ids = runCatching { manager.getGlanceIds(kind.widget.javaClass) }.getOrDefault(emptyList())
            for (glanceId in ids) {
                val appWidgetId = manager.getAppWidgetId(glanceId)
                if (onlyId != null && appWidgetId != onlyId) continue
                // Signed out while this ran: draw nothing more of the old account's travels.
                if (prefs.sessionId.first().isNullOrBlank()) return
                try {
                    val sizes = manager.getAppWidgetSizes(glanceId)
                    val size = sizes.maxByOrNull { it.width.value * it.height.value } ?: DpSize(250.dp, 180.dp)
                    val area = if (kind == WidgetKind.OVERVIEW) OverviewLayout.of(size).map else size
                    val period = WidgetStore.period(ctx, appWidgetId)
                    val points = loadPoints(period)
                    val (w, h) = WidgetMapRenderer.pixelSize(area, density)
                    val bmp = WidgetMapRenderer.render(
                        ctx, points, w, h, pxPerDp = w / area.width.value,
                        darkBasemap = darkBasemap, darkTheme = darkTheme,
                        padBottomDp = if (kind == WidgetKind.MAP) MAP_CHIP_SPACE_DP else 0f,
                        fitAll = period == WidgetPeriod.ALL,
                    )
                    val file = WidgetStore.mapFile(ctx, appWidgetId)
                    // A unique temp name: a full refresh and a period change may draw the same widget at once.
                    val tmp = java.io.File(file.parentFile, "${file.name}.${System.nanoTime()}.tmp")
                    FileOutputStream(tmp).use { bmp.compress(Bitmap.CompressFormat.PNG, 100, it) }
                    bmp.recycle()
                    tmp.renameTo(file)
                    WidgetStore.setRendered(ctx, appWidgetId, period, darkBasemap, empty = points.isEmpty())
                } catch (e: Exception) {
                    Log.w(TAG, "Map render failed for widget $appWidgetId", e)
                }
            }
        }
    }

    /** The period's points from the on-device mirror, thinned for drawing. */
    private suspend fun loadPoints(period: WidgetPeriod) = when (val start = period.startMs()) {
        null -> store.periodOverview(hours = null, maxPoints = MAX_POINTS)
        else -> store.timeRange(start, System.currentTimeMillis() + 60_000L, MAX_POINTS)
    }

    companion object {
        const val KEY_MAPS_ONLY = "maps_only"
        const val KEY_WIDGET_ID = "widget_id"
        private const val MAX_POINTS = 4_000
    }
}

/** Scheduling for [WidgetRefreshWorker]. */
object WidgetUpdates {
    private const val PERIODIC = "widget_refresh_periodic"
    private const val NOW = "widget_refresh_now"
    private const val TAG_NOW = "widget_refresh_one_shot"
    const val PERIOD_MIN = 30L
    /** Opening the app refreshes the widgets when they are older than this. */
    private const val STALE_MS = 10 * 60_000L

    private val network = Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()

    /** Keep the periodic refresh going while a widget is placed. Idempotent. */
    fun ensureScheduled(context: Context) {
        WorkManager.getInstance(context).enqueueUniquePeriodicWork(
            PERIODIC, ExistingPeriodicWorkPolicy.KEEP,
            PeriodicWorkRequestBuilder<WidgetRefreshWorker>(PERIOD_MIN, TimeUnit.MINUTES)
                .setConstraints(network)
                .build(),
        )
    }

    /** Refresh now. [mapsOnly] redraws maps from local data (no network needed); [appWidgetId] limits it to one widget. */
    fun refreshNow(context: Context, mapsOnly: Boolean = false, appWidgetId: Int? = null) {
        val req = OneTimeWorkRequestBuilder<WidgetRefreshWorker>()
            .setInputData(workDataOf(
                WidgetRefreshWorker.KEY_MAPS_ONLY to mapsOnly,
                WidgetRefreshWorker.KEY_WIDGET_ID to (appWidgetId ?: AppWidgetManager.INVALID_APPWIDGET_ID),
            ))
            .addTag(TAG_NOW)
            .apply { if (!mapsOnly) setConstraints(network) }
            .build()
        // A settings change replaces whatever is queued so the new choice is drawn; a full refresh never drops a pending one.
        WorkManager.getInstance(context).enqueueUniqueWork(
            if (mapsOnly) "$NOW-maps-${appWidgetId ?: "all"}" else NOW,
            if (mapsOnly) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP,
            req,
        )
    }

    /** The app came to the front: refresh if a widget is placed and the last refresh is stale. */
    fun refreshIfStale(context: Context) {
        if (!RoamlyWidgets.anyPlaced(context)) return
        ensureScheduled(context)
        if (System.currentTimeMillis() - WidgetStore.lastRefreshMs(context) > STALE_MS) refreshNow(context)
    }

    fun cancel(context: Context) {
        WorkManager.getInstance(context).cancelUniqueWork(PERIODIC)
    }

    /** Stop any one-shot refresh queued or running (sign-out). The periodic one stays: it finds no session and paints "signed out". */
    fun cancelPending(context: Context) {
        WorkManager.getInstance(context).cancelAllWorkByTag(TAG_NOW)
    }
}

enum class WidgetKind(val receiver: Class<out GlanceAppWidgetReceiver>, val widget: GlanceAppWidget) {
    STATS(StatsWidgetReceiver::class.java, StatsWidget()),
    ACHIEVEMENTS(AchievementsWidgetReceiver::class.java, AchievementsWidget()),
    MAP(MapWidgetReceiver::class.java, MapWidget()),
    OVERVIEW(OverviewWidgetReceiver::class.java, OverviewWidget()),
}

object RoamlyWidgets {
    fun placedKinds(context: Context): Set<WidgetKind> {
        val m = AppWidgetManager.getInstance(context) ?: return emptySet()
        return WidgetKind.entries.filter { m.getAppWidgetIds(ComponentName(context, it.receiver)).isNotEmpty() }.toSet()
    }

    fun anyPlaced(context: Context) = placedKinds(context).isNotEmpty()

    /**
     * Redraw every placed widget of [kinds] from the caches. Writes a fresh stamp
     * (and the sign-in and theme state) into each widget's Glance state first: a
     * widget whose session is still running only recomposes what reads that state.
     */
    suspend fun repaint(context: Context, vararg kinds: WidgetKind) {
        val env = loadEnv(context)
        val manager = GlanceAppWidgetManager(context)
        for (kind in kinds) {
            val ids = runCatching { manager.getGlanceIds(kind.widget.javaClass) }.getOrDefault(emptyList())
            for (id in ids) {
                runCatching {
                    updateAppWidgetState(context, id) { st ->
                        st[KEY_STAMP] = System.currentTimeMillis()
                        st[KEY_SIGNED_IN] = env.signedIn
                        st[KEY_DARK] = env.darkCode()
                    }
                    kind.widget.update(context, id)
                }.onFailure { Log.w(TAG, "Repaint failed for ${kind.name}", it) }
            }
        }
    }

    suspend fun repaintAll(context: Context) = repaint(context, *WidgetKind.entries.toTypedArray())

    /** Sign-out: drop every rendered map and cached figure, then repaint into the signed-out state. */
    suspend fun clearForSignOut(context: Context) {
        // A refresh already running could write the old account's figures back after the wipe.
        WidgetUpdates.cancelPending(context)
        WidgetStore.clearAll(context)
        repaintAll(context)
    }
}

/** Room the map widget keeps clear at the foot of its map for the period chip. */
internal const val MAP_CHIP_SPACE_DP = 34f
