package com.roamly.ui.kit

import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.Spring
import androidx.compose.animation.core.animateDpAsState
import androidx.compose.animation.core.spring
import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsPressedAsState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import com.roamly.ui.theme.Atlas
import com.roamly.ui.theme.SquircleRadius
import com.roamly.ui.theme.SquircleShape
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.Stable
import androidx.compose.runtime.State
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.semantics.ProgressBarRangeInfo
import androidx.compose.ui.semantics.progressBarRangeInfo
import androidx.compose.ui.semantics.semantics
import kotlinx.coroutines.isActive
import com.roamly.ui.theme.AtlasColors
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.keyframes
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.gestures.waitForUpOrCancellation
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.onClick
import androidx.compose.ui.semantics.role
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import androidx.compose.foundation.interaction.collectIsFocusedAsState

enum class ButtonKind { Primary, Secondary, Ghost, Danger, Glass }

/**
 * The app's button. Pill-shaped, springy, with a haptic and a loading state.
 *
 * Button to progress: while [loading], the label stays (so the width holds) and
 * the button becomes a progress bar: a sweep when the length is unknown, or a
 * fill to [progress] (0..1) when the caller knows it. When loading ends, the
 * bar fills the button and fades out.
 */
@Composable
fun AtlasButton(
    text: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    kind: ButtonKind = ButtonKind.Primary,
    icon: ImageVector? = null,
    enabled: Boolean = true,
    loading: Boolean = false,
    compact: Boolean = false,
    feel: Feel = Feel.Click,
    progress: Float? = null,
) {
    val c = Atlas.colors
    val (fill, content) = buttonColors(kind, c)
    val active = enabled && !loading
    val shape = SquircleShape(SquircleRadius.control)
    val bar = rememberProgressBar(loading, progress)
    Row(
        modifier = modifier
            .clip(shape)
            .background(if (enabled) fill else fill.copy(alpha = if (fill == Color.Transparent) 0f else 0.4f))
            .then(if (kind == ButtonKind.Glass) Modifier.border(1.dp, c.lineStrong, shape) else Modifier)
            .drawBehind { bar.draw(this, content) }
            .semantics {
                if (loading) progressBarRangeInfo =
                    if (progress != null) ProgressBarRangeInfo(progress.coerceIn(0f, 1f), 0f..1f) else ProgressBarRangeInfo.Indeterminate
            }
            .tappable(enabled = active, feel = feel, onClick = onClick)
            .heightIn(min = if (compact) 38.dp else 52.dp)
            .padding(horizontal = if (compact) 16.dp else 22.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.Center,
    ) {
        val tint = if (enabled) content else content.copy(alpha = 0.45f)
        if (icon != null) {
            Icon(icon, null, tint = tint, modifier = Modifier.size(if (compact) 16.dp else 19.dp))
            Spacer(Modifier.width(8.dp))
        }
        Text(
            text,
            style = if (compact) MaterialTheme.typography.labelLarge else MaterialTheme.typography.titleSmall,
            color = tint,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
        )
    }
}

internal fun buttonColors(kind: ButtonKind, c: AtlasColors): Pair<Color, Color> = with(c) {
    when (kind) {
        ButtonKind.Primary -> text to bg
        ButtonKind.Secondary -> surfaceHighest to text
        ButtonKind.Ghost -> Color.Transparent to text
        ButtonKind.Danger -> dangerSoft to danger
        ButtonKind.Glass -> glass to text
    }
}

/**
 * Hold to confirm: a button that fires only after it has been held for
 * [holdMillis] while a fill runs across it. Letting go early drains the fill;
 * a quick tap shakes the button and swaps its label for [hint] for a moment.
 * TalkBack's activate action confirms at once, so it stays usable without a
 * long press. Used for the confirm action of destructive [AtlasDialog]s.
 */
@Composable
fun HoldToConfirmButton(
    text: String,
    onConfirm: () -> Unit,
    modifier: Modifier = Modifier,
    kind: ButtonKind = ButtonKind.Danger,
    compact: Boolean = true,
    holdMillis: Int = 800,
    hint: String = "Hold to " + text.replaceFirstChar { it.lowercase() },
) {
    val c = Atlas.colors
    val (fill, content) = buttonColors(kind, c)
    val haptics = rememberHaptics()
    val scope = rememberCoroutineScope()
    val density = LocalDensity.current.density
    val held = remember { Animatable(0f) }
    val shake = remember { Animatable(0f) }
    var showHint by remember { mutableStateOf(false) }
    var done by remember { mutableStateOf(false) }
    val confirm by rememberUpdatedState(onConfirm)
    LaunchedEffect(showHint) { if (showHint) { delay(1800); showHint = false } }
    fun fire() {
        if (done) return
        done = true
        haptics.thud()
        confirm()
    }
    val shape = SquircleShape(SquircleRadius.control)
    Row(
        modifier = modifier
            .graphicsLayer { translationX = shake.value }
            .clip(shape)
            .background(fill)
            .drawBehind { drawRect(content.copy(alpha = 0.28f), size = Size(size.width * held.value, size.height)) }
            .pointerInput(Unit) {
                awaitEachGesture {
                    awaitFirstDown(requireUnconsumed = false)
                    if (done) return@awaitEachGesture
                    haptics.tick()
                    val run = scope.launch {
                        held.animateTo(1f, tween(((1f - held.value) * holdMillis).toInt().coerceAtLeast(1), easing = LinearEasing))
                        fire()
                    }
                    val up = waitForUpOrCancellation()
                    if (!done) {
                        run.cancel()
                        scope.launch { held.animateTo(0f, tween(250)) }
                        if (up != null) {
                            showHint = true
                            scope.launch {
                                shake.animateTo(0f, keyframes {
                                    durationMillis = 340
                                    -6f * density at 60
                                    6f * density at 130
                                    -4f * density at 200
                                    2f * density at 270
                                })
                            }
                        }
                    }
                }
            }
            .semantics(mergeDescendants = true) {
                role = Role.Button
                onClick(label = text) { fire(); true }
            }
            .heightIn(min = if (compact) 38.dp else 52.dp)
            .padding(horizontal = if (compact) 16.dp else 22.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.Center,
    ) {
        Text(
            if (showHint) hint else text,
            style = if (compact) MaterialTheme.typography.labelLarge else MaterialTheme.typography.titleSmall,
            color = content,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
        )
    }
}

/** The progress bar a working button draws behind its label (see [AtlasButton]). */
@Stable
internal class ProgressBar(
    private val sweep: () -> Float,
    private val fillTo: State<Float>,
    private val alpha: State<Float>,
    private val known: () -> Boolean,
    private val ending: () -> Boolean,
) {
    fun draw(scope: DrawScope, color: Color) = with(scope) {
        val a = alpha.value
        if (a <= 0.001f) return@with
        val w = size.width
        val (x, bw) = when {
            ending() -> 0f to w
            known() -> 0f to w * fillTo.value
            else -> w * sweep() to w * 0.45f
        }
        drawRect(color.copy(alpha = 0.22f * a), topLeft = Offset(x, 0f), size = Size(bw, size.height))
    }
}

@Composable
internal fun rememberProgressBar(loading: Boolean, progress: Float?): ProgressBar {
    // Runs only while loading: an idle button must not tick frames.
    val sweep = remember { Animatable(-0.45f) }
    LaunchedEffect(loading, progress == null) {
        if (loading && progress == null) while (isActive) {
            sweep.snapTo(-0.45f)
            sweep.animateTo(1f, tween(1100, easing = FastOutSlowInEasing))
        }
    }
    val fillTo = animateFloatAsState((progress ?: 0f).coerceIn(0f, 1f), tween(300), label = "btnFill")
    val alpha = animateFloatAsState(if (loading) 1f else 0f, tween(if (loading) 150 else 450, delayMillis = if (loading) 0 else 120), label = "btnBar")
    val known = rememberUpdatedState(progress != null)
    val ending = rememberUpdatedState(!loading)
    return remember { ProgressBar({ sweep.value }, fillTo, alpha, { known.value }, { ending.value }) }
}

/** A round icon button. [container] null = bare icon. */
@Composable
fun IconAction(
    icon: ImageVector,
    contentDescription: String?,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    tint: Color = Atlas.colors.text,
    container: Color? = Atlas.colors.surfaceHigh,
    size: Dp = 42.dp,
    iconSize: Dp = 20.dp,
    enabled: Boolean = true,
    feel: Feel = Feel.Click,
    bordered: Boolean = false,
) {
    val c = Atlas.colors
    val shape = SquircleShape(50)
    Box(
        modifier = modifier
            .size(size)
            .clip(shape)
            .then(if (container != null) Modifier.background(container) else Modifier)
            .then(if (bordered) Modifier.border(1.dp, c.lineStrong, shape) else Modifier)
            .tappable(enabled = enabled, feel = feel, pressedScale = 0.88f, onClick = onClick),
        contentAlignment = Alignment.Center,
    ) {
        Icon(icon, contentDescription, tint = if (enabled) tint else tint.copy(alpha = 0.35f), modifier = Modifier.size(iconSize))
    }
}

/** A selectable chip. */
@Composable
fun AtlasChip(
    label: String,
    selected: Boolean,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    icon: ImageVector? = null,
    tint: Color = Atlas.colors.accent,
) {
    val c = Atlas.colors
    val bg by animateColorAsState(if (selected) tint.copy(alpha = 0.18f) else c.surfaceHigh, label = "chipBg")
    val fg by animateColorAsState(if (selected) tint else c.textMuted, label = "chipFg")
    val border by animateColorAsState(if (selected) tint.copy(alpha = 0.55f) else Color.Transparent, label = "chipBorder")
    val shape = SquircleShape(50)
    Row(
        modifier = modifier
            .clip(shape)
            .background(bg)
            .border(1.dp, border, shape)
            .tappable(feel = Feel.Select, pressedScale = 0.92f, role = Role.Checkbox, onClick = onClick)
            .heightIn(min = 36.dp)
            .padding(horizontal = 14.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        if (icon != null) {
            Icon(icon, null, tint = fg, modifier = Modifier.size(16.dp))
            Spacer(Modifier.width(6.dp))
        }
        Text(label, style = MaterialTheme.typography.labelLarge, color = fg, maxLines = 1)
    }
}

/**
 * A segmented control with an indicator that glides between segments.
 * Every segment gets an equal share of the width.
 */
@Composable
fun SegmentedSwitch(
    options: List<String>,
    selected: Int,
    onSelect: (Int) -> Unit,
    modifier: Modifier = Modifier,
    glass: Boolean = false,
) {
    val c = Atlas.colors
    val haptics = rememberHaptics()
    val shape = SquircleShape(50)
    // 44dp at the default font size, taller as the user's font scale grows, so
    // the labels are not clipped (the segments fill whatever height this is).
    val height = 44.dp * androidx.compose.ui.platform.LocalDensity.current.fontScale.coerceAtLeast(1f)
    BoxWithConstraints(
        modifier = modifier
            .height(height)
            .clip(shape)
            .background(if (glass) c.glass else c.surfaceHigh)
            .then(if (glass) Modifier.border(1.dp, c.lineStrong, shape) else Modifier)
            .padding(4.dp),
    ) {
        val count = options.size.coerceAtLeast(1)
        val segW = maxWidth / count
        // Pill glide: the indicator's leading edge runs ahead on a stiffer
        // spring and the trailing edge follows on the glide spring, so the
        // pill stretches toward the new segment in flight and settles back
        // to one segment wide when it lands.
        val sel = selected.coerceIn(0, count - 1)
        var prev by remember { mutableIntStateOf(sel) }
        val forward = sel >= prev
        SideEffect { prev = sel }
        val lead = spring<Dp>(dampingRatio = 0.78f, stiffness = Spring.StiffnessMedium)
        val trail = AtlasMotion.glide<Dp>()
        val left by animateDpAsState(segW * sel, if (forward) trail else lead, label = "segL")
        val right by animateDpAsState(segW * (sel + 1), if (forward) lead else trail, label = "segR")
        Box(
            Modifier
                .offset(x = left)
                .width((right - left).coerceAtLeast(0.dp))
                .fillMaxHeight()
                .shadow(4.dp, shape, ambientColor = c.shadow, spotColor = c.shadow)
                .clip(shape)
                .background(if (c.isDark) c.surfaceHighest else c.surface)
        )
        Row(Modifier.fillMaxWidth().fillMaxHeight()) {
            options.forEachIndexed { i, label ->
                val fg by animateColorAsState(if (i == selected) c.text else c.textMuted, label = "segFg")
                Box(
                    Modifier
                        .weight(1f)
                        .fillMaxHeight()
                        .clip(shape)
                        .tappable(feel = Feel.None, pressedScale = 0.95f, role = Role.Tab) {
                            if (i != selected) { haptics.select(); onSelect(i) }
                        },
                    contentAlignment = Alignment.Center,
                ) {
                    Text(label, style = MaterialTheme.typography.labelLarge, color = fg, maxLines = 1, textAlign = TextAlign.Center)
                }
            }
        }
    }
}

/**
 * A switch drawn in the app's own style, with a springy thumb and a toggle haptic.
 * Toggle squash: while held, the thumb stretches toward the side it is about to
 * travel to (right when off, left when on), then springs into place.
 */
@Composable
fun AtlasSwitch(checked: Boolean, onCheckedChange: (Boolean) -> Unit, enabled: Boolean = true) {
    val c = Atlas.colors
    val haptics = rememberHaptics()
    val source = remember { MutableInteractionSource() }
    val pressed by source.collectIsPressedAsState()
    val track by animateColorAsState(if (checked) c.accent else c.surfaceHighest, label = "track")
    val x by animateDpAsState(if (checked) 20.dp else 0.dp, AtlasMotion.snappy(), label = "thumb")
    val thumbSize by animateDpAsState(if (checked) 22.dp else 18.dp, AtlasMotion.snappy(), label = "thumbSize")
    val stretch by animateDpAsState(if (pressed && enabled) 7.dp else 0.dp, AtlasMotion.snappy(), label = "thumbStretch")
    Box(
        modifier = Modifier
            .size(width = 48.dp, height = 28.dp)
            .clip(SquircleShape(50))
            .background(if (enabled) track else track.copy(alpha = 0.4f))
            .tappable(enabled = enabled, feel = Feel.None, pressedScale = 0.96f, role = Role.Switch, interactionSource = source) {
                haptics.toggle(!checked); onCheckedChange(!checked)
            }
            .padding(3.dp),
        contentAlignment = Alignment.CenterStart,
    ) {
        Box(
            Modifier
                .offset(x = x + (22.dp - thumbSize) / 2 - if (checked) stretch else 0.dp)
                .size(width = thumbSize + stretch, height = thumbSize)
                .shadow(2.dp, SquircleShape(50))
                .clip(SquircleShape(50))
                .background(if (checked) c.onAccent.takeIf { !c.isDark } ?: Color.White else if (c.isDark) c.textMuted else Color.White)
        )
    }
}

/** A text field in the app's style. */
@Composable
fun AtlasField(
    value: String,
    onValueChange: (String) -> Unit,
    modifier: Modifier = Modifier,
    label: String? = null,
    placeholder: String? = null,
    leading: ImageVector? = null,
    trailing: (@Composable () -> Unit)? = null,
    singleLine: Boolean = true,
    minLines: Int = 1,
    maxLines: Int = if (singleLine) 1 else Int.MAX_VALUE,
    enabled: Boolean = true,
    isError: Boolean = false,
    supportingText: String? = null,
    keyboardOptions: KeyboardOptions = KeyboardOptions.Default,
    keyboardActions: KeyboardActions = KeyboardActions.Default,
    visualTransformation: VisualTransformation = VisualTransformation.None,
) {
    val c = Atlas.colors
    // A leading icon lights up in the accent and pops slightly while the
    // field has focus (the search-expand cue, shared by every field).
    val source = remember { MutableInteractionSource() }
    val focused by source.collectIsFocusedAsState()
    val iconTint by animateColorAsState(if (focused) c.accent else c.textMuted, label = "fieldIcon")
    val iconScale by animateFloatAsState(if (focused) 1.12f else 1f, AtlasMotion.snappy(), label = "fieldIconScale")
    Column(modifier) {
        if (label != null) {
            Text(label, style = MaterialTheme.typography.labelMedium, color = c.textMuted, modifier = Modifier.padding(start = 4.dp, bottom = 6.dp))
        }
        OutlinedTextField(
            value = value,
            onValueChange = onValueChange,
            modifier = Modifier.fillMaxWidth(),
            placeholder = placeholder?.let { { Text(it, color = c.textFaint) } },
            leadingIcon = leading?.let {
                { Icon(it, null, tint = iconTint, modifier = Modifier.size(20.dp).graphicsLayer { scaleX = iconScale; scaleY = iconScale }) }
            },
            interactionSource = source,
            trailingIcon = trailing,
            singleLine = singleLine,
            minLines = minLines,
            maxLines = maxLines,
            enabled = enabled,
            isError = isError,
            keyboardOptions = keyboardOptions,
            keyboardActions = keyboardActions,
            visualTransformation = visualTransformation,
            textStyle = MaterialTheme.typography.bodyLarge,
            shape = SquircleShape(SquircleRadius.control),
            colors = OutlinedTextFieldDefaults.colors(
                focusedContainerColor = c.surfaceHigh,
                unfocusedContainerColor = c.surfaceHigh,
                disabledContainerColor = c.surfaceHigh.copy(alpha = 0.5f),
                errorContainerColor = c.dangerSoft,
                focusedBorderColor = c.accent,
                unfocusedBorderColor = Color.Transparent,
                disabledBorderColor = Color.Transparent,
                errorBorderColor = c.danger,
                cursorColor = c.accent,
                focusedTextColor = c.text,
                unfocusedTextColor = c.text,
            ),
        )
        if (supportingText != null) {
            Text(
                supportingText,
                style = MaterialTheme.typography.bodySmall,
                color = if (isError) c.danger else c.textMuted,
                modifier = Modifier.padding(start = 4.dp, top = 6.dp),
            )
        }
    }
}

/** A horizontal strip of chips that scrolls. */
@Composable
fun ChipRow(
    modifier: Modifier = Modifier,
    contentPadding: PaddingValues = PaddingValues(horizontal = 20.dp),
    content: @Composable RowScope.() -> Unit,
) {
    Row(
        modifier = modifier
            .fillMaxWidth()
            .horizontalScroll(rememberScrollState())
            .padding(contentPadding),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        verticalAlignment = Alignment.CenterVertically,
        content = content,
    )
}

/** Label + value used in a small info grid (point details, flight details). */
@Composable
fun InfoPair(label: String, value: String, modifier: Modifier = Modifier, mono: Boolean = false) {
    Column(modifier) {
        Text(label, style = MaterialTheme.typography.labelSmall, color = Atlas.colors.textFaint)
        Spacer(Modifier.height(3.dp))
        Text(
            value,
            style = if (mono) com.roamly.ui.theme.AtlasType.mono.copy(fontSize = MaterialTheme.typography.bodyMedium.fontSize) else MaterialTheme.typography.bodyMedium,
            fontWeight = FontWeight.Medium,
            color = Atlas.colors.text,
        )
    }
}
