package com.roamly.tripblog

import com.roamly.tripblog.TripPostWorker.Answer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class TripPostOutboxTest {

    @get:Rule val tmp = TemporaryFolder()

    private fun pending(id: String, vararg files: String) = TripPostOutbox.Pending(
        blogId = 1, clientId = id, text = "hello", lat = null, lon = null, takenAt = null,
        items = files.mapIndexed { i, f -> TripPostOutbox.Item(f, "image", "$f.jpg", i) }.toMutableList(),
    )

    @Test
    fun authFailuresAreRetriedNeverDropped() {
        assertEquals(Answer.AUTH, TripPostWorker.answer(401))
        // 403 is a refusal: signing in again would not change it.
        assertEquals(Answer.REFUSED, TripPostWorker.answer(403))
        assertEquals(Answer.LATER, TripPostWorker.answer(408))
        assertEquals(Answer.LATER, TripPostWorker.answer(429))
        assertEquals(Answer.LATER, TripPostWorker.answer(500))
        assertEquals(Answer.LATER, TripPostWorker.answer(502))
        assertEquals(Answer.REFUSED, TripPostWorker.answer(400))
        assertEquals(Answer.REFUSED, TripPostWorker.answer(404))
        assertEquals(Answer.REFUSED, TripPostWorker.answer(413))
        assertEquals(Answer.OK, TripPostWorker.answer(201))
    }

    @Test
    fun failedStateSurvivesARoundTripAndRetryClearsIt() {
        val root = tmp.newFolder("outbox")
        val p = pending("a", "m0", "m1")
        p.items[1].failed = true
        p.failed = true
        p.error = "1 photo or video couldn't be uploaded."
        TripPostOutbox.save(root, p)

        val s = TripPostOutbox.summaries(root).single()
        assertTrue(s.failed)
        assertEquals(1, s.failedMedia)
        assertEquals(2, s.mediaCount)
        assertEquals("1 photo or video couldn't be uploaded.", s.error)

        assertTrue(TripPostOutbox.retry(root, "a", skipFailedMedia = false))
        val back = TripPostOutbox.all(root).single()
        assertFalse(back.failed)
        assertFalse(back.items[1].failed)
        assertFalse(back.skipFailedMedia)
    }

    @Test
    fun postingWithoutRefusedMediaKeepsThemMarked() {
        val root = tmp.newFolder("outbox")
        val p = pending("a", "m0", "m1").apply { items[0].failed = true; failed = true }
        TripPostOutbox.save(root, p)
        TripPostOutbox.retry(root, "a", skipFailedMedia = true)
        val back = TripPostOutbox.all(root).single()
        assertFalse(back.failed)
        assertTrue(back.skipFailedMedia)
        assertTrue(back.items[0].failed)
    }

    @Test
    fun anUnreadableManifestIsReportedNotHidden() {
        val root = tmp.newFolder("outbox")
        TripPostOutbox.save(root, pending("good"))
        File(root, "broken").apply { mkdirs() }.resolve("post.json").writeText("{not json")
        // A folder whose manifest names another post is just as unusable.
        File(root, "other").apply { mkdirs() }.resolve("post.json").writeText("""{"clientId":"elsewhere","items":[]}""")

        assertEquals(listOf("good"), TripPostOutbox.all(root).map { it.clientId })
        val sums = TripPostOutbox.summaries(root)
        assertEquals(3, sums.size)
        assertTrue(sums.first { it.clientId == "broken" }.unreadable)
        assertTrue(sums.first { it.clientId == "broken" }.failed)
        assertTrue(sums.first { it.clientId == "other" }.unreadable)
        assertFalse(TripPostOutbox.retry(root, "broken", skipFailedMedia = false))
    }

    @Test
    fun manifestsFromBeforeTheFailedFlagReadAsNotFailed() {
        val root = tmp.newFolder("outbox")
        File(root, "old").apply { mkdirs() }.resolve("post.json").writeText(
            """{"blogId":3,"clientId":"old","text":"t","items":[{"file":"m0.jpg","kind":"image","name":"a.jpg","order":0}]}"""
        )
        val p = TripPostOutbox.all(root).single()
        assertFalse(p.failed)
        assertFalse(p.skipFailedMedia)
        assertFalse(p.items.single().failed)
    }

    @Test
    fun aPostIsQueuedWithAllItsMediaOrNotAtAll() {
        val root = tmp.newFolder("outbox")
        val ok = TripPostOutbox.write(root, "a", 1, "t", null, null, null,
            listOf(Triple("x", "image", "x.jpg"), Triple("y", "video", "y.mp4"))) { "bytes-$it".byteInputStream() }
        assertEquals(2, ok.items.size)
        assertEquals("bytes-y", File(File(root, "a"), ok.items[1].file).readText())

        // One file can't be opened, another throws mid-read: nothing is queued.
        val e = runCatching {
            TripPostOutbox.write(root, "b", 1, "t", null, null, null,
                listOf(Triple("x", "image", "x.jpg"), Triple("gone", "image", "g.jpg"), Triple("bad", "image", "b.jpg"))) {
                when (it) {
                    "gone" -> null
                    "bad" -> object : java.io.InputStream() { override fun read(): Int = throw java.io.IOException("boom") }
                    else -> "ok".byteInputStream()
                }
            }
        }.exceptionOrNull()
        assertTrue(e is TripPostOutbox.UnreadableMedia)
        assertEquals(2, (e as TripPostOutbox.UnreadableMedia).count)
        assertFalse(File(root, "b").exists())
        assertEquals(listOf("a"), TripPostOutbox.summaries(root).map { it.clientId })
    }
}
