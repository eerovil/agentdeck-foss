package net.agentdeck.app

import org.junit.Assert.assertEquals
import org.junit.Test

class ScreenshotOfferTest {
    private fun offer(
        id: Long = 7,
        ageSeconds: Long = 60,
        mime: String? = "image/png",
        size: Long = 1000,
        lastOffered: Long = -1,
    ) = ScreenshotOffer.shouldOffer(id, 1_000_000 - ageSeconds, 1_000_000, mime, size, lastOffered)

    @Test
    fun aRecentScreenshotIsHandedToAPageOnce() {
        assertEquals(true, offer())
        assertEquals(false, offer(lastOffered = 7))
        assertEquals(true, offer(id = 8, lastOffered = 7))
    }

    @Test
    fun anOlderScreenshotIsNotHandedOverAgainAfterANewerOneIsDeleted() {
        // A (7) handed over, then B (8); B deleted makes A the newest again.
        assertEquals(true, offer(id = 7, lastOffered = -1))
        assertEquals(true, offer(id = 8, lastOffered = 7))
        assertEquals(false, offer(id = 7, lastOffered = 8))
    }

    @Test
    fun onlyTheLastTenMinutesCount() {
        assertEquals(true, offer(ageSeconds = 600))
        assertEquals(false, offer(ageSeconds = 601))
        assertEquals(true, offer(ageSeconds = -30))
    }

    @Test
    fun onlyImageTypesTheComposerShowsAndSizesTheDeckTakes() {
        assertEquals(true, offer(mime = "image/jpeg"))
        assertEquals(false, offer(mime = "image/gif"))
        assertEquals(false, offer(mime = null))
        assertEquals(false, offer(size = 0))
        assertEquals(false, offer(size = ScreenshotOffer.MAX_BYTES + 1))
    }

    @Test
    fun theMarkLastsWhatIsLeftOfTheTenMinutes() {
        assertEquals(540L, ScreenshotOffer.secondsLeft(1_000, 1_060))
        assertEquals(600L, ScreenshotOffer.secondsLeft(1_100, 1_060))
        assertEquals(1L, ScreenshotOffer.secondsLeft(1_000, 1_600))
    }

    @Test
    fun theScriptCarriesOnlyTheFileItWasGiven() {
        assertEquals("screenshot-42.jpg", ScreenshotOffer.fileName(42, "image/jpeg"))
        assertEquals(
            "document.dispatchEvent(new CustomEvent('agentdeck-app-screenshot', {detail: {" +
                "id: 42, name: 'screenshot-42.jpg', type: 'image/jpeg', data: 'iVBORw0K+/=', seconds: 300}}))",
            ScreenshotOffer.handOverScript(42, "iVBORw0K+/=", "image/jpeg", 300),
        )
    }

    @Test(expected = IllegalArgumentException::class)
    fun aQuoteCannotReachTheScript() {
        ScreenshotOffer.handOverScript(1, "abc');alert(1);('", "image/png", 300)
    }

    @Test(expected = IllegalArgumentException::class)
    fun anotherTypeCannotReachTheScript() {
        ScreenshotOffer.handOverScript(1, "abc", "image/png');alert(1);('", 300)
    }
}
