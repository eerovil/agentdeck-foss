package net.agentdeck.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.util.Log
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/**
 * Shows the deck's notifications while the app is open (#4900). The page's WebView has no
 * web push, so one thread asks the deck for them: `GET /push/app/poll`, which the deck
 * holds until there is a note or 50 s pass. Asking for what comes after a note tells the
 * deck the app has it; a note the app does not take in 20 s goes to the phone's browser
 * instead, so the phone shows it once either way.
 *
 * It asks only while Android lets it show a notification: with notifications off for the
 * app, or the "Needs you" channel off, the deck hears nothing and the browser gets every
 * note. Each answer names the notes the deck still has open, and any other shown here is
 * cancelled. All the thread's state is its own; [stop] and [addressChanged] are called
 * from the main thread.
 */
class NotePoller(private val context: Context, private val inFront: () -> Boolean) {

    private val lock = Object()
    @Volatile private var running = false
    @Volatile private var generation = 0
    @Volatile private var connection: HttpURLConnection? = null
    private var thread: Thread? = null
    private val manager = context.getSystemService(NotificationManager::class.java)

    fun start() {
        if (running) return
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, context.getString(R.string.needs_channel_name), NotificationManager.IMPORTANCE_DEFAULT),
        )
        running = true
        Log.i(TAG, "asking the deck for notifications")
        thread = Thread({
            try {
                loop()
            } catch (e: Throwable) {
                Log.e(TAG, "notification poll stopped", e)
            }
            Log.i(TAG, "stopped asking the deck for notifications")
        }, "deck-notes").apply {
            isDaemon = true
            start()
        }
    }

    /** The app closed: stop asking and take its notes off the tray; the browser takes over. */
    fun stop() {
        synchronized(lock) { running = false }
        wake()
        thread = null
        cancelAll()
    }

    /** The deck's address changed: drop the old deck's poll and notes and start over. */
    fun addressChanged() {
        synchronized(lock) { generation += 1 }
        wake()
    }

    private fun wake() {
        connection?.disconnect()
        synchronized(lock) { lock.notifyAll() }
    }

    /** Wait [ms], or less when the app closes or the address changes. */
    private fun pause(ms: Long, seen: Int) {
        if (ms <= 0) return
        synchronized(lock) { if (running && seen == generation) lock.wait(ms) }
    }

    private fun canShow(): Boolean {
        if (!manager.areNotificationsEnabled()) return false
        val channel = manager.getNotificationChannel(CHANNEL) ?: return true
        return channel.importance != NotificationManager.IMPORTANCE_NONE
    }

    private fun loop() {
        var deck = DeckNotes.deckUrl(context)
        var seen = generation
        var boot: String? = null
        var after: Long? = null
        var failures = 0
        while (running) {
            val now = DeckNotes.deckUrl(context)
            if (now != deck || seen != generation) {
                cancelAll()
                deck = now
                seen = generation
                boot = null
                after = null
                failures = 0
            }
            if (!canShow()) {
                pause(CANNOT_SHOW_MS, seen)
                continue
            }
            try {
                Log.d(TAG, "poll after=$after")
                val answer = get(DeckNotes.pollUrl(deck, boot, after))
                if (answer == null) {
                    // An older deck with no such route.
                    pause(NO_ROUTE_MS, seen)
                    continue
                }
                if (!running || seen != generation) continue
                if (!handle(answer, deck)) {
                    // Notifications went off during the poll: leave its notes unacknowledged,
                    // so the deck gives them to the phone's browser when the wait ends.
                    pause(CANNOT_SHOW_MS, seen)
                    continue
                }
                boot = answer.getString("boot")
                after = answer.getLong("cursor")
                failures = 0
            } catch (e: Exception) {
                if (!running) break
                failures += 1
                Log.i(TAG, "deck poll failed: ${e.javaClass.simpleName}")
                pause(DeckNotes.backoffMs(failures), seen)
            }
        }
    }

    /**
     * The answer's JSON, or null when the deck has no poll for the app (404). Any other
     * failure, a 503 from a deck that is restarting or has push off among them, throws and
     * is tried again soon.
     */
    private fun get(url: String): JSONObject? {
        val conn = URL(url).openConnection() as HttpURLConnection
        connection = conn
        try {
            conn.connectTimeout = CONNECT_MS
            conn.readTimeout = READ_MS
            conn.setRequestProperty("Accept", "application/json")
            val code = conn.responseCode
            if (code == 404) return null
            if (code != 200) throw IOException("HTTP $code")
            return JSONObject(conn.inputStream.bufferedReader().use { it.readText() })
        } finally {
            connection = null
            conn.disconnect()
        }
    }

    /** Show the answer's notes; false, with nothing shown, when Android would not show them. */
    private fun handle(answer: JSONObject, deck: String): Boolean {
        val entries = answer.optJSONArray("entries")
        if (entries != null) {
            val notes = (0 until entries.length()).any { !entries.getJSONObject(it).has("clear") }
            if (notes && !inFront() && !canShow()) return false
            for (i in 0 until entries.length()) {
                val entry = entries.getJSONObject(i)
                val clear = entry.optJSONArray("clear")
                if (clear != null) {
                    for (j in 0 until clear.length()) cancel(clear.getString(j))
                } else if (!inFront()) {
                    // As the browser does: nothing while the deck is on screen.
                    show(entry, deck)
                }
            }
        }
        val open = answer.optJSONArray("open") ?: return true
        val tags = (0 until open.length()).map { open.getString(it) }
        DeckNotes.stale(shownTags(), tags).forEach(::cancel)
        return true
    }

    private fun show(entry: JSONObject, deck: String) {
        if (!running) return
        val url = entry.optString("url", "/")
        val tag = DeckNotes.tagOf(entry.optString("tag", ""), url)
        val open = PendingIntent.getActivity(
            context, tag.hashCode(),
            Intent(context, MainActivity::class.java).setAction(MainActivity.ACTION_OPEN_NOTE)
                .putExtra(MainActivity.EXTRA_URL, url)
                .putExtra(MainActivity.EXTRA_DECK, deck)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val note = Notification.Builder(context, CHANNEL)
            .setSmallIcon(R.drawable.ic_note)
            .setContentTitle(entry.optString("title", context.getString(R.string.app_name)))
            .setContentText(entry.optString("body", ""))
            .setStyle(Notification.BigTextStyle().bigText(entry.optString("body", "")))
            .setContentIntent(open)
            .setAutoCancel(true)
            // As the web app: a newer note under the same tag replaces it without a sound.
            .setOnlyAlertOnce(true)
            .build()
        try {
            manager.notify(PREFIX + tag, NOTE_ID, note)
        } catch (e: SecurityException) {
            Log.w(TAG, "notification refused", e)
        }
    }

    private fun shownTags(): List<String> = manager.activeNotifications
        .filter { it.id == NOTE_ID && it.tag?.startsWith(PREFIX) == true }
        .map { it.tag.removePrefix(PREFIX) }

    private fun cancel(tag: String) = manager.cancel(PREFIX + tag, NOTE_ID)

    private fun cancelAll() = shownTags().forEach(::cancel)

    companion object {
        private const val TAG = "AgentDeckNotes"
        private const val CHANNEL = "needs_you"
        private const val NOTE_ID = 2
        private const val PREFIX = "deck:"
        private const val CONNECT_MS = 15_000
        private const val READ_MS = 70_000
        private const val CANNOT_SHOW_MS = 30_000L
        private const val NO_ROUTE_MS = 600_000L
    }
}
