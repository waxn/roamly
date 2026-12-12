package com.roamly.data.intro

import android.content.Context
import com.roamly.data.api.RoamlyApi
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import kotlin.math.cos

/** One visited place for the opening animation: its outline, centred on 0 and scaled into [-0.5, 0.5]. */
class IntroShape(val name: String, val kind: String, val pts: FloatArray)

/**
 * The opening animation's places, built ahead of time so a launch never waits
 * on the network.
 *
 * [refresh] runs in the background once signed in (at most every
 * [REFRESH_MS], or at once for a different account): it fetches the visited
 * countries, US states and regions abroad from `/api/achievements/intro/`,
 * projects each outline into a unit box here (so launch only reads numbers and
 * draws), and writes them to `filesDir/intro/shapes.json` (temp file + rename).
 * [load] is all the splash does: one small file read. With nothing stored yet
 * (a new install, a server without the endpoint, or no scan yet) it returns
 * nothing and the splash plays its plain version. Sign-out [clear]s it, since
 * the outlines say where the account has been.
 *
 * Written with org.json by hand rather than Gson, so R8 renaming nothing can
 * break a stored file.
 */
object IntroStore {
    const val REFRESH_MS = 12 * 60 * 60 * 1000L

    private fun file(context: Context) = File(File(context.filesDir, "intro"), "shapes.json")

    /**
     * Project a `[[lon, lat], …]` ring for drawing: longitudes squeezed by the
     * cosine of the middle latitude (so a northern country keeps its shape), y
     * flipped to screen-down, centred on 0 and scaled so the longer side is 1.
     * A ring crossing the antimeridian is unwrapped first. Null when it can't
     * be drawn.
     */
    fun project(ring: List<List<Double>>): FloatArray? {
        val pts = ring.filter { it.size >= 2 }
        if (pts.size < 3) return null
        var lons = pts.map { it[0] }
        val lats = pts.map { it[1] }
        if (lons.max() - lons.min() > 180) lons = lons.map { if (it < 0) it + 360 else it }
        val k = cos(Math.toRadians((lats.min() + lats.max()) / 2))
        val xs = lons.map { it * k }
        val ys = lats.map { -it }
        val cx = (xs.min() + xs.max()) / 2
        val cy = (ys.min() + ys.max()) / 2
        val span = maxOf(xs.max() - xs.min(), ys.max() - ys.min())
        if (span <= 0.0) return null
        val out = FloatArray(pts.size * 2)
        for (i in pts.indices) {
            out[2 * i] = ((xs[i] - cx) / span).toFloat()
            out[2 * i + 1] = ((ys[i] - cy) / span).toFloat()
        }
        return out
    }

    /** What the splash draws; empty when nothing is stored or it can't be read. */
    fun load(context: Context): List<IntroShape> = runCatching {
        val f = file(context)
        if (!f.exists()) return emptyList()
        decode(JSONObject(f.readText()))
    }.getOrDefault(emptyList())

    internal fun decode(o: JSONObject): List<IntroShape> {
        val arr = o.optJSONArray("shapes") ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            val s = arr.optJSONObject(i) ?: return@mapNotNull null
            val p = s.optJSONArray("pts") ?: return@mapNotNull null
            if (p.length() < 6) return@mapNotNull null
            IntroShape(s.optString("name"), s.optString("kind"), FloatArray(p.length()) { p.optDouble(it).toFloat() })
        }
    }

    internal fun encode(owner: String, shapes: List<IntroShape>): JSONObject = JSONObject()
        .put("owner", owner)
        .put("shapes", JSONArray().apply {
            shapes.forEach { s ->
                put(JSONObject().put("name", s.name).put("kind", s.kind)
                    .put("pts", JSONArray().apply { s.pts.forEach { put(Math.round(it * 1000) / 1000.0) } }))
            }
        })

    private fun owner(context: Context): String? = runCatching {
        val f = file(context)
        if (f.exists()) JSONObject(f.readText()).optString("owner") else null
    }.getOrNull()

    /**
     * Fetch and store the places, unless what is stored is this [owner]'s and
     * younger than [REFRESH_MS]. Any failure leaves the stored file as it was.
     * Call off the main thread.
     */
    suspend fun refresh(context: Context, api: RoamlyApi, owner: String) {
        val f = file(context)
        if (f.exists() && System.currentTimeMillis() - f.lastModified() < REFRESH_MS && owner(context) == owner) return
        val r = runCatching { api.getIntroOutlines() }.getOrNull() ?: return
        val body = r.body()
        if (!r.isSuccessful || body == null || body.status != "ready") return
        val shapes = body.places.mapNotNull { p -> project(p.ring)?.let { IntroShape(p.name, p.kind, it) } }
        runCatching {
            f.parentFile?.mkdirs()
            val tmp = File(f.parentFile, f.name + ".tmp")
            tmp.writeText(encode(owner, shapes).toString())
            if (!tmp.renameTo(f)) tmp.delete()
        }
    }

    fun clear(context: Context) {
        runCatching { file(context).parentFile?.deleteRecursively() }
    }
}
