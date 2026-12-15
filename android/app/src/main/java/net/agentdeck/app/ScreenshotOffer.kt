package net.agentdeck.app

/**
 * The rules for handing the phone's newest screenshot to the page (#4875, #4896),
 * kept free of Android types so they run as plain unit tests.
 *
 * The app finds the screenshot and gives the page the file with [handOverScript],
 * a DOM event the page's 📋 button listens for. The page shows 📋 marked, and one
 * tap adds the file to that composer's attach field, as a copied image does. The
 * page has no bridge back to the app: it remembers on its own which screenshot it
 * already used.
 */
object ScreenshotOffer {
    /** A screenshot taken this long ago or less is handed over. */
    const val RECENT_SECONDS = 10 * 60L

    /** A bigger file is not handed over: it goes into the page as base64 text in a script. */
    const val MAX_BYTES = 10L * 1024 * 1024

    /** The screenshot types the composer shows as an image. */
    private val types = mapOf("image/png" to "png", "image/jpeg" to "jpg", "image/webp" to "webp")

    /**
     * Hand the screenshot over when it is recent, a type the composer shows, not
     * too big, and newer than the one this page already has. MediaStore's ids only
     * grow, so an id is a screenshot's age order. A screenshot dated a little in
     * the future (a clock change) still counts as recent.
     */
    fun shouldOffer(
        id: Long,
        addedSeconds: Long,
        nowSeconds: Long,
        mime: String?,
        size: Long,
        lastOfferedId: Long,
    ): Boolean =
        id > lastOfferedId &&
            nowSeconds - addedSeconds <= RECENT_SECONDS &&
            types.containsKey(mime) &&
            size in 1..MAX_BYTES

    /** The file name the chat sees: made here, never taken from the phone. */
    fun fileName(id: Long, mime: String): String = "screenshot-$id.${types[mime] ?: "png"}"

    /** Seconds the page keeps 📋 marked: what is left of the ten minutes, at least one. */
    fun secondsLeft(addedSeconds: Long, nowSeconds: Long): Long =
        maxOf(1L, RECENT_SECONDS - maxOf(0L, nowSeconds - addedSeconds))

    /**
     * Script that gives the page the screenshot as the DOM event
     * `agentdeck-app-screenshot`, `{id, name, type, data, seconds}`: the file in base64 in
     * `data`, and how many seconds 📋 stays marked in `seconds`. base.html turns it
     * into a file and keeps it for 📋; a page without that listener ignores it.
     *
     * Only base64 text, a type from [types], a name from [fileName] and numbers go
     * into the script, so nothing can break out of its strings.
     */
    fun handOverScript(id: Long, base64: String, mime: String, seconds: Long): String {
        require(types.containsKey(mime)) { "not a screenshot type: $mime" }
        require(base64.all { it.isLetterOrDigit() || it == '+' || it == '/' || it == '=' }) { "not base64" }
        return "document.dispatchEvent(new CustomEvent('agentdeck-app-screenshot', {detail: {" +
            "id: $id, name: '${fileName(id, mime)}', type: '$mime', data: '$base64', seconds: $seconds}}))"
    }
}
