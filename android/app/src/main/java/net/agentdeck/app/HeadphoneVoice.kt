package net.agentdeck.app

import android.media.AudioDeviceInfo

/**
 * Voice with the app in the background only while headphones are connected (#4860).
 *
 * Headphones are the outputs Android lists for them: wired and USB headsets (USB
 * audio adapters included),
 * Bluetooth, hearing aids, and Bluetooth LE audio. Bluetooth speakers count too, on
 * purpose: classic Bluetooth cannot tell one from earbuds, and a car's audio, which
 * the owner wants counted, may show as either kind. The LE types are API 31
 * constants, inlined at build time, so older phones only never match them.
 */
val HEADPHONE_TYPES: Set<Int> = setOf(
    AudioDeviceInfo.TYPE_WIRED_HEADSET,
    AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
    AudioDeviceInfo.TYPE_USB_HEADSET,
    // A plain USB-C adapter or DAC may list as a generic USB audio output.
    AudioDeviceInfo.TYPE_USB_DEVICE,
    AudioDeviceInfo.TYPE_USB_ACCESSORY,
    AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
    AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
    AudioDeviceInfo.TYPE_HEARING_AID,
    AudioDeviceInfo.TYPE_BLE_HEADSET,
    AudioDeviceInfo.TYPE_BLE_SPEAKER,
)

/** Whether the page may listen and read on: the app is in front, or headphones are connected. */
fun voiceAllowed(inFront: Boolean, outputTypes: Collection<Int>): Boolean =
    inFront || outputTypes.any { it in HEADPHONE_TYPES }

/**
 * Delivery of the app's answer to the page. Each answer has a number; the page
 * acknowledges it on its console. A `false` the page does not acknowledge is sent
 * again [resends] times, [ackMs] apart, then the app stops the page itself
 * ([Step.STOP]). A `true` lifts the gate and resumes a headphones pause, so it is
 * sent again until acknowledged or replaced: [resends] times [ackMs] apart, then
 * every [slowMs].
 */
class VoiceDelivery(
    private val resends: Int = 3,
    private val ackMs: Long = 2_000L,
    private val slowMs: Long = 30_000L,
) {
    enum class Step { DONE, RESEND, STOP }

    var seq = 0
        private set
    var allowed: Boolean? = null
        private set
    private var acked = 0
    private var resent = 0

    /** A new answer: returns its number. */
    fun next(allowed: Boolean): Int {
        seq += 1
        this.allowed = allowed
        resent = 0
        return seq
    }

    /** The page acknowledged answer [n]; an older number than the newest is ignored. */
    fun ack(n: Int) {
        if (n == seq) acked = n
    }

    /** How long to wait for the newest answer's acknowledgement after sending it. */
    fun waitMs(): Long = if (allowed == false || resent < resends) ackMs else slowMs

    /** The wait for answer [n]'s acknowledgement ended: what to do. */
    fun waitEnded(n: Int): Step {
        if (n != seq || acked == seq) return Step.DONE
        if (resent < resends) {
            resent += 1
            return Step.RESEND
        }
        return if (allowed == false) Step.STOP else Step.RESEND
    }
}
