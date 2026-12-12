package com.roamly.ui.tripblog

import android.content.Context
import android.content.Intent
import android.media.ExifInterface
import android.net.Uri
import android.os.Build
import android.provider.MediaStore
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

/** What a photo's EXIF says about where and when it was taken. */
data class ExifInfo(val lat: Double?, val lon: Double?, val takenAt: String?, val takenLabel: String?)

/**
 * Reads location + time from a picked photo, for the composer's suggestion chips.
 *
 * Android redacts GPS from shared media unless the app holds
 * ACCESS_MEDIA_LOCATION *and* asks for the original via setRequireOriginal —
 * which only works on MediaStore URIs. Newer photo pickers instead hand GPS
 * over on their own URI when the user allows it in the picker. Both streams
 * are read and the one with GPS wins; with neither the photo simply yields no
 * location. The time is usually still there.
 */
object MediaExif {
    private val EXIF_TIME = DateTimeFormatter.ofPattern("yyyy:MM:dd HH:mm:ss")
    private val LABEL = DateTimeFormatter.ofPattern("MMM d, h:mm a")

    fun read(context: Context, uri: Uri): ExifInfo? {
        // Every stream that opens is tried, and the first that carries GPS wins:
        // the "original" one can open and still be redacted, while the picker's
        // own URI carries GPS when the user allowed it in the picker.
        var exif: ExifInterface? = null
        var ll: FloatArray? = null
        for (e in open(context, uri)) {
            if (exif == null) exif = e
            val p = latLong(e)
            if (p != null) { exif = e; ll = p; break }
        }
        exif ?: return null
        val raw = exif.getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL)
            ?: exif.getAttribute(ExifInterface.TAG_DATETIME)
        // "OffsetTimeOriginal" (ExifInterface.TAG_OFFSET_TIME_ORIGINAL), spelled out
        // so lint does not tie the read to the API level that added the constant.
        val offset = exif.getAttribute("OffsetTimeOriginal")
        var iso: String? = null
        var label: String? = null
        runCatching {
            val local = LocalDateTime.parse(raw!!.trim().take(19), EXIF_TIME)
            label = local.format(LABEL) + " · from photo"
            // With an offset it is an instant. Without one it goes up as a
            // wall-clock time, which the server reads in the zone of the post's
            // location (the zone the camera's clock was in).
            iso = if (!offset.isNullOrBlank()) OffsetDateTime.of(local, ZoneOffset.of(offset.trim())).toString()
                  else local.toString()
        }
        return ExifInfo(
            lat = ll?.get(0)?.toDouble(),
            lon = ll?.get(1)?.toDouble(),
            takenAt = iso, takenLabel = label,
        )
    }

    private fun latLong(e: ExifInterface): FloatArray? {
        val ll = FloatArray(2)
        val ok = runCatching { e.getLatLong(ll) }.getOrDefault(false)
        return if (ok && !(ll[0] == 0f && ll[1] == 0f)) ll else null
    }

    /** The EXIF of each stream that opens: the unredacted original first, then the URI as given. */
    private fun open(context: Context, uri: Uri): Sequence<ExifInterface> = sequence {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            runCatching { MediaStore.setRequireOriginal(uri) }.getOrNull()?.let { u ->
                runCatching { context.contentResolver.openInputStream(u)?.use { ExifInterface(it) } }.getOrNull()?.let { yield(it) }
            }
        }
        runCatching { context.contentResolver.openInputStream(uri)?.use { ExifInterface(it) } }.getOrNull()?.let { yield(it) }
    }
}

/**
 * The photo picker, asking it to hand over each photo's location.
 *
 * Newer pickers (API 37.2 and Android 18) no longer go by
 * ACCESS_MEDIA_LOCATION: location is shared per picking session, only when the
 * app asks with EXTRA_REQUEST_LOCATION_METADATA_ACCESS, and the user sees a
 * toggle for it in the picker. Without the extra GPS is redacted, so the
 * composer's "where the photo was taken" chip would quietly stop appearing.
 * Older pickers ignore the extra and still go by the permission, which the
 * composer keeps asking for. Declining either way only loses the chip.
 */
class PickMediaWithLocation(maxItems: Int) : ActivityResultContracts.PickMultipleVisualMedia(maxItems) {
    override fun createIntent(context: Context, input: PickVisualMediaRequest): Intent =
        super.createIntent(context, input).putExtra(EXTRA_REQUEST_LOCATION_METADATA_ACCESS, true)

    private companion object {
        // MediaStore.EXTRA_REQUEST_LOCATION_METADATA_ACCESS, added in API 37.2;
        // spelled out so the build does not need that SDK.
        const val EXTRA_REQUEST_LOCATION_METADATA_ACCESS = "android.provider.extra.REQUEST_LOCATION_METADATA_ACCESS"
    }
}
