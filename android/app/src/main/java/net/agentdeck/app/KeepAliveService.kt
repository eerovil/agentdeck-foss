package net.agentdeck.app

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Binder
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Keeps the app's process, and with it the open page, alive while the app is open
 * (#4860). It holds one fixed set of foreground types the whole time, whatever the
 * page does:
 *
 * - `specialUse` (Android 14+): the keep-alive itself;
 * - `mediaPlayback` (Android 10+): voice mode reads replies with the screen off;
 * - `microphone` (Android 11+), see [micTypeAllowed]: voice mode and dictation
 *   keep recording with the screen off. Android's own microphone indicator shows
 *   when the page really records.
 *
 * The notification says which of these it holds, and nothing about the page.
 * Every call runs on the main thread. Android 14+ refuses the microphone type to
 * an app in the background, so a refused start falls back to the other types and
 * [reapply] tries again when the app comes to the front.
 */
class KeepAliveService : Service() {

    inner class Local : Binder() {
        val service: KeepAliveService get() = this@KeepAliveService
    }

    /** Asked to close the app from the notification; [MainActivity] does it in order. */
    var onCloseRequested: (() -> Unit)? = null

    /** Whether the app is on screen; the deck's notes are not shown then (#4900). */
    @Volatile var appInFront = false

    /** The deck's notifications while the app is open (#4900). */
    private val notes by lazy { NotePoller(this) { appInFront } }

    /**
     * An AirPods press, its record's number and whether it was a call-link drop, handed
     * to the page by [MainActivity] (#5003).
     */
    var onPress: ((Int, Boolean) -> Unit)? = null

    private val press: AirPodsPress by lazy {
        AirPodsPress(this) { n, call -> onPress?.invoke(n, call) ?: press.note("key not passed on: no app screen") }
    }

    /** Whether the current page wants AirPods presses; [MainActivity] owns the answer. */
    fun wantPresses(wanted: Boolean) = press.want(wanted)

    /** What happened to presses, for the deck's voice log (#5003). */
    fun notePress(what: String) = press.note(what)
    fun takePressLog(): List<PressLog.Record> = press.take()
    fun pressSnapshot(): PressLog.Record = press.snapshot()

    private var applied = -1
    private var appliedMic = false

    override fun onBind(intent: Intent?): IBinder = Local()

    override fun onCreate() {
        super.onCreate()
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, getString(R.string.channel_name), NotificationManager.IMPORTANCE_LOW)
                .apply { setShowBadge(false) },
        )
        apply()
        notes.start()
    }

    /** The deck's address changed: its notifications come from the new one. */
    fun addressChanged() = notes.addressChanged()

    override fun onDestroy() {
        notes.stop()
        press.close()
        super.onDestroy()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_CLOSE) {
            val close = onCloseRequested
            if (close != null) close() else stopSelf()
            return START_NOT_STICKY
        }
        apply()
        // Nothing restarts the microphone by itself after Android killed the process.
        return START_NOT_STICKY
    }

    /** The app came to the front, or a permission changed: take the types again. */
    fun reapply() {
        applied = -1
        apply()
    }

    /** Whether the user can see this service's notification at all. */
    fun notesVisible(): Boolean {
        val manager = getSystemService(NotificationManager::class.java)
        if (!manager.areNotificationsEnabled()) return false
        val channel = manager.getNotificationChannel(CHANNEL) ?: return true
        return channel.importance != NotificationManager.IMPORTANCE_NONE
    }

    /** The app was swiped away: nothing is left to keep alive. */
    override fun onTaskRemoved(rootIntent: Intent?) {
        val close = onCloseRequested
        if (close != null) close() else stopSelf()
        super.onTaskRemoved(rootIntent)
    }

    private fun apply() {
        // Before Android 11 any app may record in the background and there is no
        // microphone type: the notification still says so.
        val mic = micTypeAllowed(
                ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
                    PackageManager.PERMISSION_GRANTED,
                notesVisible(),
            )
        var types = 0
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            types = types or ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            types = types or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        }
        if (mic && Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            types = types or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
        }
        if (!start(types, mic) && mic) {
            start(types and ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE.inv(), false)
        }
    }

    private fun start(types: Int, mic: Boolean): Boolean {
        if (types == applied && mic == appliedMic) return true
        val note = note(getString(if (mic) R.string.note_open_mic else R.string.note_open))
        return try {
            // Foreground types exist from Android 10; before it any service may record.
            if (types == 0 || Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
                startForeground(NOTE_ID, note)
            } else {
                startForeground(NOTE_ID, note, types)
            }
            applied = types
            appliedMic = mic
            true
        } catch (e: SecurityException) {
            Log.w(TAG, "foreground types $types refused", e)
            false
        } catch (e: IllegalStateException) {
            // ForegroundServiceStartNotAllowedException is an IllegalStateException.
            Log.w(TAG, "foreground types $types refused", e)
            false
        } catch (e: IllegalArgumentException) {
            // A type this Android version does not know.
            Log.w(TAG, "foreground types $types refused", e)
            false
        }
    }

    private fun note(text: String): Notification {
        val open = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val address = PendingIntent.getActivity(
            this, 2,
            Intent(this, MainActivity::class.java).setAction(MainActivity.ACTION_CHANGE_ADDRESS)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val close = PendingIntent.getService(
            this, 1,
            Intent(this, KeepAliveService::class.java).setAction(ACTION_CLOSE),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_note)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(text)
            .setContentIntent(open)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .addAction(Notification.Action.Builder(null, getString(R.string.change_address), address).build())
            .addAction(Notification.Action.Builder(null, getString(R.string.close), close).build())
            .build()
    }

    companion object {
        private const val TAG = "AgentDeckKeepAlive"
        private const val CHANNEL = "open"
        private const val NOTE_ID = 1
        const val ACTION_CLOSE = "net.agentdeck.app.CLOSE"

        fun start(context: Context) {
            ContextCompat.startForegroundService(context, Intent(context, KeepAliveService::class.java))
        }
    }
}
