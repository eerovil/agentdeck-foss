package net.agentdeck.app

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.KeyEvent

/**
 * An AirPods press as voice mode's wake (#5003).
 *
 * The page asks for presses whenever voice mode is on. [AirPodsPress] then holds a
 * media session that claims to play, so Android sends the headset's media keys
 * (play/pause, next, previous) to it, and hands each press on once. The session is live only while the page wants presses **and** the
 * media output Android plays to is earbuds: a car or a speaker connected beside them
 * keeps its own play/pause, and AirPods leaving turn the session off at once. Android
 * does not say which device sent a key, so a key that arrives while the route is no
 * longer earbuds is dropped rather than passed on. While the microphone is open, no
 * media key comes at all; a press is then a short drop of the call link ([CallLinkDrop]).
 */

/** Earbud names: the same idea the page uses to pick the AirPods microphone over a car's (#4249). */
private val EARBUDS = Regex("airpods|buds|pods", RegexOption.IGNORE_CASE)

private val BLUETOOTH_OUTPUTS: Set<Int> = setOf(
    AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
    AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
    AudioDeviceInfo.TYPE_BLE_HEADSET,
)

/** An output that is earbuds: Bluetooth, named as such. */
fun isEarbuds(type: Int, name: CharSequence?): Boolean =
    type in BLUETOOTH_OUTPUTS && name != null && EARBUDS.containsMatchIn(name)

/**
 * Whether media plays to earbuds only. [outputs] is where Android routes media now
 * (Android 13+), or before it every connected headphone output (cars and wired
 * headsets included), which then must all be earbuds.
 */
fun earbudsPlay(outputs: List<Pair<Int, CharSequence?>>): Boolean =
    outputs.isNotEmpty() && outputs.all { (type, name) -> isEarbuds(type, name) }

/**
 * One press: a play/pause, next, previous or headset key going down, not its repeats
 * or release. Earbuds send whichever their owner set for the press: the owner's AirPods
 * send next track, measured on the phone (#5003), and each means "listen to me".
 */
fun isPress(keyCode: Int, action: Int, repeatCount: Int): Boolean =
    action == KeyEvent.ACTION_DOWN && repeatCount == 0 && keyCode in PRESS_KEYS

private val PRESS_KEYS: Set<Int> = setOf(
    KeyEvent.KEYCODE_HEADSETHOOK,
    KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE,
    KeyEvent.KEYCODE_MEDIA_PLAY,
    KeyEvent.KEYCODE_MEDIA_PAUSE,
    KeyEvent.KEYCODE_MEDIA_NEXT,
    KeyEvent.KEYCODE_MEDIA_PREVIOUS,
)

/**
 * What happened to presses, for the deck's voice log (#5003): whether Android handed a
 * key over at all, our route check dropped it, or no page took it. Each record has a
 * number; [take] hands over the ones not handed over yet, once, so a record reaches
 * the log at most once. The newest [keep] are kept; logcat has them all.
 */
class PressLog(private val keep: Int = 50) {
    data class Record(val n: Int, val atMs: Long, val what: String, val audio: String, val route: String)

    private val records = ArrayDeque<Record>()
    private var handed = 0
    var last = 0
        private set

    fun add(atMs: Long, what: String, audio: String, route: String): Record {
        last += 1
        val record = Record(last, atMs, what, audio, route)
        records.addLast(record)
        while (records.size > keep) records.removeFirst()
        return record
    }

    /** The records not handed over yet, oldest first. */
    fun take(): List<Record> {
        val fresh = records.filter { it.n > handed }
        handed = last
        return fresh
    }
}

/**
 * A press while the microphone is open (#5003). The earbuds are then on a call link
 * (SCO), and a double press sends "hang up" (AT+CHUP), measured on the owner's phone:
 * Android closes the call link and, as the page still holds the microphone, opens it
 * again 0.6-0.8 s later (the app hears of it 0.45 s apart). So a drop of the call link
 * that comes back within [windowMs] is a press when it is [ours] at both ends: the
 * phone in call mode and every Bluetooth media output (A2DP, BLE headset) earbuds
 * ([CallLinkOwner]).
 * The page takes it only while its own microphone is open. Which device holds the
 * call link (SCO) is not checked: without the Bluetooth permission Android gives the
 * app no address for it, so a car on hands-free only, beside earbuds playing media, is
 * not told apart (accepted by the owner). A drop that stays down is the page closing the microphone or the earbuds leaving. Whether this app records
 * is no guide: Android reports its recording stopped on every drop, press or not.
 */
class CallLinkDrop(private val windowMs: Long = 2500) {
    private var downAt: Long? = null

    /** The call link went down at [atMs] (a monotonic clock), [ours] or not. */
    fun down(atMs: Long, ours: Boolean) {
        downAt = if (ours) atMs else null
    }

