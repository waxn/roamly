package com.roamly.ui.record

import android.content.Context
import android.net.Uri
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.AddPhotoAlternate
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.DeleteOutline
import androidx.compose.material.icons.rounded.Edit
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import coil.compose.AsyncImage
import com.roamly.data.api.ActivityPhotoDto
import com.roamly.data.api.CaptionRequest
import com.roamly.data.api.RoamlyApi
import com.roamly.data.prefs.UserPreferences
import com.roamly.tripblog.PhotoPrep
import com.roamly.ui.kit.AtlasDialog
import com.roamly.ui.kit.AtlasField
import com.roamly.ui.kit.ErrorNote
import com.roamly.ui.kit.IconAction
import com.roamly.ui.kit.SectionTitle
import com.roamly.ui.kit.tappable
import com.roamly.ui.theme.Atlas
import com.roamly.ui.theme.SquircleRadius
import com.roamly.ui.theme.SquircleShape
import com.roamly.ui.trips.mediaUrl
import dagger.hilt.android.lifecycle.HiltViewModel
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.asRequestBody
import org.json.JSONObject
import java.io.File
import java.util.UUID
import javax.inject.Inject

data class ActivityPhotosState(
    val serverUrl: String = "",
    /** "2 of 5" while photos are going up, null otherwise. */
    val progress: String? = null,
    val error: String? = null,
)

/** Adding, captioning and removing an activity's photos. The list itself lives in [ActivityDetailState]. */
@HiltViewModel
class ActivityPhotosViewModel @Inject constructor(
    private val api: RoamlyApi,
    private val prefs: UserPreferences,
    @ApplicationContext private val context: Context,
) : ViewModel() {
    private val _state = MutableStateFlow(ActivityPhotosState())
    val state: StateFlow<ActivityPhotosState> = _state.asStateFlow()

    init { viewModelScope.launch { _state.update { it.copy(serverUrl = prefs.serverUrl.first() ?: "") } } }

    /** Upload [uris] one by one; [onAdded] gets each photo as the server accepts it. */
    fun add(activityId: Int, uris: List<Uri>, onAdded: (List<ActivityPhotoDto>) -> Unit) {
        if (uris.isEmpty() || _state.value.progress != null) return
        viewModelScope.launch {
            var failed = 0
            var reason: String? = null
            uris.forEachIndexed { i, uri ->
                _state.update { it.copy(progress = "${i + 1} of ${uris.size}", error = null) }
                val dir = File(context.cacheDir, "activity_photos/${UUID.randomUUID()}")
                try {
                    val file = withContext(Dispatchers.IO) { copyIn(uri, dir) }
                    val part = MultipartBody.Part.createFormData("photos", "photo.jpg", file.asRequestBody("image/jpeg".toMediaType()))
                    val r = api.uploadActivityPhoto(activityId, part)
                    if (r.isSuccessful) onAdded(r.body()?.photos.orEmpty())
                    else { failed++; reason = reason ?: serverError(r.errorBody()?.string()) ?: "The server answered ${r.code()}." }
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    failed++
                    reason = reason ?: "Check your connection and try again."
                } finally {
                    dir.deleteRecursively()
                }
            }
            _state.update {
                it.copy(progress = null, error = if (failed == 0) null
                    else "${if (failed == 1) "A photo wasn't" else "$failed photos weren't"} added. ${reason.orEmpty()}")
            }
        }
    }

    fun caption(photo: ActivityPhotoDto, text: String, onSaved: (ActivityPhotoDto) -> Unit) = viewModelScope.launch {
        val r = runCatching { api.captionActivityPhoto(photo.id, CaptionRequest(text)) }.getOrNull()
        val saved = r?.takeIf { it.isSuccessful }?.body()?.photo
        if (saved != null) { _state.update { it.copy(error = null) }; onSaved(saved) }
        else _state.update { it.copy(error = "The caption wasn't saved. Check your connection and try again.") }
    }

    fun remove(photo: ActivityPhotoDto, onRemoved: () -> Unit) = viewModelScope.launch {
        // 404 means it is already gone, which is what was asked for.
        val r = runCatching { api.deleteActivityPhoto(photo.id) }.getOrNull()
        if (r != null && (r.isSuccessful || r.code() == 404)) { _state.update { it.copy(error = null) }; onRemoved() }
        else _state.update { it.copy(error = "The photo wasn't removed. Check your connection and try again.") }
    }

    /** A copy of [uri] at the size the server keeps, as a format it can read. */
    private fun copyIn(uri: Uri, dir: File): File {
        dir.mkdirs()
        val src = File(dir, "src")
        context.contentResolver.openInputStream(uri)!!.use { s -> src.outputStream().use { s.copyTo(it) } }
        val readable = context.contentResolver.getType(uri) in setOf("image/jpeg", "image/png", "image/webp")
        return PhotoPrep.prepare(src, reencode = !readable)
    }

    private fun serverError(body: String?): String? =
        runCatching { JSONObject(body.orEmpty()).optString("error").ifBlank { null } }.getOrNull()
}

