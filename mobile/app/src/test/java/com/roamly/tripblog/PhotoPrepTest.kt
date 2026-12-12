package com.roamly.tripblog

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class PhotoPrepTest {

    @Test
    fun sampleSizeKeepsTheLongEdgeAtLeastTheTarget() {
        assertEquals(1, PhotoPrep.sampleSize(2048, 1536))
        assertEquals(1, PhotoPrep.sampleSize(4000, 3000))   // 2000 would be under 2048
        assertEquals(2, PhotoPrep.sampleSize(4096, 3072))
        assertEquals(2, PhotoPrep.sampleSize(8160, 6120))   // 4080
        assertEquals(4, PhotoPrep.sampleSize(16320, 12240)) // 200 MP: 4080
        assertEquals(2, PhotoPrep.sampleSize(3000, 8160))   // portrait
        assertEquals(1, PhotoPrep.sampleSize(800, 600))
    }

    @Test
    fun targetCapsTheLongEdgeAndKeepsTheAspect() {
        assertEquals(2048 to 1536, PhotoPrep.target(4080, 3060))
        assertEquals(1536 to 2048, PhotoPrep.target(3060, 4080))
        assertEquals(800 to 600, PhotoPrep.target(800, 600))
        assertEquals(2048 to 1, PhotoPrep.target(100_000, 10))
    }

    @Test
    fun smallPhotosGoUpAsTheyAre() {
        assertFalse(PhotoPrep.needsShrink(2048, 1536, 900_000))
        assertTrue(PhotoPrep.needsShrink(2049, 1536, 900_000))
        // Within the size but heavy (a high-quality export): still worth re-encoding.
        assertTrue(PhotoPrep.needsShrink(2000, 1500, 4_000_000))
    }
}
