package com.roamly.data.intro

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class IntroStoreTest {

    private fun ring(vararg p: Pair<Double, Double>) = p.map { listOf(it.first, it.second) }

    private fun xs(a: FloatArray) = a.filterIndexed { i, _ -> i % 2 == 0 }
    private fun ys(a: FloatArray) = a.filterIndexed { i, _ -> i % 2 == 1 }

    @Test
    fun projectCentresAndScalesTheLongerSideToOne() {
        // A 2° × 1° box on the equator: wider than tall.
        val out = IntroStore.project(ring(10.0 to 0.0, 12.0 to 0.0, 12.0 to 1.0, 10.0 to 1.0))
        assertNotNull(out)
        out!!
        assertEquals(-0.5f, xs(out).min(), 1e-3f)
        assertEquals(0.5f, xs(out).max(), 1e-3f)
        assertEquals(0.5f, ys(out).max() - ys(out).min(), 1e-3f)
        assertEquals(0f, (ys(out).max() + ys(out).min()) / 2, 1e-3f)
    }

    @Test
    fun projectFlipsNorthToTheTopOfTheScreen() {
        val out = IntroStore.project(ring(0.0 to 0.0, 1.0 to 0.0, 0.5 to 1.0))!!
        // The northern tip (third point) is drawn above (smaller y than) the southern edge.
        assertTrue(out[5] < out[1])
    }

    @Test
    fun projectSqueezesLongitudeAtHighLatitude() {
        // 2° of longitude at 60°N is about 1° wide, the same as 1° of latitude.
        val out = IntroStore.project(ring(0.0 to 59.5, 2.0 to 59.5, 2.0 to 60.5, 0.0 to 60.5))!!
        val w = xs(out).max() - xs(out).min()
        val h = ys(out).max() - ys(out).min()
        assertEquals(1f, w / h, 0.05f)
    }

    @Test
    fun projectUnwrapsARingAcrossTheAntimeridian() {
        // A small box straddling 180°: drawn 2° wide, not 358°.
        val out = IntroStore.project(ring(179.0 to 0.0, -179.0 to 0.0, -179.0 to 2.0, 179.0 to 2.0))!!
        val w = xs(out).max() - xs(out).min()
        val h = ys(out).max() - ys(out).min()
        assertEquals(1f, w / h, 0.05f)
    }

    @Test
    fun projectRefusesWhatCannotBeDrawn() {
        assertNull(IntroStore.project(ring(0.0 to 0.0, 1.0 to 1.0)))
        assertNull(IntroStore.project(ring(1.0 to 1.0, 1.0 to 1.0, 1.0 to 1.0)))
    }
}
