package com.roamly.tripblog

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.media.ExifInterface
import java.io.File
import kotlin.math.roundToInt

/**
 * Shrinks a trip-blog photo to what the server keeps before it is uploaded.
 *
 * The server stores nothing larger than [MAX_PX] on the long edge
 * (tracker/trip_blog.py PHOTO_MAX_PX) and re-encodes every upload, so sending
 * the camera original only cost time: a 12 MP photo is 3–6 MB and a 50 MP one
 * 12 MB or more, where the 2048 px JPEG made here is about 1–1.5 MB. On a phone
 * uplink that is most of the wait for a post to appear.
 *
 * The shrunk copy sits next to the outbox's copy as `<name>.up.jpg`, written to
 * a temp file and renamed, so a worker killed half way never resumes onto a
 * truncated JPEG. Anything that can't be decoded (HEIC before Android 9, an
 * odd format, running out of memory) goes up as it is: a post is never held up
 * or refused over this step.
 */
internal object PhotoPrep {
    /** tracker/trip_blog.py PHOTO_MAX_PX: the server keeps nothing bigger. */
    const val MAX_PX = 2048

    /** High enough that the server's own re-encode (q85) is the only real loss. */
    private const val QUALITY = 90

    /** A photo already this small and within [MAX_PX] goes up as it is. */
    private const val SMALL_BYTES = 1_500_000L

    /** The largest power-of-two sample size that still leaves the long edge at least [max]. */
    fun sampleSize(w: Int, h: Int, max: Int = MAX_PX): Int {
        var s = 1
        while (maxOf(w, h) / (s * 2) >= max) s *= 2
        return s
    }

    /** Width and height with the long edge at most [max], aspect kept. */
    fun target(w: Int, h: Int, max: Int = MAX_PX): Pair<Int, Int> {
        val long = maxOf(w, h)
        if (long <= max) return w to h
        val k = max.toDouble() / long
        return maxOf(1, (w * k).roundToInt()) to maxOf(1, (h * k).roundToInt())
    }

    /** Whether [src] needs shrinking at all. */
    fun needsShrink(w: Int, h: Int, bytes: Long): Boolean = maxOf(w, h) > MAX_PX || bytes > SMALL_BYTES

    /**
     * The file to upload for [src]: its shrunk copy (made once, reused on a
     * retry), or [src] itself when it is already small or can't be decoded.
     * [reencode] makes the copy whatever the size, for a format the server can't read (HEIC).
     */
    fun prepare(src: File, reencode: Boolean = false): File {
        val out = File(src.parentFile, src.nameWithoutExtension + ".up.jpg")
        if (out.exists() && out.length() > 0) return out
        return runCatching { shrink(src, out, reencode) }.getOrNull() ?: src
    }

    private fun shrink(src: File, out: File, reencode: Boolean): File? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(src.path, bounds)
        val w = bounds.outWidth
        val h = bounds.outHeight
        if (w <= 0 || h <= 0 || !(reencode || needsShrink(w, h, src.length()))) return null
        val orientation = runCatching {
            ExifInterface(src.path).getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)
        }.getOrDefault(ExifInterface.ORIENTATION_NORMAL)

        // Decode at a power-of-two fraction first, so a 50 MP photo never sits in memory whole.
        val decoded = BitmapFactory.decodeFile(src.path, BitmapFactory.Options().apply { inSampleSize = sampleSize(w, h) })
            ?: return null
        val (tw, th) = target(decoded.width, decoded.height)
        // BitmapFactory ignores EXIF orientation, and the JPEG written below carries
        // no EXIF, so the pixels are turned upright here, exactly once.
        val m = Matrix().apply {
            setScale(tw / decoded.width.toFloat(), th / decoded.height.toFloat())
            when (orientation) {
                ExifInterface.ORIENTATION_FLIP_HORIZONTAL -> postScale(-1f, 1f)
                ExifInterface.ORIENTATION_ROTATE_180 -> postRotate(180f)
                ExifInterface.ORIENTATION_FLIP_VERTICAL -> { postRotate(180f); postScale(-1f, 1f) }
                ExifInterface.ORIENTATION_TRANSPOSE -> { postRotate(90f); postScale(-1f, 1f) }
                ExifInterface.ORIENTATION_ROTATE_90 -> postRotate(90f)
                ExifInterface.ORIENTATION_TRANSVERSE -> { postRotate(-90f); postScale(-1f, 1f) }
                ExifInterface.ORIENTATION_ROTATE_270 -> postRotate(-90f)
            }
        }
        val upright = Bitmap.createBitmap(decoded, 0, 0, decoded.width, decoded.height, m, true)
        val tmp = File(out.parentFile, out.name + ".tmp")
        try {
            val ok = tmp.outputStream().use { upright.compress(Bitmap.CompressFormat.JPEG, QUALITY, it) }
            if (!ok || tmp.length() == 0L || !tmp.renameTo(out)) {
                tmp.delete()
                return null
            }
        } finally {
            if (upright !== decoded) upright.recycle()
            decoded.recycle()
        }
        return out
    }
}
