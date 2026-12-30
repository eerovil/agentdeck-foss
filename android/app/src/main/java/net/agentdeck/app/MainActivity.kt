package net.agentdeck.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.database.ContentObserver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.ContentUris
import android.content.pm.PackageManager
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.MediaStore
import android.text.InputType
import android.util.Base64
import android.util.Log
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import org.json.JSONArray
import org.json.JSONObject
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat

/**
 * The deck's web UI in one WebView (#4860).
 *
 * This activity owns the WebView's whole lifecycle. It never calls
 * `WebView.onPause()` or `pauseTimers()`, and keeps the renderer's priority while
 * not visible, so the page's JavaScript, microphone and playback go on with the
 * screen off; [KeepAliveService] keeps the process from being killed. When the
 * renderer still stops serving the microphone, or freezes the page, voice_mode.js
 * notices and, with headphones connected, starts again by itself (#4904). The page
 * knows nothing of the app: there is no bridge. The one
 * file the app hands the page is the newest screenshot (#4875, #4896), which the
 * composer's 📋 button attaches when tapped, like a copied image.
 *
 * Every change to the WebView and the service runs on the main thread.
 * Close destroys the page first and stops the service second, so a page can never
 * record after its notification is gone.
 */
class MainActivity : ComponentActivity() {

    private val main = Handler(Looper.getMainLooper())
    private lateinit var root: FrameLayout
    private var web: WebView? = null
    private var error: View? = null
    private var service: KeepAliveService? = null
    /** Between onResume and onPause: the deck's notes are not shown then (#4900). */
    private var inFront = false
    private var closed = false
    private var pendingAudio: PermissionRequest? = null
    private var pendingFiles: ValueCallback<Array<Uri>>? = null
    private var pageFailed = false
    /** The deck page whose load failed, for Retry; null for the deck's home. */
    private var retryUrl: String? = null

    /** The "notifications are off" message is shown once per run, not on every return. */
    private var toldNotesOff = false

    /** Page loads so far, for the log line a live check reads. */
    private var loads = 0

    /** When the renderer last died: a second death soon after stops reloading. */
    private var lastRendererDeath = 0L

    // ---- voice in the background only with headphones (#4860) ----
    private lateinit var audio: AudioManager
    private val delivery = VoiceDelivery()
    /** Between onStart and onStop: on screen, even under a dialog. */
    private var visible = false

    /** The page loaded since the last page start has said it obeys the app's answer. */
    private var pageListens = false

    /**
     * Whether the current page wants AirPods presses (#5003): set only by its console
     * line, off with every new page load, a dead renderer and closing, and handed to
     * the service again whenever it connects.
     */
    private var pressesWanted = false

    /** When the app last stopped a page that did not acknowledge a pause. */
    private var lastVoiceStop = 0L

