package net.agentdeck.app

import android.media.AudioDeviceInfo
import android.view.KeyEvent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AirPodsPressTest {

    private val airpods = AudioDeviceInfo.TYPE_BLUETOOTH_A2DP to "AirPods Pro"

    @Test
    fun earbudsByBluetoothAndName() {
        assertTrue(isEarbuds(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, "AirPods Pro"))
        assertTrue(isEarbuds(AudioDeviceInfo.TYPE_BLUETOOTH_SCO, "Galaxy Buds2"))
        assertTrue(isEarbuds(AudioDeviceInfo.TYPE_BLE_HEADSET, "Pixel Buds Pro"))
        // A car, a speaker, a wired headset, or no name: never.
        assertFalse(isEarbuds(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, "VW BT 1234"))
        assertFalse(isEarbuds(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, null))
        assertFalse(isEarbuds(AudioDeviceInfo.TYPE_WIRED_HEADSET, "AirPods"))
        assertFalse(isEarbuds(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER, "Phone"))
    }

    @Test
    fun earbudsPlayOnlyWhenEveryOutputIsEarbuds() {
        assertTrue(earbudsPlay(listOf(airpods)))
        assertTrue(earbudsPlay(listOf(airpods, AudioDeviceInfo.TYPE_BLUETOOTH_SCO to "AirPods Pro")))
        // A car beside the AirPods keeps its own play/pause.
        assertFalse(earbudsPlay(listOf(airpods, AudioDeviceInfo.TYPE_BLUETOOTH_A2DP to "Car audio")))
        assertFalse(earbudsPlay(listOf(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER to "Phone")))
        assertFalse(earbudsPlay(emptyList()))
    }

    @Test
    fun aPressIsOneMediaKeyGoingDown() {
        // The owner's AirPods send next track (measured on the phone, #5003).
        for (code in listOf(
            KeyEvent.KEYCODE_HEADSETHOOK,
            KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE,
            KeyEvent.KEYCODE_MEDIA_PLAY,
            KeyEvent.KEYCODE_MEDIA_PAUSE,
            KeyEvent.KEYCODE_MEDIA_NEXT,
            KeyEvent.KEYCODE_MEDIA_PREVIOUS,
        )) {
            assertTrue(isPress(code, KeyEvent.ACTION_DOWN, 0))
            assertFalse(isPress(code, KeyEvent.ACTION_UP, 0))
            assertFalse(isPress(code, KeyEvent.ACTION_DOWN, 1))
        }
        assertFalse(isPress(KeyEvent.KEYCODE_VOLUME_UP, KeyEvent.ACTION_DOWN, 0))
    }

    @Test
    fun pressRecordsAreHandedOverOnceAndTheNewestKept() {
        val log = PressLog(keep = 3)
        log.add(1, "session on", "normal", "AirPods (8)")
        log.add(2, "key received", "in communication", "AirPods (7)")
        assertEquals(listOf(1, 2), log.take().map { it.n })
        // Handed over: a second collection has nothing new, but the numbers go on.
        assertEquals(emptyList<Int>(), log.take().map { it.n })
        for (at in 3L..7L) log.add(at, "key received", "normal", "phone")
        // Only the newest are kept; the ones lost in between show as a gap in the numbers.
        assertEquals(listOf(5, 6, 7), log.take().map { it.n })
        assertEquals(7, log.last)
    }

    @Test
    fun aShortCallLinkDropInCallModeIsAPress() {
        val drop = CallLinkDrop(windowMs = 2500)
        // As measured: down, back 780 ms later, still in call mode.
        drop.down(1000, ours = true)
        assertEquals(780L, drop.up(1780, ours = true))
        // Up again with no drop before it: not a press.
        assertNull(drop.up(2000, ours = true))
        // Down too long: the earbuds left or the link failed.
        drop.down(3000, ours = true)
        assertNull(drop.up(6000, ours = true))
        // Down while not ours (no call mode, a car beside), or reset in between.
        drop.down(7000, ours = false)
        assertNull(drop.up(7500, ours = true))
        // Back while no longer ours (call mode ended, a car beside by then).
        drop.down(7600, ours = true)
        assertNull(drop.up(7700, ours = false))
        drop.down(8000, ours = true)
        drop.reset()
        assertNull(drop.up(8500, ours = true))
    }

    @Test
    fun aDropIsOursByWhatAndroidLastAnnounced() {
        val car = AudioDeviceInfo.TYPE_BLUETOOTH_A2DP to "Car audio"
        val owner = CallLinkOwner()
        // Nothing seen yet, or call mode alone: not ours.
        owner.announced(true)
        owner.media(emptyList())
        assertFalse(owner.ours)
        owner.media(listOf(airpods))
        assertTrue(owner.ours)
        // Measured on 8 Dec: the media output went away, the call link and presses did not (#5276).
        owner.media(emptyList())
        assertTrue(owner.ours)
        // Measured on 10 Dec: the mode reads normal for the drop, no change announced.
        owner.reads(false)
        assertTrue(owner.ours)
        // The page closed its microphone: announced, so a drop is no press.
        owner.announced(false)
        assertFalse(owner.ours)
        // Call mode read with its announcement missed: ours again.
        owner.reads(true)
        assertTrue(owner.ours)
        // A car playing media, beside the earbuds or last seen alone: never.
        owner.media(listOf(airpods, car))
        assertFalse(owner.ours)
        owner.media(listOf(car))
        owner.media(emptyList())
        assertFalse(owner.ours)
        owner.media(listOf(airpods))
        assertTrue(owner.ours)
    }

    @Test
    fun earbudsThatLeftAreForgotten() {
        val owner = CallLinkOwner(windowMs = 2500)
        owner.announced(true)
        owner.linkUp(0)
        owner.media(listOf(airpods))
        owner.media(emptyList())
        // Presses on the same link, the longest gap measured on 8 Dec, one after another.
        for (at in listOf(1000L, 5000L)) {
            owner.linkDown(at)
            owner.linkUp(at + 761)
            owner.media(emptyList())
            assertTrue(owner.ours)
        }
        // The earbuds left; a car on hands-free only took the call link later.
        owner.linkDown(9000)
        owner.linkUp(20000)
        owner.media(emptyList())
        assertFalse(owner.ours)
        owner.linkDown(21000)
        owner.linkUp(21500)
        owner.media(emptyList())
        assertFalse(owner.ours)
        // The earbuds back, even after a long drop: ours again.
        owner.linkDown(22000)
        owner.linkUp(40000)
        owner.media(listOf(airpods))
        assertTrue(owner.ours)
        // Gone before any call link was seen to go down: the next link is not theirs.
        owner.media(emptyList())
        owner.linkUp(41000)
        assertFalse(owner.ours)
        // Voice mode off and on again starts afresh.
        owner.media(listOf(airpods))
        owner.start()
        owner.media(emptyList())
        assertFalse(owner.ours)
    }
}
