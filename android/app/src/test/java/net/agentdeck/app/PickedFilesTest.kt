package net.agentdeck.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class PickedFilesTest {
    @Test
    fun aPickOfSeveralHandsBackEveryFileNotJustTheFirst() {
        assertEquals(
            listOf("photo.jpg", "notes.pdf", "log.txt"),
            pickedFiles(true, "photo.jpg", listOf("photo.jpg", "notes.pdf", "log.txt")),
        )
    }

    @Test
    fun aSinglePickWithoutClipDataStillHandsBackItsFile() {
        assertEquals(listOf("photo.jpg"), pickedFiles(true, "photo.jpg", null))
        assertEquals(listOf("photo.jpg"), pickedFiles(true, "photo.jpg", emptyList()))
    }

    @Test
    fun missingItemsAreSkipped() {
        assertEquals(listOf("a", "b"), pickedFiles(true, null, listOf("a", null, "b")))
    }

    @Test
    fun aCancelledOrEmptyPickIsNothing() {
        assertNull(pickedFiles(false, "photo.jpg", listOf("photo.jpg")))
        assertNull(pickedFiles(true, null, null))
        assertNull(pickedFiles(true, null, listOf(null)))
    }
}
