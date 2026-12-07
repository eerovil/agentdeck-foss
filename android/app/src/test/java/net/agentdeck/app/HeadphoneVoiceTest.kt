package net.agentdeck.app

import android.media.AudioDeviceInfo
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class HeadphoneVoiceTest {
    @Test
    fun inFrontAlwaysAllowsAndTheBackgroundNeedsHeadphones() {
        assertTrue(voiceAllowed(true, emptyList()))
        assertFalse(voiceAllowed(false, emptyList()))
        assertFalse(voiceAllowed(false, listOf(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER, AudioDeviceInfo.TYPE_BUILTIN_EARPIECE)))
        for (type in listOf(
            AudioDeviceInfo.TYPE_WIRED_HEADSET,
            AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
            AudioDeviceInfo.TYPE_USB_HEADSET,
            AudioDeviceInfo.TYPE_USB_DEVICE,
            AudioDeviceInfo.TYPE_USB_ACCESSORY,
            AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
            AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
            AudioDeviceInfo.TYPE_HEARING_AID,
            AudioDeviceInfo.TYPE_BLE_HEADSET,
            AudioDeviceInfo.TYPE_BLE_SPEAKER,
        )) {
            assertTrue("type $type", voiceAllowed(false, listOf(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER, type)))
        }
    }

    @Test
    fun anAcknowledgedFalseIsDone() {
        val d = VoiceDelivery()
        val n = d.next(false)
        d.ack(n)
        assertEquals(VoiceDelivery.Step.DONE, d.waitEnded(n))
    }

    @Test
    fun anUnacknowledgedFalseIsSentThreeTimesMoreThenStopped() {
        val d = VoiceDelivery()
        val n = d.next(false)
        repeat(3) { assertEquals(VoiceDelivery.Step.RESEND, d.waitEnded(n)) }
        assertEquals(VoiceDelivery.Step.STOP, d.waitEnded(n))
    }

    @Test
    fun anUnacknowledgedTrueIsResentUntilAcknowledgedThenSlower() {
        val d = VoiceDelivery(ackMs = 2, slowMs = 30)
        val n = d.next(true)
        assertEquals(2L, d.waitMs())
        repeat(3) { assertEquals(VoiceDelivery.Step.RESEND, d.waitEnded(n)) }
        assertEquals(30L, d.waitMs())
        repeat(5) { assertEquals(VoiceDelivery.Step.RESEND, d.waitEnded(n)) }
        d.ack(n)
        assertEquals(VoiceDelivery.Step.DONE, d.waitEnded(n))
    }

    @Test
    fun aTrueReplacedByANewerFalseIsNoLongerResent() {
        val d = VoiceDelivery(ackMs = 2, slowMs = 30)
        val yes = d.next(true)
        val no = d.next(false)
        assertEquals(VoiceDelivery.Step.DONE, d.waitEnded(yes))
        repeat(3) { assertEquals(VoiceDelivery.Step.RESEND, d.waitEnded(no)) }
        assertEquals(2L, d.waitMs())
        assertEquals(VoiceDelivery.Step.STOP, d.waitEnded(no))
    }

    @Test
    fun aStaleAcknowledgementOrWaitIsIgnored() {
        val d = VoiceDelivery()
        val old = d.next(false)
        val now = d.next(false)
        d.ack(old)
        assertEquals(VoiceDelivery.Step.DONE, d.waitEnded(old))
        assertEquals(VoiceDelivery.Step.RESEND, d.waitEnded(now))
        d.ack(now)
        assertEquals(VoiceDelivery.Step.DONE, d.waitEnded(now))
    }
}
