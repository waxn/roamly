package com.roamly.data.prefs

/**
 * Where the main map's controls sit. [CLASSIC] is the layout with search,
 * refresh, preferences and the range across the top. The one-hand layouts move
 * every control to the bottom and along one edge, in reach of a thumb.
 *
 * Today Settings offers it as the beta "One-handed map" switch, which picks
 * [ONE_HAND_RIGHT]. [ONE_HAND_LEFT] is the mirror, ready for a later
 * "Onehand mode" with a left / right choice: the map already lays itself out
 * from [side].
 */
enum class MapLayout(val key: String) {
    CLASSIC("classic"),
    ONE_HAND_RIGHT("onehand_right"),
    ONE_HAND_LEFT("onehand_left");

    val oneHand: Boolean get() = this != CLASSIC

    /** The edge the thumb rail sits on: true for the right. */
    val side: Boolean get() = this != ONE_HAND_LEFT

    companion object {
        /** An unknown or missing value (a newer build's layout, say) reads as [CLASSIC]. */
        fun from(key: String?): MapLayout = entries.firstOrNull { it.key == key } ?: CLASSIC
    }
}
