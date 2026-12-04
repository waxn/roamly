package com.roamly.ui.journals

import com.roamly.data.api.JournalSaveRequest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test
import java.time.LocalDate

class JournalEditorStateTest {

    private val loaded = JournalEditorState(date = LocalDate.of(2026, 12, 4), loading = false, title = "kept", body = "kept")

    @Test
    fun anUntouchedEntrySendsNothing() {
        assertEquals(JournalSaveRequest(), loaded.changes())
    }

    @Test
    fun aDayThatIsLoadingOrFailedCannotBeEdited() {
        assertFalse(JournalEditorState(date = loaded.date).editable)
        assertFalse(loaded.copy(loadError = "offline").editable)
    }

    @Test
    fun aDraftIsLaidOverTheEntryAndStaysUnsaved() {
        val restored = loaded.withDraft(JournalSaveRequest(body = "typed offline"))
        assertEquals("kept", restored.title)
        assertEquals(JournalSaveRequest(body = "typed offline"), restored.changes())
    }
}
