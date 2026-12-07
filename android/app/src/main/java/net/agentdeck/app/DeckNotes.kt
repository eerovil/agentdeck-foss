package net.agentdeck.app

import android.content.Context
import java.net.URI
import java.net.URLEncoder

/**
 * The deck's notifications in the app (#4900): the parts that need no Android, kept
 * apart so they can be tested. [NotePoller] does the asking and the showing.
 */
object DeckNotes {
    const val PREFS = "deck"
    const val KEY_URL = "url"

    /** The deck's address: the one saved with Change address, else the built-in one. */
    fun deckUrl(context: Context): String =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(KEY_URL, null)
            ?: BuildConfig.DECK_URL

    /**
     * The deck chat with voice mode turned on as it opens (#4978): the "Deck chat 🎙"
     * shortcut's and Quick Settings tile's page. `/meta` sends on to the deck chat
     * with the flag, which voice_mode.js reads and drops from the address.
     */
    fun voiceDeckChatUrl(deck: String): String = URI(deck).resolve("/meta?voice=on").toString()

    /** The tag a note shows under, as the deck's service worker picks it. */
    fun tagOf(tag: String?, url: String?): String = when {
        !tag.isNullOrEmpty() -> tag
        !url.isNullOrEmpty() -> url
        else -> "agentdeck"
    }

    /** The poll's address on [deck]: the notes after [after] of the deck run [boot]. */
    fun pollUrl(deck: String, boot: String?, after: Long?): String {
        val query = buildList {
            if (boot != null) add("boot=" + URLEncoder.encode(boot, "UTF-8"))
            if (after != null) add("after=$after")
        }.joinToString("&")
        val path = "/push/app/poll" + if (query.isEmpty()) "" else "?$query"
        return URI(deck).resolve(path).toString()
    }

    /** How long to wait after [failures] failed polls in a row: 2 s, doubling to 60 s. */
    fun backoffMs(failures: Int): Long =
        if (failures <= 0) 0L else minOf(60_000L, 2_000L shl minOf(failures - 1, 5))

    /** The shown notes the deck no longer has open: they were cleared while we did not hear. */
    fun stale(shown: Collection<String>, open: Collection<String>): List<String> =
        shown.filter { it !in open }

    /**
     * Where tapping a note goes: its URL on the deck it came from, when that is still the
     * app's deck; else the deck's home page.
     */
    fun openTarget(deck: String, noteDeck: String?, url: String?): String {
        if (noteDeck == null || url.isNullOrEmpty() || origin(noteDeck) != origin(deck)) return deck
        return try {
            val target = URI(deck).resolve(url)
            if (origin(target.toString()) == origin(deck)) target.toString() else deck
        } catch (e: IllegalArgumentException) {
            deck
        }
    }

    private fun origin(url: String): Triple<String, String, Int>? = try {
        val uri = URI(url)
        val scheme = uri.scheme?.lowercase()
        val host = uri.host?.lowercase()
        if (scheme == null || host == null) {
            null
        } else {
            Triple(scheme, host, if (uri.port != -1) uri.port else if (scheme == "https") 443 else 80)
        }
    } catch (e: Exception) {
        null
    }
}
