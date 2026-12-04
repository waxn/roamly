package com.roamly.data.cache

import com.roamly.data.api.JournalSaveRequest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class JournalDraftsTest {

    @Test
    fun newerEditsWinAndUntouchedFieldsSurvive() {
        val merged = JournalSaveRequest(title = "a", body = "old").mergedWith(JournalSaveRequest(body = "new"))
        assertEquals(JournalSaveRequest(title = "a", body = "new"), merged)
    }

    @Test
    fun confirmingASaveKeepsWhatWasTypedSince() {
        val draft = JournalSaveRequest(title = "a", body = "longer")
        assertEquals(JournalSaveRequest(body = "longer"), draft.without(JournalSaveRequest(title = "a", body = "long")))
        assertNull(draft.without(draft))
    }
}
