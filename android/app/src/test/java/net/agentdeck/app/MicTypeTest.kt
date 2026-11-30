package net.agentdeck.app

import org.junit.Assert.assertEquals
import org.junit.Test

class MicTypeTest {
    @Test
    fun theMicrophoneTypeNeedsTheMicPermissionAndAVisibleNotification() {
        assertEquals(true, micTypeAllowed(recordGranted = true, notesVisible = true))
        assertEquals(false, micTypeAllowed(recordGranted = true, notesVisible = false))
        assertEquals(false, micTypeAllowed(recordGranted = false, notesVisible = true))
        assertEquals(false, micTypeAllowed(recordGranted = false, notesVisible = false))
    }
}