    /** The call link came up at [atMs]: how long it was down, if that is a press. */
    fun up(atMs: Long, ours: Boolean): Long? {
        val at = downAt ?: return null
        downAt = null
        val gap = atMs - at
        return if (ours && gap in 0..windowMs) gap else null
    }

    /** Call mode ended: a drop now is the microphone closing, no press. */
    fun reset() {
        downAt = null
    }
}

/**
 * Whether a drop of the call link can be the owner's press (#5276): the phone in call
 * mode and the Bluetooth media output earbuds. Going only by what Android answers at
 * the moment of the drop threw presses away, measured on the owner's phone:
 * `getMode()` can read normal for the drop itself, with no mode change ever announced
 * (10 Dec, 09:33), and the earbuds' media output can be gone for minutes while their
 * call link goes on (8 Dec, 15:20-15:26, eight presses). The page closing its
 * microphone does announce the change. So call mode lasts until its end is announced,
 * and with no Bluetooth media output left the last one seen counts; a car or speaker
 * playing media still says no. The last one seen is kept only while the same call link
 * goes on: a link that comes up without having gone down within [windowMs] may be
 * another device's, and voice mode starting again starts afresh.
 */
class CallLinkOwner(private val windowMs: Long = 2500) {
    var callMode = false
        private set
    private var earbudsLast = false
    private var linkDownAt: Long? = null

    /** Voice mode starts: nothing seen before it counts. */
    fun start() {
        earbudsLast = false
        linkDownAt = null
    }

    /** The call link went down at [atMs] (a monotonic clock). */
    fun linkDown(atMs: Long) {
        linkDownAt = atMs
    }

    /** The call link came up at [atMs]; call before [media], which sees what is there now. */
    fun linkUp(atMs: Long) {
        val at = linkDownAt
        linkDownAt = null
        if (at == null || atMs - at !in 0..windowMs) earbudsLast = false
    }

    /** Android announced the audio mode: call mode or not. */
    fun announced(call: Boolean) {
        callMode = call
    }

    /** The mode as it reads now: only call mode counts, a normal one may be momentary. */
    fun reads(call: Boolean) {
        if (call) callMode = true
    }

    /** The Bluetooth media outputs (A2DP, BLE headset) connected now. */
    fun media(outputs: List<Pair<Int, CharSequence?>>) {
        if (outputs.isNotEmpty()) earbudsLast = earbudsPlay(outputs)
    }

    val ours: Boolean get() = callMode && earbudsLast
}

/** Android's audio mode by name: `in communication` is what a call-style microphone sets. */
fun audioModeName(mode: Int): String = when (mode) {
    AudioManager.MODE_NORMAL -> "normal"
    AudioManager.MODE_RINGTONE -> "ringtone"
    AudioManager.MODE_IN_CALL -> "in call"
    AudioManager.MODE_IN_COMMUNICATION -> "in communication"
    else -> "mode $mode"
}

/** The media session, owned by [KeepAliveService]. Every call runs on the main thread. */
class AirPodsPress(private val context: Context, private val onPress: (Int, Boolean) -> Unit) {

    private val audio = context.getSystemService(AudioManager::class.java)
    private val main = Handler(Looper.getMainLooper())
    private var wanted = false
    private var session: MediaSession? = null
    private val log = PressLog()

