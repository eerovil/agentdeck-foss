package net.agentdeck.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.text.InputType
import android.util.Log
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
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
 * renderer still stops serving the microphone, voice_mode.js notices the stall
 * and pauses. The page knows nothing of the app: there is no bridge.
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
    private var closed = false
    private var pendingAudio: PermissionRequest? = null
    private var pendingFiles: ValueCallback<Array<Uri>>? = null
    private var pageFailed = false

    /** The "notifications are off" message is shown once per run, not on every return. */
    private var toldNotesOff = false

    /** Page loads so far, for the log line a live check reads. */
    private var loads = 0

    /** When the renderer last died: a second death soon after stops reloading. */
    private var lastRendererDeath = 0L

    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName?, binder: IBinder?) {
            val s = (binder as KeepAliveService.Local).service
            service = s
            s.onCloseRequested = { closeApp() }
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

    private val askNotes = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        service?.reapply()
    }

    private val pickFiles = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val callback = pendingFiles
        pendingFiles = null
        callback?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data))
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
        KeepAliveService.start(this)
        bindService(Intent(this, KeepAliveService::class.java), connection, Context.BIND_AUTO_CREATE)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            askNotes.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val view = web
                // Back past the first page leaves the app open in the background,
                // so coming back shows the same page with no reload.
                if (view != null && view.canGoBack()) view.goBack() else moveTaskToBack(true)
            }
        })
        newWebView().loadUrl(deckUrl())
        handleIntent(intent)
    }

    /** The notification's or the launcher shortcut's Change address. */
    private fun handleIntent(intent: Intent?) {
        if (intent?.action == ACTION_CHANGE_ADDRESS) askAddress()
    }

    override fun onResume() {
        super.onResume()
        // A microphone type Android refused from the background, or one held back
        // while notifications were off, can be taken now.
        service?.reapply()
        tellIfNotesOff()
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
        return view
    }

    private fun dropWebView() {
        val view = web ?: return
        web = null
        root.removeView(view)
        view.destroy()
    }

    /** Close: the page first, so it stops recording, then the service, then the app. */
    private fun closeApp(finishing: Boolean = true) {
        if (closed) return
        closed = true
        dropWebView()
        service?.onCloseRequested = null
        service = null
        try {
            unbindService(connection)
        } catch (e: IllegalArgumentException) {
            // Not bound yet.
        }
        stopService(Intent(this, KeepAliveService::class.java))
        if (finishing) finishAndRemoveTask()
    }

    private fun deckUrl(): String =
        getSharedPreferences(PREFS, MODE_PRIVATE).getString(KEY_URL, null) ?: BuildConfig.DECK_URL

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
                web?.loadUrl(deckUrl())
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
            // One line per page load: how a live check tells a reopen from a reload.
            loads += 1
            Log.i(TAG, "page load $loads")
        }

        override fun onPageFinished(view: WebView, url: String?) {
            if (view === web && !pageFailed) hideError()
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (!request.isForMainFrame || view !== web) return
            pageFailed = true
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
                pickFiles.launch(params.createIntent())
                true
            } catch (e: Exception) {
                pendingFiles = null
                false
            }
        }
    }

    companion object {
        private const val TAG = "AgentDeck"
        private const val RENDERER_RETRY_MS = 60_000L
        const val ACTION_CHANGE_ADDRESS = "net.agentdeck.app.CHANGE_ADDRESS"
        private const val PREFS = "deck"
        private const val KEY_URL = "url"
    }
}