    private val devices = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>?) = tellPage()
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>?) = tellPage()
    }

    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName?, binder: IBinder?) {
            val s = (binder as KeepAliveService.Local).service
            service = s
            s.onCloseRequested = { closeApp() }
            s.appInFront = inFront
            s.onPress = { n, call -> pressPage(n, call) }
            s.wantPresses(pressesWanted)
            tellIfNotesOff()
        }

        override fun onServiceDisconnected(name: ComponentName?) {
            service = null
        }
    }

    private val askAudio = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val request = pendingAudio
        pendingAudio = null
        if (request != null) {
            if (granted) request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) else request.deny()
        }
        service?.reapply()
    }

    /** The start's one permission request: notifications, and photos for the screenshot 📋 attaches. */
    private val askStart = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        service?.reapply()
        watchShots()
        shareScreenshot()
    }

    /** A screenshot lookup is running; [shareAgain] asks for one more after it. */
    private var sharing = false
    private var shareAgain = false

    /** The newest screenshot handed to the page now loaded, so it is handed over once. */
    private var sharedId = -1L

    /**
     * A screenshot taken while the app is open pauses nothing, so the app watches
     * the photo store while it is on screen (#4896). A screenshot lands as several
     * changes; the lookup runs once they stop for a moment.
     */
    private val shots = object : ContentObserver(main) {
        override fun onChange(selfChange: Boolean) {
            main.removeCallbacks(lookAgain)
            main.postDelayed(lookAgain, SHOT_SETTLE_MS)
        }
    }
    private val lookAgain = Runnable { shareScreenshot() }
    private var watching = false

    /** Watch the photo store while on screen, once photos may be read. */
    private fun watchShots() {
        if (watching || !visible || closed || !granted(photoPermission())) return
        try {
            contentResolver.registerContentObserver(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, true, shots)
            watching = true
        } catch (e: SecurityException) {
            Log.w(TAG, "screenshot watch refused")
        }
    }

    private fun unwatchShots() {
        main.removeCallbacks(lookAgain)
        if (!watching) return
        watching = false
        contentResolver.unregisterContentObserver(shots)
    }

    private val pickFiles = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val callback = pendingFiles
        pendingFiles = null
        val data = result.data
        val clip = data?.clipData
        val several = clip?.let { c -> (0 until c.itemCount).map { c.getItemAt(it).uri } }
        callback?.onReceiveValue(
            pickedFiles(result.resultCode == android.app.Activity.RESULT_OK, data?.data, several)?.toTypedArray(),
        )
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        root = FrameLayout(this)
        setContentView(root)
        // Target 35 draws edge to edge: keep the page inside the bars and above the keyboard.
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        audio = getSystemService(AudioManager::class.java)
        // On the main looper; it also reports the devices connected now.
        audio.registerAudioDeviceCallback(devices, main)
        KeepAliveService.start(this)
        bindService(Intent(this, KeepAliveService::class.java), connection, Context.BIND_AUTO_CREATE)
        askAtStart()
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val view = web
                if (view == null) {
                    moveTaskToBack(true)
                    return
                }
                // The new chat page (#6735) answers itself: `goBack` skips a page that nobody
                // has touched, such as the list put beneath a notification's chat.
                view.evaluateJavascript("window.agentDeckBack ? agentDeckBack() : false") { took ->
                    // Back past the first page leaves the app open in the background,
                    // so coming back shows the same page with no reload.
                    if (took != "true") {
                        if (view.canGoBack()) view.goBack() else moveTaskToBack(true)
                    }
                }
            }
        })
        // Started by the "Deck chat 🎙" shortcut or tile (#4978): straight to the deck
        // chat, so the home page never loads first. Only a fresh tap: Android hands a
        // task restored after it killed the process (from recents, or recreated) the
        // same intent again, and that must not turn voice mode back on unasked.
        val fresh = savedInstanceState == null &&
            ((intent?.flags ?: 0) and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) == 0
        if (intent?.action == ACTION_VOICE_DECK_CHAT) {
            newWebView().loadUrl(if (fresh) DeckNotes.voiceDeckChatUrl(deckUrl()) else deckUrl())
            return
        }
        newWebView().loadUrl(deckUrl())
        handleIntent(intent)
    }

    /** The notification's or the launcher shortcut's Change address. */
    private fun handleIntent(intent: Intent?) {
        when (intent?.action) {
            ACTION_CHANGE_ADDRESS -> askAddress()
            // The "Deck chat 🎙" shortcut or tile with the app already open (#4978): the
            // deck chat loads afresh with voice mode on. The page's own voice mode, if
            // on, carries over the load as it does over any reload.
            ACTION_VOICE_DECK_CHAT -> {
                hideError()
                web?.loadUrl(DeckNotes.voiceDeckChatUrl(deckUrl()))
            }
            // A tapped deck notification (#4900): its chat, on the deck it came from.
            ACTION_OPEN_NOTE -> {
                val target = DeckNotes.openTarget(
                    deckUrl(), intent.getStringExtra(EXTRA_DECK), intent.getStringExtra(EXTRA_URL),
                )
                hideError()
                web?.loadUrl(target)
            }
        }
    }

    override fun onStart() {
        super.onStart()
        visible = true
        tellPage()
        watchShots()
        shareScreenshot()
    }

    override fun onStop() {
        // Home, another app or a locked screen.
        visible = false
        tellPage()
        unwatchShots()
        super.onStop()
    }

    /**
     * Send the page the app's answer: voice may go on while the app is in front or
     * headphones are connected. A page still loading gets it once it says it listens.
     */
    private fun tellPage() {
        val view = web ?: return
        if (closed || !pageListens) return
        val outputs = audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS).map { it.type }
        val allowed = voiceAllowed(visible, outputs)
        send(view, delivery.next(allowed), allowed)
    }

    private fun wantPresses(wanted: Boolean) {
        pressesWanted = wanted
        service?.wantPresses(wanted)
    }

    /**
     * One AirPods press, record [n], once: a press the page misses is lost, never
     * resent (#5003). It carries the press records not handed over yet, so the page
     * logs them with what it did. [call] marks a call-link drop, which the page takes
     * only while its own microphone is open.
     */
    private fun pressPage(n: Int, call: Boolean) {
        val s = service ?: return
        val view = web
        if (view == null || closed || !pageListens || !pressesWanted) {
            s.notePress("key not passed on: ${if (view == null || closed) "no page" else "page not asking"}")
            return
        }
        s.notePress("passed to the page")
        val detail = JSONObject().put("n", n).put("call", call).put("log", pressRecords(s.takePressLog()))
        view.evaluateJavascript(
            "document.dispatchEvent(new CustomEvent('agentdeck-app-press',{detail:$detail}))",
            null,
        )
    }

    /**
     * The press records not handed over yet and how things stand now, when the page asks
     * (#5003): a collection always answers, so "no key came" reads apart from "nothing
     * was collected". Without the service yet, the answer says so.
     */
    private fun pressLogToPage() {
        val view = web ?: return
        val s = service
        val detail = JSONObject()
            .put("log", pressRecords(s?.takePressLog().orEmpty()))
            .put("now", s?.pressSnapshot()?.let { pressRecord(it) } ?: JSONObject().put("what", "collected: app service not bound"))
        view.evaluateJavascript(
            "document.dispatchEvent(new CustomEvent('agentdeck-app-press-log',{detail:$detail}))",
            null,
        )
    }

    private fun pressRecords(records: List<PressLog.Record>): JSONArray =
        JSONArray().also { list -> records.forEach { list.put(pressRecord(it)) } }

    private fun pressRecord(r: PressLog.Record): JSONObject = JSONObject()
        .also { if (r.n > 0) it.put("n", r.n) }.put("at", r.atMs).put("what", r.what).put("audio", r.audio).put("route", r.route)

    private fun send(view: WebView, n: Int, allowed: Boolean) {
        view.evaluateJavascript(
            "document.dispatchEvent(new CustomEvent('agentdeck-app-background-voice'," +
                "{detail:{allowed:$allowed,seq:$n}}))",
            null,
        )
        main.postDelayed({ ackWaitEnded(view, n) }, delivery.waitMs())
    }

    private fun ackWaitEnded(view: WebView, n: Int) {
        if (view !== web || closed) return
        when (delivery.waitEnded(n)) {
            VoiceDelivery.Step.DONE -> Unit
            VoiceDelivery.Step.RESEND -> send(view, n, delivery.allowed == true)
            VoiceDelivery.Step.STOP -> stopPageVoice()
        }
    }

    /**
     * The page did not acknowledge a pause: drop it, which lets go of its microphone,
     * and load a new one, which starts with voice held until it has the answer. A
     * second time within a minute shows the error screen instead of looping.
     */
    private fun stopPageVoice() {
        Log.w(TAG, "page did not acknowledge a voice pause: stopping it")
        dropWebView()
        val now = System.currentTimeMillis()
        val again = now - lastVoiceStop < RENDERER_RETRY_MS
        lastVoiceStop = now
        val fresh = newWebView()
        if (again) showError() else fresh.loadUrl(deckUrl())
    }

    override fun onResume() {
        super.onResume()
        inFront = true
        service?.appInFront = true
        // A microphone type Android refused from the background, or one held back
        // while notifications were off, can be taken now.
        service?.reapply()
        tellIfNotesOff()
    }

    /**
     * Notifications (Android 13+) and, once ever, read access to photos, which
     * the screenshot for 📋 needs (#4875, #4896). Turned down, photos are not asked again;
     * Android's settings can still allow them.
     */
    private fun askAtStart() {
        val wanted = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !granted(Manifest.permission.POST_NOTIFICATIONS)) {
            wanted += Manifest.permission.POST_NOTIFICATIONS
        }
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        if (!granted(photoPermission()) && !prefs.getBoolean(KEY_ASKED_PHOTOS, false)) {
            prefs.edit().putBoolean(KEY_ASKED_PHOTOS, true).apply()
            wanted += photoPermission()
        }
        if (wanted.isEmpty()) return
        askStart.launch(wanted.toTypedArray())
    }

    private fun granted(permission: String): Boolean =
        ContextCompat.checkSelfPermission(this, permission) == PackageManager.PERMISSION_GRANTED

    private fun photoPermission(): String =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) Manifest.permission.READ_MEDIA_IMAGES
        else Manifest.permission.READ_EXTERNAL_STORAGE

    override fun onPause() {
        inFront = false
        service?.appInFront = false
        super.onPause()
    }

    /** With the microphone allowed but the notification hidden, say why it stops in the background. */
    private fun tellIfNotesOff() {
        val s = service ?: return
        val micGranted = ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        if (toldNotesOff || !micGranted || s.notesVisible()) return
        toldNotesOff = true
        Toast.makeText(this, R.string.notes_off, Toast.LENGTH_LONG).show()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
    }

    override fun onDestroy() {
        if (!isChangingConfigurations) closeApp(finishing = false)
        super.onDestroy()
    }

    // ---- the WebView ----------------------------------------------------------

    @SuppressLint("SetJavaScriptEnabled")
    private fun newWebView(): WebView {
        val view = WebView(this)
        view.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            setSupportMultipleWindows(false)
            // How voice_mode.js knows it runs in the app and waits for its answer (#4860).
            // The version code lets android_update.js see that the deck has a newer app (#6184).
            userAgentString = "$userAgentString AgentDeckApp/${BuildConfig.VERSION_CODE}"
        }
        view.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false)
        view.webViewClient = Client()
        view.webChromeClient = Chrome()
        // A download (a Download link's attachment, or a file the WebView cannot
        // show) goes to the phone's browser, which saves it to Downloads; the
        // WebView saves nothing itself. The deck has no login, so the browser needs
        // no cookies. Only the deck's own address: a download from another one is
        // dropped. Android tells this listener neither the frame nor whether a tap
        // started it; agent-written frames are sandboxed without allow-downloads,
        // so they cannot start one, and the deck's own scripts start none.
        view.setDownloadListener { url, _, _, _, _ ->
            val uri = Uri.parse(url)
            if (sameOrigin(uri)) {
                try {
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                } catch (e: Exception) {
                    Toast.makeText(this, R.string.no_browser, Toast.LENGTH_LONG).show()
                }
            }
        }
        root.addView(view, 0, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        web = view
        pageListens = false
        sharedId = -1L
        return view
    }

    private fun dropWebView() {
        wantPresses(false)
        val view = web ?: return
        web = null
        root.removeView(view)
        view.destroy()
    }

    /** Close: the page first, so it stops recording, then the service, then the app. */
    private fun closeApp(finishing: Boolean = true) {
        if (closed) return
        closed = true
        audio.unregisterAudioDeviceCallback(devices)
        unwatchShots()
        dropWebView()
        service?.onCloseRequested = null
        service?.onPress = null
        service = null
        try {
            unbindService(connection)
        } catch (e: IllegalArgumentException) {
            // Not bound yet.
        }
        stopService(Intent(this, KeepAliveService::class.java))
        if (finishing) finishAndRemoveTask()
    }

    private fun deckUrl(): String = DeckNotes.deckUrl(this)

    private fun deckOrigin(): Uri = Uri.parse(deckUrl())

    /** Scheme and host as Android writes them (lower case), and the port a URL uses. */
    private fun origin(uri: Uri): Triple<String, String, Int>? {
        val scheme = uri.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase() ?: return null
        val port = if (uri.port != -1) uri.port else if (scheme == "https") 443 else 80
        return Triple(scheme, host, port)
    }

    private fun sameOrigin(uri: Uri): Boolean {
        val mine = origin(uri)
        return mine != null && mine == origin(deckOrigin())
    }

    private fun showError() {
        if (error != null) return
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(getColor(R.color.deck_background))
            setPadding(48, 48, 48, 48)
        }
        box.addView(TextView(this).apply {
            text = getString(R.string.unreachable)
            setTextColor(0xffe6e6e6.toInt())
            textSize = 18f
            gravity = Gravity.CENTER
        })
        box.addView(TextView(this).apply {
            text = deckUrl()
            setTextColor(0xff9aa0a6.toInt())
            gravity = Gravity.CENTER
        })
        box.addView(Button(this).apply {
            text = getString(R.string.retry)
            setOnClickListener {
                hideError()
                // The page that failed, when it was the deck's: a voice shortcut opened
                // before the network was up still opens with voice mode on (#4978).
                web?.loadUrl(retryUrl?.takeIf { sameOrigin(Uri.parse(it)) } ?: deckUrl())
            }
        })
        box.addView(Button(this).apply {
            text = getString(R.string.change_address)
            setOnClickListener { askAddress() }
        })
        root.addView(box, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        error = box
    }

    private fun hideError() {
        error?.let { root.removeView(it) }
        error = null
    }

    private fun askAddress() {
        val input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setText(deckUrl())
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.address_title)
            .setView(input)
            .setPositiveButton(R.string.save) { _, _ ->
                val typed = input.text.toString().trim()
                // An address typed without a scheme is taken as https.
                val withScheme = if (typed.contains("://")) typed else "https://$typed"
                val parsed = Uri.parse(withScheme)
                val scheme = parsed.scheme?.lowercase()
                val host = parsed.host?.lowercase()
                if ((scheme == "http" || scheme == "https") && !host.isNullOrEmpty()) {
                    val url = parsed.buildUpon().scheme(scheme)
                        .encodedAuthority(host + if (parsed.port != -1) ":${parsed.port}" else "")
                        .build().toString()
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_URL, url).apply()
                    service?.addressChanged()
                    hideError()
                    web?.loadUrl(url)
                } else {
                    Toast.makeText(this, R.string.bad_address, Toast.LENGTH_LONG).show()
                }
            }
            .setNegativeButton(R.string.cancel, null)
            .show()
    }

    private inner class Client : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val uri = request.url
            if (sameOrigin(uri)) return false
            val scheme = uri.scheme?.lowercase()
            if (!request.isForMainFrame) {
                // A frame inside the page (agent-written HTML runs in sandboxed ones)
                // never opens another app: a web address loads inside the frame, and
                // anything else is dropped.
                return scheme != "http" && scheme != "https"
            }
            // Links off the deck open in the phone's browser, but only from a tap or
            // a redirect of the deck's own page, never from a script on its own.
            if (!request.hasGesture() && !request.isRedirect) return true
            try {
                startActivity(Intent(Intent.ACTION_VIEW, uri))
            } catch (e: Exception) {
                // No app for it.
            }
            return true
        }

        override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
            if (view !== web) return
            pageFailed = false
            pageListens = false
            wantPresses(false)
            sharedId = -1L
            // One line per page load: how a live check tells a reopen from a reload.
            loads += 1
            Log.i(TAG, "page load $loads")
        }

        override fun onPageFinished(view: WebView, url: String?) {
            if (view === web && !pageFailed) {
                hideError()
                // A new page has lost what the last one held. One handed over while
                // it loaded may have gone to the old page, so it is handed over again.
                sharedId = -1L
                shareScreenshot()
            }
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (!request.isForMainFrame || view !== web) return
            pageFailed = true
            retryUrl = request.url.takeIf { sameOrigin(it) }?.toString()
            showError()
        }

        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
            if (view !== web) return true
            // The page died with its microphone: drop it and load the deck once.
            Log.w(TAG, "renderer gone, crashed=${detail.didCrash()}")
            dropWebView()
            if (closed) return true
            val now = System.currentTimeMillis()
            val again = now - lastRendererDeath < RENDERER_RETRY_MS
            lastRendererDeath = now
            val fresh = newWebView()
            // Dying again within a minute: a page that crashes on load would loop, so
            // wait for Retry instead.
            if (again) showError() else fresh.loadUrl(deckUrl())
            return true
        }
    }

    private inner class Chrome : WebChromeClient() {
        /** voice_mode.js says it obeys the app, and acknowledges each answer, on its console. */
        override fun onConsoleMessage(message: ConsoleMessage): Boolean {
            val source = Uri.parse(message.sourceId() ?: "")
            val fromVoice = sameOrigin(source) && source.path.orEmpty().endsWith("/voice_mode.js")
            val text = message.message() ?: ""
            if (fromVoice && text == "agentdeck-app-voice-ready") {
                pageListens = true
                tellPage()
                return true
            }
            val presses = PRESSES.matchEntire(text)
            if (fromVoice && presses != null) {
                wantPresses(presses.groupValues[1] == "1")
                return true
            }
            if (fromVoice && text == "agentdeck-app-press-log") {
                pressLogToPage()
                return true
            }
            val ack = ACK.matchEntire(text)
            if (fromVoice && ack != null) {
                delivery.ack(ack.groupValues[1].toInt())
                return true
            }
            return super.onConsoleMessage(message)
        }

        override fun onPermissionRequest(request: PermissionRequest) {
            // Only the deck's own page gets the microphone, and nothing else.
            val wantsAudio = request.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
            if (!wantsAudio || !sameOrigin(request.origin)) {
                request.deny()
                return
            }
            if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED
            ) {
                request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                return
            }
            pendingAudio?.deny()
            pendingAudio = request
            askAudio.launch(Manifest.permission.RECORD_AUDIO)
        }

        override fun onShowFileChooser(
            view: WebView,
            callback: ValueCallback<Array<Uri>>,
            params: FileChooserParams,
        ): Boolean {
            pendingFiles?.onReceiveValue(null)
            pendingFiles = callback
            return try {
                val intent = params.createIntent()
                // A field marked `multiple` lets the picker take several files (#5163).
                if (params.mode == FileChooserParams.MODE_OPEN_MULTIPLE) {
                    intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                }
                pickFiles.launch(intent)
                true
            } catch (e: Exception) {
                pendingFiles = null
                false
            }
        }
    }

    // ---- the newest screenshot, for 📋 (#4875, #4896) ---------------------------

    private class Shot(val id: Long, val addedSeconds: Long, val mime: String, val size: Long) {
        val uri: Uri get() = ContentUris.withAppendedId(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, id)
    }

    /**
     * Hand the page the newest screenshot, when it is under ten minutes old and
     * newer than the one the page has. The page marks 📋 and attaches it on a tap;
     * it remembers which one it used. Runs when the app comes on screen, on each
     * page load, and when the photo store changes while the app is on screen.
     */
    private fun shareScreenshot() {
        val view = web
        if (closed || !visible || view == null || !granted(photoPermission())) return
        if (sharing) {
            shareAgain = true
            return
        }
        sharing = true
        shareAgain = false
        val since = sharedId
        Thread {
            val shot = newestScreenshot()
            val now = System.currentTimeMillis() / 1000
            val wanted = shot != null &&
                ScreenshotOffer.shouldOffer(shot.id, shot.addedSeconds, now, shot.mime, shot.size, since)
            val bytes = if (wanted && shot != null) read(shot) else null
            // Encoded here, off the main thread: up to about 13 MB of text.
            val base64 = try {
                bytes?.let { Base64.encodeToString(it, Base64.NO_WRAP) }
            } catch (e: Throwable) {
                null
            }
            main.post {
                sharing = false
                if (shot != null && bytes != null && base64 != null && view === web && !closed &&
                    bytes.isNotEmpty() && bytes.size <= ScreenshotOffer.MAX_BYTES
                ) {
                    sharedId = shot.id
                    val seconds = ScreenshotOffer.secondsLeft(shot.addedSeconds, System.currentTimeMillis() / 1000)
                    val script = ScreenshotOffer.handOverScript(shot.id, base64, shot.mime, seconds)
                    view.evaluateJavascript(script, null)
                    Log.i(TAG, "screenshot ${shot.id} handed to the page")
                }
                if (shareAgain) shareScreenshot()
            }
        }.start()
    }

    /** Any failure, out of memory included, gives null, so [sharing] is always freed. */
    private fun read(shot: Shot): ByteArray? = try {
        contentResolver.openInputStream(shot.uri)?.use { it.readBytes() }
    } catch (e: Throwable) {
        Log.w(TAG, "screenshot read failed: ${e.javaClass.simpleName}")
        null
    }

    private fun newestScreenshot(): Shot? {
        val since = System.currentTimeMillis() / 1000 - ScreenshotOffer.RECENT_SECONDS
        return try {
            contentResolver.query(
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                arrayOf(
                    MediaStore.Images.Media._ID,
                    MediaStore.Images.Media.DATE_ADDED,
                    MediaStore.Images.Media.MIME_TYPE,
                    MediaStore.Images.Media.SIZE,
                ),
                "${MediaStore.Images.Media.BUCKET_DISPLAY_NAME} = ? AND ${MediaStore.Images.Media.DATE_ADDED} >= ?",
                arrayOf("Screenshots", since.toString()),
                // Seconds only: two in one second fall back to the newer id.
                "${MediaStore.Images.Media.DATE_ADDED} DESC, ${MediaStore.Images.Media._ID} DESC",
            )?.use { c ->
                if (!c.moveToFirst()) null
                else Shot(c.getLong(0), c.getLong(1), c.getString(2) ?: "", c.getLong(3))
            }
        } catch (e: Exception) {
            Log.w(TAG, "screenshot lookup failed: ${e.javaClass.simpleName}")
            null
        }
    }

    companion object {
        private const val TAG = "AgentDeck"
        private const val RENDERER_RETRY_MS = 60_000L
        private val ACK = Regex("agentdeck-app-ack:(\\d+)")
        private val PRESSES = Regex("agentdeck-app-presses:([01])")
        const val ACTION_CHANGE_ADDRESS = "net.agentdeck.app.CHANGE_ADDRESS"
        const val ACTION_OPEN_NOTE = "net.agentdeck.app.OPEN_NOTE"
        /** Named in res/xml/shortcuts.xml too. */
        const val ACTION_VOICE_DECK_CHAT = "net.agentdeck.app.VOICE_DECK_CHAT"
        const val EXTRA_URL = "url"
        const val EXTRA_DECK = "deck"
        private const val PREFS = DeckNotes.PREFS
        private const val KEY_URL = DeckNotes.KEY_URL
        private const val KEY_ASKED_PHOTOS = "asked_photos"
        /** How long the photo store must stay still before a screenshot is looked up. */
        private const val SHOT_SETTLE_MS = 500L
    }
}
