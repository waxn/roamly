package com.roamly.data.prefs

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class MapLayoutTest {

    @Test
    fun storedKeysReadBack() {
        MapLayout.entries.forEach { assertEquals(it, MapLayout.from(it.key)) }
    }

    @Test
    fun missingOrUnknownIsClassic() {
        assertEquals(MapLayout.CLASSIC, MapLayout.from(null))
        assertEquals(MapLayout.CLASSIC, MapLayout.from("onehand_top"))
    }

    @Test
    fun sides() {
        assertFalse(MapLayout.CLASSIC.oneHand)
        assertTrue(MapLayout.ONE_HAND_RIGHT.oneHand && MapLayout.ONE_HAND_RIGHT.side)
        assertTrue(MapLayout.ONE_HAND_LEFT.oneHand && !MapLayout.ONE_HAND_LEFT.side)
    }
}