/** The photo strip on an activity: an Add tile, then the photos. */
@Composable
fun ActivityPhotosSection(
    activityId: Int,
    photos: List<ActivityPhotoDto>,
    onChange: ((List<ActivityPhotoDto>) -> List<ActivityPhotoDto>) -> Unit,
    viewModel: ActivityPhotosViewModel = hiltViewModel(),
) {
    val state by viewModel.state.collectAsState()
    val c = Atlas.colors
    var open by remember { mutableStateOf<Int?>(null) }
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.GetMultipleContents()) { uris ->
        viewModel.add(activityId, uris) { added -> onChange { it + added } }
    }
    val tile = SquircleShape(SquircleRadius.control)
    Column(Modifier.fillMaxWidth()) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            SectionTitle("Photos", Modifier.weight(1f))
            state.progress?.let {
                Text(it, style = MaterialTheme.typography.labelMedium, color = c.textMuted)
                Spacer(Modifier.width(8.dp))
                CircularProgressIndicator(Modifier.size(16.dp), strokeWidth = 2.dp, color = c.accent)
            }
        }
        if (open == null) state.error?.let { ErrorNote(it, Modifier.padding(bottom = 10.dp)) }
        LazyRow(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            item {
                Box(
                    Modifier.size(96.dp).clip(tile).background(c.surfaceHigh).border(1.dp, c.lineStrong, tile)
                        .tappable { if (state.progress == null) picker.launch("image/*") },
                    contentAlignment = Alignment.Center,
                ) {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Icon(Icons.Rounded.AddPhotoAlternate, null, tint = c.accent)
                        Text("Add", style = MaterialTheme.typography.labelMedium, color = c.textMuted)
                    }
                }
            }
            itemsIndexed(photos, key = { _, p -> p.id }) { i, p ->
                AsyncImage(
                    mediaUrl(state.serverUrl, p.thumbnail.ifBlank { p.url }), p.caption.ifBlank { "Photo ${i + 1}" },
                    Modifier.size(96.dp).clip(tile).background(c.surfaceHigh).tappable { open = i },
                    contentScale = ContentScale.Crop,
                )
            }
        }
    }
    val at = open
    if (at != null && photos.isNotEmpty()) PhotoViewer(
        photos, at, state.serverUrl, state.error,
        onCaption = { p, text -> viewModel.caption(p, text) { saved -> onChange { list -> list.map { if (it.id == saved.id) saved else it } } } },
        onRemove = { p -> viewModel.remove(p) { onChange { list -> list.filterNot { it.id == p.id } } } },
        onClose = { open = null },
    )
    // Closing itself when the last photo is removed, so adding one later doesn't reopen it.
    LaunchedEffect(photos.isEmpty()) { if (photos.isEmpty()) open = null }
}

@Composable
private fun PhotoViewer(
    photos: List<ActivityPhotoDto>, start: Int, serverUrl: String, error: String?,
    onCaption: (ActivityPhotoDto, String) -> Unit, onRemove: (ActivityPhotoDto) -> Unit, onClose: () -> Unit,
) {
    val pager = rememberPagerState(initialPage = start.coerceIn(0, photos.lastIndex)) { photos.size }
    var editing by remember { mutableStateOf<ActivityPhotoDto?>(null) }
    var removing by remember { mutableStateOf<ActivityPhotoDto?>(null) }
    Dialog(onDismissRequest = onClose, properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        Column(Modifier.fillMaxSize().background(Color.Black).statusBarsPadding().navigationBarsPadding()) {
            val photo = photos.getOrNull(pager.currentPage) ?: return@Column
            Row(Modifier.fillMaxWidth().padding(12.dp), horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("${pager.currentPage + 1} / ${photos.size}", Modifier.weight(1f), style = MaterialTheme.typography.labelMedium, color = Color.White)
                IconAction(Icons.Rounded.Edit, "Caption", { editing = photo }, tint = Color.White, container = Color.White.copy(alpha = 0.16f))
                IconAction(Icons.Rounded.DeleteOutline, "Remove photo", { removing = photo }, tint = Color.White, container = Color.White.copy(alpha = 0.16f))
                IconAction(Icons.Rounded.Close, "Close", onClose, tint = Color.White, container = Color.White.copy(alpha = 0.16f))
            }
            HorizontalPager(pager, Modifier.weight(1f).fillMaxWidth(), key = { photos.getOrNull(it)?.id ?: it }) { i ->
                val p = photos.getOrNull(i)
                if (p != null) AsyncImage(mediaUrl(serverUrl, p.url), p.caption.ifBlank { "Photo ${i + 1}" }, Modifier.fillMaxSize(), contentScale = ContentScale.Fit)
            }
            error?.let { ErrorNote(it, Modifier.padding(16.dp)) }
            if (photo.caption.isNotBlank()) {
                Text(photo.caption, Modifier.fillMaxWidth().padding(20.dp), style = MaterialTheme.typography.bodyMedium, color = Color.White)
            }
        }
        editing?.let { p ->
            var text by remember(p.id) { mutableStateOf(p.caption) }
            AtlasDialog(
                title = "Caption", onDismiss = { editing = null }, confirmText = "Save",
                onConfirm = { editing = null; onCaption(p, text.trim()) },
                body = { AtlasField(text, { text = it.take(300) }, Modifier.imePadding(), placeholder = "What is this?", singleLine = false, maxLines = 4) },
            )
        }
        removing?.let { p ->
            AtlasDialog(
                title = "Remove this photo?", onDismiss = { removing = null }, confirmText = "Remove",
                onConfirm = { removing = null; onRemove(p) },
                destructive = true, icon = Icons.Rounded.DeleteOutline,
                body = { Text("It is deleted from the activity.") },
            )
        }
    }
}
