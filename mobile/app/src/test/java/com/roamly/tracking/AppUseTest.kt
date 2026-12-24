package com.roamly.tracking

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class AppUseTest {
    private fun e(t: Long, type: Int, pkg: String = "", cls: String = "Main") = UseEvent(t, type, pkg, cls)
    private fun run(vararg ev: UseEvent, start: UseState = UseState(), from: Long = 0, to: Long = 100) =
        AppUse.tally(ev.toList(), start, from, to)
    private fun UseTally.screen(pkg: String) = apps[pkg]?.screenMs ?: 0L
    private fun UseTally.service(pkg: String) = apps[pkg]?.serviceMs ?: 0L

    @Test fun oneSession() {
        val r = run(e(10, AppUse.RESUMED, "a"), e(40, AppUse.PAUSED, "a"), e(41, AppUse.STOPPED, "a"))
        assertEquals(30, r.screen("a"))
        assertEquals(UseState(), r.end)
    }

    @Test fun movingWithinAnAppIsOneAppCountedOnce() {
        // The new screen resumes before the old one's STOPPED, and both can be resumed at once.
        val r = run(
            e(0, AppUse.RESUMED, "a", "List"), e(20, AppUse.RESUMED, "a", "Detail"), e(22, AppUse.PAUSED, "a", "List"),
            e(30, AppUse.STOPPED, "a", "List"), e(60, AppUse.PAUSED, "a", "Detail"),
        )
        assertEquals(60, r.screen("a"))
    }

    @Test fun aLateStopDoesNotCloseANewScreenOfTheSameClass() {
        val r = run(
            e(0, AppUse.RESUMED, "a"), e(20, AppUse.PAUSED, "a"), e(20, AppUse.RESUMED, "a"),
            e(25, AppUse.STOPPED, "a"), e(80, AppUse.PAUSED, "a"),
        )
        assertEquals(80, r.screen("a"))
    }

    @Test fun aStopWithoutAPauseStillEndsIt() {
        assertEquals(30, run(e(0, AppUse.RESUMED, "a"), e(30, AppUse.STOPPED, "a")).screen("a"))
    }

    @Test fun aSessionAcrossTwoSnapshotsAddsUpExactly() {
        val ev = listOf(e(50, AppUse.RESUMED, "a"), e(130, AppUse.PAUSED, "a"))
        val first = AppUse.tally(ev, UseState(), 0, 100)
        val second = AppUse.tally(ev, first.end, 100, 200)
        assertEquals(50, first.screen("a"))
        assertEquals(30, second.screen("a"))
    }

    @Test fun anySplitGivesTheSameTotals() {
        val ev = listOf(
            e(3, AppUse.SERVICE_START, "music", "Player"), e(5, AppUse.RESUMED, "a"), e(20, AppUse.RESUMED, "b"),
            e(20, AppUse.PAUSED, "a"), e(24, AppUse.STOPPED, "a"), e(40, AppUse.SCREEN_OFF), e(41, AppUse.PAUSED, "b"),
            e(42, AppUse.STOPPED, "b"), e(60, AppUse.SCREEN_ON), e(61, AppUse.RESUMED, "b"), e(77, AppUse.PAUSED, "b"),
            e(90, AppUse.SERVICE_STOP, "music", "Player"),
        )
        val whole = AppUse.tally(ev, UseState(), 0, 100)
        assertEquals(15, whole.screen("a"))
        assertEquals(36, whole.screen("b"))
        assertEquals(87, whole.service("music"))
        for (cut in 1L..99L) {
            val one = AppUse.tally(ev, UseState(), 0, cut)
            val two = AppUse.tally(ev, one.end, cut, 100)
            for (p in listOf("a", "b", "music")) {
                assertEquals("$p cut at $cut", whole.screen(p), one.screen(p) + two.screen(p))
                assertEquals("$p cut at $cut", whole.service(p), one.service(p) + two.service(p))
            }
        }
    }

    @Test fun screenOffStopsTheClockEvenWithoutAPause() {
        val r = run(e(0, AppUse.RESUMED, "a"), e(30, AppUse.SCREEN_OFF), e(70, AppUse.SCREEN_ON), e(80, AppUse.PAUSED, "a"))
        assertEquals(40, r.screen("a"))
    }

    @Test fun servicesKeepCountingWithTheScreenOff() {
        val r = run(e(10, AppUse.SERVICE_START, "music"), e(20, AppUse.SCREEN_OFF))
        assertEquals(90, r.service("music"))
        assertEquals(setOf("music/Main"), r.end.services)
    }

    @Test fun aServiceAlreadyRunningAtTheStartCountsFromThen() {
        val ev = listOf(e(10, AppUse.SERVICE_START, "vpn"), e(20, AppUse.RESUMED, "a"), e(30, AppUse.PAUSED, "a"))
        val open = AppUse.tally(ev, UseState(), 0, 100).end        // the look back when recording starts
        val r = AppUse.tally(emptyList(), open, 100, 200)
        assertEquals(mapOf("vpn" to AppTime(0, 100)), r.apps)
    }

    @Test fun sharedIdsGoToPlayServicesOrNobody() {
        assertEquals("a", AppUse.ownerOf(listOf("a")))
        assertEquals("com.google.android.gms", AppUse.ownerOf(listOf("com.google.android.gsf", "com.google.android.gms")))
        assertNull(AppUse.ownerOf(listOf("a", "b")))
        assertNull(AppUse.ownerOf(emptyList()))
    }

    @Test fun twoAppsSideBySideBothCount() {
        val r = run(e(0, AppUse.RESUMED, "a"), e(10, AppUse.RESUMED, "b"), e(50, AppUse.PAUSED, "a"), e(60, AppUse.PAUSED, "b"))
        assertEquals(50, r.screen("a"))
        assertEquals(50, r.screen("b"))
    }

    @Test fun nothingRunsWhileThePhoneIsOff() {
        val r = run(
            e(0, AppUse.RESUMED, "a"), e(0, AppUse.SERVICE_START, "music"),
            e(20, AppUse.SHUTDOWN), e(80, AppUse.STARTUP), e(90, AppUse.RESUMED, "a"),
        )
        assertEquals(30, r.screen("a"))
        assertEquals(20, r.service("music"))
    }

    @Test fun eventsOutsideTheStretchAreIgnored() {
        assertEquals(emptyMap<String, AppTime>(), run(e(-5, AppUse.RESUMED, "a"), e(100, AppUse.RESUMED, "b")).apps)
    }

    @Test fun aClockSetByHandIsNoticed() {
        val h = 3_600_000L
        assertEquals(true, AppUse.clockMoved(0, 3 * h, sameBoot = true))
        assertEquals(true, AppUse.clockMoved(0, -3 * h, sameBoot = true))
        assertEquals("a small correction", false, AppUse.clockMoved(0, 5_000, sameBoot = true))
        assertEquals("a restart changes it anyway", false, AppUse.clockMoved(0, 3 * h, sameBoot = false))
    }

    @Test fun dataIsReadInFinishedBlocksOnly() {
        val h = 3_600_000L
        val now = 1_000 * h + 40 * 60_000L          // 1000 h is a block boundary
        assertEquals(996 * h..1000 * h, AppUse.netSpan(996 * h, now))
        assertNull(AppUse.netSpan(1000 * h, now))
        assertNull("the block that just ended is not settled", AppUse.netSpan(998 * h, 1000 * h + 60_000L))
        assertEquals("bounded", 928 * h, AppUse.netSpan(0, now)!!.first)
        assertEquals(1002 * h, AppUse.nextBlock(now))
        assertEquals(1000 * h, AppUse.nextBlock(1000 * h))
    }
}
