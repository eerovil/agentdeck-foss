package net.agentdeck.app

/**
 * The files a picker handed back, for a file field (#5163). A picker that lets the
 * person choose several puts them all in the result's ClipData and only the first
 * in its data address; WebView's own `FileChooserParams.parseResult` reads only
 * the data address, so a pick of several attached just one. The ClipData wins when
 * it holds anything; otherwise the single data address is the pick. A cancelled
 * pick, or one with nothing in it, is null, which tells the page nothing was chosen.
 */
fun <T : Any> pickedFiles(ok: Boolean, single: T?, several: List<T?>?): List<T>? {
    if (!ok) return null
    val picked = several?.filterNotNull()?.takeIf { it.isNotEmpty() } ?: listOfNotNull(single)
    return picked.takeIf { it.isNotEmpty() }
}
