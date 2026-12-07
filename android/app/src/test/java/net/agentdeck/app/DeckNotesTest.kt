package net.agentdeck.app

import org.junit.Assert.assertEquals
import org.junit.Test

class DeckNotesTest {
    @Test
    fun aNoteShowsUnderItsTagElseItsUrlAsTheBrowserDoes() {
        assertEquals("work:1", DeckNotes.tagOf("work:1", "/chats/a"))
        assertEquals("/chats/a", DeckNotes.tagOf("", "/chats/a"))
        assertEquals("agentdeck", DeckNotes.tagOf(null, null))
    }

    @Test
    fun thePollGoesToTheDecksRootWithItsCursor() {
        assertEquals("https://deck.example/push/app/poll", DeckNotes.pollUrl("https://deck.example/", null, null))
        assertEquals(
            "http://deck.example:8080/push/app/poll?boot=b1&after=7",
            DeckNotes.pollUrl("http://deck.example:8080/some/page", "b1", 7),
        )
    }

    @Test
    fun theVoiceShortcutOpensTheDeckChatWithVoiceOn() {
        assertEquals("https://deck.example/meta?voice=on", DeckNotes.voiceDeckChatUrl("https://deck.example/"))
        assertEquals("http://deck.example:8080/meta?voice=on", DeckNotes.voiceDeckChatUrl("http://deck.example:8080/some/page"))
    }

    @Test
    fun failedPollsWaitLongerUpToAMinute() {
        assertEquals(0L, DeckNotes.backoffMs(0))
        assertEquals(2_000L, DeckNotes.backoffMs(1))
        assertEquals(4_000L, DeckNotes.backoffMs(2))
        assertEquals(60_000L, DeckNotes.backoffMs(6))
        assertEquals(60_000L, DeckNotes.backoffMs(100))
    }

    @Test
    fun aShownNoteTheDeckNoLongerHasOpenIsStale() {
        assertEquals(listOf("work:2"), DeckNotes.stale(listOf("work:1", "work:2"), listOf("work:1", "work:3")))
    }

    @Test
    fun tappingOpensTheNotesChatOnlyOnTheDeckItCameFrom() {
        val deck = "https://deck.example/"
        assertEquals("https://deck.example/chats/a", DeckNotes.openTarget(deck, "https://DECK.example", "/chats/a"))
        // From the deck before an address change: home.
        assertEquals(deck, DeckNotes.openTarget(deck, "https://old.example/", "/chats/a"))
        // A URL that leaves the deck: home.
        assertEquals(deck, DeckNotes.openTarget(deck, deck, "https://elsewhere.example/x"))
        assertEquals(deck, DeckNotes.openTarget(deck, null, "/chats/a"))
        assertEquals(deck, DeckNotes.openTarget(deck, deck, ""))
    }
}