    private val devices = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>?) = update()
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>?) = update()
    }

    private val drop = CallLinkDrop()

    /** The call link going down or up, while presses are wanted (#5003). */
    private val callLink = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            if (isInitialStickyBroadcast) return
            val state = intent.getIntExtra(AudioManager.EXTRA_SCO_AUDIO_STATE, -1)
            val now = SystemClock.elapsedRealtime()
            when (state) {
                AudioManager.SCO_AUDIO_STATE_DISCONNECTED -> owner.linkDown(now)
                AudioManager.SCO_AUDIO_STATE_CONNECTED -> owner.linkUp(now)
            }
            val ours = callLinkOurs()
            when (state) {
                AudioManager.SCO_AUDIO_STATE_DISCONNECTED -> {
                    note("call link down${if (ours) "" else ": not ours"}")
                    drop.down(now, ours)
                }
                AudioManager.SCO_AUDIO_STATE_CONNECTED -> {
                    val gap = drop.up(now, ours)
                    if (gap == null) note("call link up") else onPress(note("call-mode press: call link back in $gap ms"), true)
                }
            }
        }
    }

    private val owner = CallLinkOwner()

    /**
     * [CallLinkOwner] with the mode and media outputs as they read now. The call-link (SCO)
     * device itself is not checked: Android gives the app no address to tie it to the
     * earbuds.
     */
    private fun callLinkOurs(): Boolean {
        owner.reads(audio.mode == AudioManager.MODE_IN_COMMUNICATION)
        seeMedia()
        return owner.ours
    }

    private fun seeMedia() = owner.media(
        audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
            .filter { it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP || it.type == AudioDeviceInfo.TYPE_BLE_HEADSET }
            .map { it.type to it.productName },
    )

    /** Call mode going on or off (Android 12+). */
    private val modes: Any? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        AudioManager.OnModeChangedListener { mode ->
            owner.announced(mode == AudioManager.MODE_IN_COMMUNICATION)
            if (!owner.callMode) drop.reset()
            note("audio mode now ${audioModeName(mode)}")
        }
    } else {
        null
    }

    /** What the current page asked for; the activity resets it per page load. */
    fun want(wanted: Boolean) {
        if (this.wanted == wanted) {
            update()
            return
        }
        this.wanted = wanted
        // The call-link press needs the mode listener to forget a drop when call mode
        // ends, so it is Android 12+ only.
        val callPress = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S
        if (wanted) {
            owner.start()
            audio.registerAudioDeviceCallback(devices, main)
            if (callPress) {
                val filter = IntentFilter(AudioManager.ACTION_SCO_AUDIO_STATE_UPDATED)
                // The system's own broadcast; no other app may send it here.
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    context.registerReceiver(callLink, filter, null, main, Context.RECEIVER_NOT_EXPORTED)
                } else {
                    context.registerReceiver(callLink, filter, null, main)
                }
                audio.addOnModeChangedListener(context.mainExecutor, modes as AudioManager.OnModeChangedListener)
                // Only changes are announced, so this is where it starts from.
                owner.announced(audio.mode == AudioManager.MODE_IN_COMMUNICATION)
            }
        } else {
            audio.unregisterAudioDeviceCallback(devices)
            if (callPress) {
                context.unregisterReceiver(callLink)
                audio.removeOnModeChangedListener(modes as AudioManager.OnModeChangedListener)
            }
            drop.reset()
        }
        update()
    }

    fun close() = want(false)

    /** Notes what happened, with the audio mode and media route now; returns its number. */
    fun note(what: String): Int {
        val r = log.add(System.currentTimeMillis(), what, audioModeName(audio.mode), route())
        Log.i(TAG, "${r.n} $what (${r.audio}; ${r.route})")
        return r.n
    }

    /** The records not handed over yet. */
    fun take(): List<PressLog.Record> = log.take()

    /** Now, not noted and unnumbered (0): for a collection the page asked for, which shows it completed. */
    fun snapshot(): PressLog.Record = PressLog.Record(
        0,
        System.currentTimeMillis(),
        "collected: session ${if (session != null) "on" else "off"}, presses ${if (wanted) "wanted" else "not wanted"}",
        audioModeName(audio.mode),
        route(),
    )

    /** Where media plays, and the call-style device if one is set (Android 12+). */
    private fun route(): String {
        val media = outputs().joinToString(", ") { (type, name) -> "$name ($type)" }.ifEmpty { "phone" }
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return media
        val talk = audio.communicationDevice ?: return media
        return "$media; talk ${talk.productName} (${talk.type})"
    }

    private fun update() {
        seeMedia()
        val earbuds = earbudsPlay(outputs())
        val live = wanted && earbuds
        if (live == (session != null)) return
        note(if (live) "session on" else "session off: ${if (!wanted) "not wanted" else "not playing to earbuds"}")
        if (live) session = open() else {
            session?.release()
            session = null
        }
    }

    private fun outputs(): List<Pair<Int, CharSequence?>> {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val media = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA).build()
            return audio.getAudioDevicesForAttributes(media).map { it.type to it.productName }
        }
        return audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
            .filter { it.type in HEADPHONE_TYPES }
            .map { it.type to it.productName }
    }

    private fun open(): MediaSession {
        val s = MediaSession(context, "AgentDeckPress")
        s.setCallback(object : MediaSession.Callback() {
            override fun onMediaButtonEvent(intent: Intent): Boolean {
                val key = keyOf(intent) ?: return false
                if (!isPress(key.keyCode, key.action, key.repeatCount)) {
                    // Its release and repeats are ours too; other keys are not.
                    return key.keyCode in PRESS_KEYS
                }
                // The route may have moved off the earbuds since: not a press to pass on.
                if (!earbudsPlay(outputs())) {
                    note("key dropped: not playing to earbuds")
                    update()
                    return true
                }
                onPress(note("key received"), false)
                return true
            }
        }, main)
        s.setPlaybackState(
            PlaybackState.Builder()
                .setActions(
                    PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or
                        PlaybackState.ACTION_PLAY_PAUSE or PlaybackState.ACTION_SKIP_TO_NEXT or
                        PlaybackState.ACTION_SKIP_TO_PREVIOUS,
                )
                .setState(PlaybackState.STATE_PLAYING, 0L, 1f)
                .build(),
        )
        s.isActive = true
        return s
    }

    private fun keyOf(intent: Intent): KeyEvent? =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(Intent.EXTRA_KEY_EVENT, KeyEvent::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent.getParcelableExtra(Intent.EXTRA_KEY_EVENT)
        }

    companion object {
        private const val TAG = "AgentDeckPress"
    }
}
