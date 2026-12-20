package io.github.hermesandroid

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.CancellationSignal
import android.os.Handler
import android.os.Looper
import android.os.Process
import android.content.pm.PackageManager
import android.webkit.MimeTypeMap
import java.util.concurrent.Executors
import android.os.PowerManager
import android.provider.Settings
import android.util.Log
import android.view.View
import android.widget.FrameLayout
import android.webkit.ConsoleMessage
import android.webkit.CookieManager

import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedDispatcher
import androidx.activity.OnBackPressedDispatcherOwner
import androidx.activity.addCallback
import androidx.activity.setViewTreeOnBackPressedDispatcherOwner
import androidx.compose.ui.platform.ComposeView
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.ScriptHandler
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.util.UUID
import io.github.hermesandroid.ui.chat.HermesConnectedChatHost
import io.github.hermesandroid.ui.chat.IncomingShare
import io.github.hermesandroid.ui.theme.HermesTheme

class MainActivity : ComponentActivity() {

    private lateinit var root: FrameLayout
    private lateinit var chatView: ComposeView
    private lateinit var web: WebView
    private var activityResumed = false
    @Volatile private var loadedPort = 0
    @Volatile private var loadedShellPort = 0
    private var loadedStart = 0L
    private val bridgeNonce = UUID.randomUUID().toString()
    private lateinit var statusLabel: android.widget.TextView

    private class PendingFileChooser(
        val callback: ValueCallback<Array<Uri>>,
        val port: Int,
        val startedAt: Long,
        val multiple: Boolean,
    ) {
        val cancellation = CancellationSignal()
        var timeout: Runnable? = null
    }

    private var fileChooser: PendingFileChooser? = null
    private var pickerLaunched = false
    private var authenticatedPageReady = false
    private var cookieInstalled = false
    private val mainHandler = Handler(Looper.getMainLooper())
    private val fileReader = Executors.newSingleThreadExecutor()
    @Volatile private var sharedText: String = ""
    @Volatile private var sharedTextGeneration = 0L
    private val sharedTextLock = Any()
    private var pendingAgentJobId: String? = null
    @Volatile private var shellPageReady = false
    private var bridgePort = 0
    private var dashboardScriptPort = 0
    private var dashboardScriptHandler: ScriptHandler? = null
    private val nativeBridge = Bridge()
    private val nativeCapabilityBoundary = NativeCapabilityBoundary.shared
    private var chatConnection: NativeChatConnection? = null
    private lateinit var chatAttachmentHost: AndroidChatAttachmentHost
    private var consoleVisible = false

    // GONE keeps the chat composition alive. Keep its BackHandlers off the console's path.
    private val chatBackOwner = object : OnBackPressedDispatcherOwner {
        override val lifecycle get() = this@MainActivity.lifecycle
        override val onBackPressedDispatcher = OnBackPressedDispatcher { moveTaskToBack(true) }
    }

    private val runtimeListener: (HermesRuntime.Snapshot) -> Unit = {
        runOnUiThread {
            if (!isFinishing && !isDestroyed) renderRuntime()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        NativeComposerDraftStore.install(this)

        val connection = NativeChatConnection.bind().also { it.start() }
        chatConnection = connection
        chatAttachmentHost = AndroidChatAttachmentHost(this)
        chatView = ComposeView(this).apply {
            setViewTreeOnBackPressedDispatcherOwner(chatBackOwner)
            setContent {
                HermesTheme {
                    HermesConnectedChatHost(
                        connectionHost = connection,
                        onOpenConsole = ::showConsoleRoute,
                        attachmentHost = chatAttachmentHost,
                        onOpenSessions = ::showSessionsRoute,
                    )
                }
            }
        }
        statusLabel = android.widget.TextView(this).apply {
            gravity = android.view.Gravity.CENTER
            textSize = STATUS_TEXT_SIZE_SP
            accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
            setPadding(24, 24, 24, 24)
            visibility = View.GONE
        }
        // Compose rescales in place with the live chat connection. Re-resolve the platform label's sp too.
        addOnConfigurationChangedListener { statusLabel.textSize = STATUS_TEXT_SIZE_SP }
        root = FrameLayout(this).apply {
            addView(chatView, -1, -1)
            addView(statusLabel, -1, -1)
        }
        setContentView(root)
        showChatRoute()
        onBackPressedDispatcher.addCallback(this) {
            if (consoleVisible) {
                handleConsoleBack()
            } else {
                chatBackOwner.onBackPressedDispatcher.onBackPressed()
            }
        }
        requestNotificationPermission()

        HermesRuntime.addListener(runtimeListener)
        val autoStart = Prefs.autoStart(this)
        HermesService.recoverPersistedRuntimeJobs(this, autoStart)
        if (autoStart) {
            HermesService.send(this, HermesService.ACTION_START)
        }
        handleIntent(intent)
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun createConsoleWebView() {
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        web = WebView(this)
        web.setBackgroundColor(Color.parseColor("#F5F4EF"))
        web.visibility = View.GONE
        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = false
            allowContentAccess = true
            loadWithOverviewMode = true
            useWideViewPort = true
            builtInZoomControls = false
            textZoom = 100
            cacheMode = WebSettings.LOAD_DEFAULT
            userAgentString = "$userAgentString HermesAndroid/${BuildConfig.VERSION_NAME}"
        }

        web.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                if (isTrustedShellUrl(url)) {
                    shellPageReady = false
                    authenticatedPageReady = false
                } else if (!isDashboardUrl(url)) {
                    shellPageReady = false
                    authenticatedPageReady = false
                }
                finishFileChooser(null)
            }

            override fun onPageFinished(view: WebView, url: String?) {
                if (isTrustedShellUrl(url)) {
                    shellPageReady = cookieInstalled && statusLabel.visibility == android.view.View.GONE
                    authenticatedPageReady = shellPageReady && AssetServer.isLocal(view.url?.let(Uri::parse), loadedShellPort)
                    if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                        view.evaluateJavascript("window.hermesHistoryBridgeAvailable=false;", null)
                    }
                    if (shellPageReady && sharedText.isNotBlank()) {
                        view.evaluateJavascript("window.hermesShared && window.hermesShared()", null)
                    }
                    if (shellPageReady) {
                        pendingAgentJobId?.let { jobId ->
                            pendingAgentJobId = null
                            view.postDelayed({ dispatchAgentJob(jobId) }, 100L)
                        }
                        if (consoleVisible) {
                            view.evaluateJavascript("window.hermesOpenConsole && window.hermesOpenConsole()", null)
                        }
                    }
                }
            }

            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val path = request.url.path ?: ""
                if (!request.isForMainFrame && isShellOrigin(request.url) &&
                    (path == "/" || path == "/__android" || path == AssetServer.PREFIX ||
                        path == "${AssetServer.PREFIX}index.html")) {
                    return WebResourceResponse(
                        "text/plain", "utf-8", 403, "Forbidden",
                        mapOf("Cache-Control" to "no-store"), ByteArrayInputStream(ByteArray(0)),
                    )
                }
                return AssetServer.handle(this@MainActivity, request.url, loadedShellPort, request.requestHeaders)
                    ?: super.shouldInterceptRequest(view, request)
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                if (!request.isForMainFrame && isShellOrigin(url)) return true
                if (request.isForMainFrame && !isTrustedShellUrl(url.toString())) {
                    openExternal(url)
                    return true
                }
                if (AssetServer.isLocal(url, loadedShellPort) || isDashboardUrl(url.toString())) return false
                openExternal(url)
                return true
            }
        }

        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                view: WebView,
                callback: ValueCallback<Array<Uri>>,
                params: FileChooserParams,
            ): Boolean {
                // Return true even on rejection: we own and complete this callback once.
                if (view !== web || !canChooseFiles() || fileChooser != null || pickerLaunched) {
                    callback.onReceiveValue(null)
                    fileChooserError("请等待 Hermes 本地页面就绪，或先完成当前文件选择")
                    return true
                }
                if (params.mode != FileChooserParams.MODE_OPEN &&
                    params.mode != FileChooserParams.MODE_OPEN_MULTIPLE) {
                    callback.onReceiveValue(null)
                    fileChooserError("此文件选择模式暂不支持")
                    return true
                }
                val pending = PendingFileChooser(callback, loadedPort, loadedStart,
                    params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
                fileChooser = pending
                try {
                    // Preserve WebView's media/capture route instead of forcing it through SAF.
                    val chooserIntent = if (params.isCaptureEnabled) params.createIntent() else {
                        val types = FileChooserMimeTypes.normalize(params.acceptTypes) {
                            MimeTypeMap.getSingleton().getMimeTypeFromExtension(it)
                        }
                        Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                            addCategory(Intent.CATEGORY_OPENABLE)
                            type = if (types.size == 1) types[0] else "*/*"
                            if (types.size > 1) putExtra(Intent.EXTRA_MIME_TYPES, types)
                        }
                    }
                    chooserIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    chooserIntent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, pending.multiple)
                    try {
                        startActivityForResult(chooserIntent, REQUEST_FILES)
                    } catch (missing: ActivityNotFoundException) {
                        if (chooserIntent.action != Intent.ACTION_OPEN_DOCUMENT) throw missing
                        // Some vendor ROMs omit DocumentsUI but still provide GET_CONTENT.
                        chooserIntent.action = Intent.ACTION_GET_CONTENT
                        startActivityForResult(chooserIntent, REQUEST_FILES)
                    }
                    pickerLaunched = true
                } catch (_: RuntimeException) {
                    finishFileChooser(null)
                    fileChooserError("无法打开系统文件选择器，请检查是否已启用“文件”应用")
                }
                return true
            }

            override fun onConsoleMessage(message: ConsoleMessage): Boolean {
                Log.d("HermesWeb", "${message.sourceId()}:${message.lineNumber()} ${message.message()}")
                return true
            }
        }

        web.setDownloadListener { url, _, _, _, _ -> openExternal(Uri.parse(url)) }
        root.addView(web, root.indexOfChild(statusLabel), FrameLayout.LayoutParams(-1, -1))
    }

    private val nativeMessageListener = object : WebViewCompat.WebMessageListener {
        override fun onPostMessage(
            view: WebView,
            message: WebMessageCompat,
            sourceOrigin: Uri,
            isMainFrame: Boolean,
            replyProxy: JavaScriptReplyProxy,
        ) {
            handleNativeMessage(message.data, sourceOrigin, isMainFrame, replyProxy)
        }
    }

    private fun installNativeBridge(port: Int): Boolean {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            Log.e("HermesWeb", "当前 WebView 不支持安全的 WebMessageListener")
            return false
        }
        if (bridgePort == port) return true
        if (bridgePort != 0) WebViewCompat.removeWebMessageListener(web, BRIDGE_NAME)
        WebViewCompat.addWebMessageListener(
            web,
            BRIDGE_NAME,
            setOf("http://${AssetServer.SHELL_HOST}:$port"),
            nativeMessageListener,
        )
        bridgePort = port
        return true
    }

    private fun removeNativeBridge() {
        if (bridgePort != 0 && WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.removeWebMessageListener(web, BRIDGE_NAME)
        }
        bridgePort = 0
    }

    private fun handleNativeMessage(
        data: String?,
        sourceOrigin: Uri,
        isMainFrame: Boolean,
        replyProxy: JavaScriptReplyProxy,
    ) {
        val port = bridgePort
        if (!isMainFrame || sourceOrigin.toString() != "http://${AssetServer.SHELL_HOST}:$port") return
        val request = runCatching { JSONObject(data ?: "") }.getOrNull() ?: return
        val id = request.optString("id")
        val nonce = request.optString("nonce")
        if (id.isBlank() || nonce != bridgeNonce) return
        if (!shellPageReady) return
        val args = request.optJSONArray("args")
        val methodName = request.optString("method")
        val admission = nativeCapabilityBoundary.admit(methodName)
        if (!admission.admitted) {
            replyProxy.postMessage(JSONObject().put("id", id).put("value", JSONObject.NULL).toString())
            return
        }
        val result: Any? = when (methodName) {
            "start" -> { nativeBridge.start(nonce); true }
            "stop" -> { nativeBridge.stop(nonce); true }
            "restart" -> { nativeBridge.restart(nonce); true }
            "keepAwake" -> nativeBridge.keepAwake(nonce)
            "setKeepAwake" -> { nativeBridge.setKeepAwake(nonce, args?.optBoolean(0, false) ?: false); true }
            "autoStart" -> nativeBridge.autoStart(nonce)
            "setAutoStart" -> { nativeBridge.setAutoStart(nonce, args?.optBoolean(0, false) ?: false); true }
            "batteryOptimized" -> nativeBridge.batteryOptimized(nonce)
            "requestBatteryExemption" -> { nativeBridge.requestBatteryExemption(nonce); true }
            "openAppSettings" -> { nativeBridge.openAppSettings(nonce); true }
            "openExternal" -> { nativeBridge.openExternal(nonce, args?.optString(0, "") ?: ""); true }
            "copyText" -> { nativeBridge.copyText(nonce, args?.optString(0, "") ?: ""); true }
            "shareText" -> { nativeBridge.shareText(nonce, args?.optString(0, "") ?: ""); true }
            "takeSharedText" -> nativeBridge.takeSharedText(nonce)
            "clearSharedText" -> {
                nativeBridge.clearSharedText(nonce, args?.optLong(0, -1L) ?: -1L)
            }
            "toast" -> { nativeBridge.toast(nonce, args?.optString(0, "") ?: ""); true }
            "deviceInfo" -> nativeBridge.deviceInfo(nonce)
            "registerAgentJob" -> nativeBridge.registerAgentJob(
                nonce, args?.optString(0, "") ?: "", args?.optString(1, "") ?: "",
                args?.optString(2, "") ?: "", args?.optString(3, "") ?: "",
            )
            "activateAgentJob" -> nativeBridge.activateAgentJob(nonce, args?.optString(0, "") ?: "")
            "reconcileAgentJob" -> nativeBridge.reconcileAgentJob(nonce, args?.optString(0, "") ?: "")
            "bindAgentJob" -> nativeBridge.bindAgentJob(
                nonce, args?.optString(0, "") ?: "", args?.optString(1, "") ?: "",
                args?.optString(2, "") ?: "", args?.optString(3, "") ?: "", args?.optString(4, "") ?: "",
            )
            "scheduleAgentJob" -> nativeBridge.scheduleAgentJob(
                nonce,
                args?.optString(0, "") ?: "",
                args?.optString(1, "") ?: "",
                args?.optLong(2, 0L) ?: 0L,
                args?.optLong(3, 0L) ?: 0L,
            )
            "resumeAgentJob" -> nativeBridge.resumeAgentJob(nonce, args?.optString(0, "") ?: "")
            "pauseAgentJob" -> nativeBridge.pauseAgentJob(nonce, args?.optString(0, "") ?: "")
            "cancelAgentJob" -> nativeBridge.cancelAgentJob(nonce, args?.optString(0, "") ?: "")
            else -> null
        }
        replyProxy.postMessage(JSONObject().put("id", id).put("value", result ?: JSONObject.NULL).toString())
    }

    private fun installDashboardHistoryScript(port: Int) {
        if ((dashboardScriptPort == port && dashboardScriptHandler != null) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) return
        dashboardScriptHandler?.let { it.remove() }
        dashboardScriptHandler = null
        val parentOrigin = "http://${AssetServer.SHELL_HOST}:${AssetServer.SHELL_PORT}"
        val dashboardOrigin = "http://${AssetServer.SHELL_HOST}:$port"
        val localizationScript = runCatching {
            assets.open("ui/console-i18n.js").bufferedReader(Charsets.UTF_8).use { it.readText() }
        }.getOrDefault("")
        val script = ("""
            (function () {
              var parentOrigin = '$parentOrigin';
              var initialUrl = location.href;
              var routeHistory = false;
              function report() {
                try {
                  window.parent.postMessage({type: 'hermes-dashboard-history', canGoBack: routeHistory,
                    path: location.pathname + location.search + location.hash}, parentOrigin);
                } catch (_) {}
              }
              window.addEventListener('message', function (event) {
                if (event.origin !== parentOrigin || event.source !== window.parent || !event.data) return;
                if (event.data.type === 'hermes-dashboard-reload') {
                  location.reload();
                  return;
                }
                if (event.data.type === 'hermes-dashboard-set-locale' &&
                    (event.data.locale === 'zh' || event.data.locale === 'en')) {
                  try {
                    localStorage.setItem('hermes-lang', event.data.locale);
                  } catch (_) {}
                  if (typeof window.setLocale === 'function') window.setLocale(event.data.locale);
                  if (typeof window.applyLocaleToDOM === 'function') window.applyLocaleToDOM();
                  return;
                }
                if (event.data.type !== 'hermes-dashboard-back') return;
                history.back();
              });
              window.addEventListener('popstate', function () {
                routeHistory = location.href !== initialUrl;
                report();
              });
              window.addEventListener('load', report);
              var pushState = history.pushState;
              history.pushState = function () {
                var result = pushState.apply(this, arguments);
                routeHistory = true;
                report();
                return result;
              };
              var replaceState = history.replaceState;
              history.replaceState = function () {
                var result = replaceState.apply(this, arguments);
                report();
                return result;
              };
              report();
            })();
        """.trimIndent() + "\n" + localizationScript + "\n" + """
            document.addEventListener('DOMContentLoaded', function () {
              if (window.installConsoleI18n) window.installConsoleI18n(document);
            });
        """.trimIndent()).trimIndent()
        dashboardScriptHandler = WebViewCompat.addDocumentStartJavaScript(web, script, setOf(dashboardOrigin))
        dashboardScriptPort = port
    }

    private fun isShellOrigin(uri: Uri?): Boolean =
        uri != null && uri.scheme == "http" && uri.host == AssetServer.SHELL_HOST && uri.port == loadedShellPort

    private fun isTrustedShellUrl(url: String?): Boolean {
        val uri = url?.let(Uri::parse) ?: return false
        return isShellOrigin(uri) && (uri.path ?: "").startsWith(AssetServer.PREFIX)
    }

    private fun isDashboardUrl(url: String?): Boolean {
        val uri = url?.let(Uri::parse) ?: return false
        return uri.scheme == "http" && uri.host == AssetServer.SHELL_HOST && uri.port == loadedPort
    }

    private fun showChatRoute() {
        consoleVisible = false
        chatView.visibility = View.VISIBLE
        if (::web.isInitialized) web.visibility = View.GONE
        statusLabel.visibility = View.GONE
    }

    private fun showConsoleRoute() {
        consoleVisible = true
        chatView.visibility = View.GONE
        val snapshot = HermesRuntime.snapshot
        if (::web.isInitialized && snapshot.phase == HermesRuntime.Phase.RUNNING &&
            cookieInstalled && loadedStart == snapshot.startedAt && loadedPort == snapshot.port
        ) {
            statusLabel.visibility = View.GONE
            web.visibility = View.VISIBLE
            openOfficialConsole()
        } else {
            statusLabel.visibility = View.VISIBLE
            if (::web.isInitialized) web.visibility = View.INVISIBLE
            renderRuntime()
        }
    }

    /** Sessions stay inside native Compose; never hand this control to the WebView console route. */
    private fun showSessionsRoute() {
        showChatRoute()
    }

    private fun openOfficialConsole() {
        if (::web.isInitialized && shellPageReady) {
            web.evaluateJavascript("window.hermesOpenConsole && window.hermesOpenConsole()", null)
        }
    }

    private fun renderRuntime() {
        // The native host handles preparation. The console cannot authenticate before this gate.
        if (!::web.isInitialized) {
            if (!activityResumed) return
            val initial = HermesRuntime.snapshot
            if (initial.phase != HermesRuntime.Phase.RUNNING || initial.webCookie.isEmpty()) {
                if (consoleVisible) statusLabel.text = initial.message.ifBlank { "正在准备手机端 Hermes…" }
                return
            }
            createConsoleWebView()
        }
        // Provider startup can be slow; authenticate only against the current generation.
        val s = HermesRuntime.snapshot
        if (s.port != loadedPort || s.startedAt != loadedStart ||
            s.phase != HermesRuntime.Phase.RUNNING || s.webCookie.isEmpty()) cookieInstalled = false
        if (s.phase != HermesRuntime.Phase.RUNNING || s.webCookie.isEmpty()) {
            removeNativeBridge()
            shellPageReady = false
            authenticatedPageReady = false
            finishFileChooser(null)
            if (loadedPort != 0) web.loadUrl("about:blank")
            loadedPort = 0
            loadedShellPort = 0
            loadedStart = 0L
            statusLabel.text = s.message.ifBlank { "正在准备手机端 Hermes…" }
            statusLabel.visibility = if (consoleVisible) View.VISIBLE else View.GONE
            web.visibility = if (consoleVisible) View.INVISIBLE else View.GONE
            return
        }
        if (loadedPort == s.port && loadedStart == s.startedAt) return
        statusLabel.text = "正在连接 Hermes 控制台…"
        authenticatedPageReady = false
        shellPageReady = false
        finishFileChooser(null)
        if (!installNativeBridge(AssetServer.SHELL_PORT)) {
            loadedPort = 0
            loadedShellPort = 0
            loadedStart = 0L
            statusLabel.text = "当前系统 WebView 不支持安全桥接，请更新 Android System WebView。"
            statusLabel.visibility = if (consoleVisible) View.VISIBLE else View.GONE
            web.visibility = if (consoleVisible) View.INVISIBLE else View.GONE
            return
        }
        loadedPort = s.port
        loadedShellPort = AssetServer.SHELL_PORT
        installDashboardHistoryScript(s.port)
        loadedStart = s.startedAt
        val origin = "http://${AssetServer.SHELL_HOST}:${AssetServer.SHELL_PORT}/"
        val dashboardOrigin = "http://${AssetServer.SHELL_HOST}:${s.port}/"
        val shellUrl = origin + "__android/?bridge=" + Uri.encode(bridgeNonce)
        CookieManager.getInstance().setCookie(origin, s.webCookie) { accepted ->
            if (isDestroyed || loadedStart != s.startedAt || loadedPort != s.port) return@setCookie
            if (!accepted) {
                statusLabel.text = "无法建立 Hermes 本地会话，请重开应用。"
                return@setCookie
            }
            CookieManager.getInstance().setCookie(dashboardOrigin, s.webCookie) { dashboardAccepted ->
                if (isDestroyed || loadedStart != s.startedAt || loadedPort != s.port) return@setCookie
                if (!dashboardAccepted) {
                    statusLabel.text = "无法建立 Hermes 控制台会话，请重开应用。"
                    return@setCookie
                }
                cookieInstalled = true
                statusLabel.visibility = android.view.View.GONE
                web.visibility = if (consoleVisible) View.VISIBLE else View.GONE
                web.loadUrl(shellUrl)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleIntent(intent)
    }

    private fun handleIntent(intent: Intent?) {
        intent?.getStringExtra(EXTRA_JOB_ID)?.takeIf { it.isNotBlank() }?.let { jobId ->
            pendingAgentJobId = jobId
            if (authenticatedPageReady) dispatchAgentJob(jobId)
        }
        if (intent?.action == Intent.ACTION_SEND) {
            val text = intent.getStringExtra(Intent.EXTRA_TEXT)?.takeIf { it.isNotBlank() }
            val uri = intent.getParcelableExtra<Uri>(Intent.EXTRA_STREAM)
            val mime = intent.type
            if (uri != null || (text != null && mime == "text/plain")) {
                chatAttachmentHost.deliverIncomingShare(IncomingShare(text, uri?.toString(), mime))
            } else {
                fileChooserError("收到的分享内容为空或不受支持")
            }
        }
    }

    private fun dispatchAgentJob(jobId: String) {
        if (!::web.isInitialized) return
        val quoted = JSONObject.quote(jobId)
        web.evaluateJavascript("window.hermesAgentJob && window.hermesAgentJob($quoted)", null)
    }

    private fun requestNotificationPermission() {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
        }
    }

    override fun onStart() {
        super.onStart()
        HermesRuntime.update { it.copy(appVisible = true) }
    }

    override fun onStop() {
        HermesRuntime.update { it.copy(appVisible = false) }
        super.onStop()
    }

    private fun handleConsoleBack() {
        if (!::web.isInitialized) {
            showChatRoute()
            return
        }
        web.evaluateJavascript("(window.hermesBack && window.hermesBack()) ? 'handled' : ''") { result ->
            if (!consoleVisible || isFinishing || isDestroyed) return@evaluateJavascript
            if (result?.contains("handled") == true) return@evaluateJavascript
            if (web.canGoBack()) {
                web.goBack()
            } else {
                showChatRoute()
            }
        }
    }

    private fun canChooseFiles(): Boolean {
        val runtime = HermesRuntime.snapshot
        return !isFinishing && !isDestroyed && cookieInstalled && authenticatedPageReady &&
            runtime.phase == HermesRuntime.Phase.RUNNING && runtime.webCookie.isNotEmpty() &&
            runtime.port == loadedPort && runtime.startedAt == loadedStart &&
            AssetServer.isLocal(web.url?.let(Uri::parse), loadedShellPort)
    }

    private fun fileChooserError(message: String) {
        // Never log selected names, URIs, provider exceptions, or authentication data.
        Log.w("HermesFiles", message)
        if (!isFinishing && !isDestroyed) Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    }

    private fun finishFileChooser(uris: Array<Uri>?) {
        val pending = fileChooser ?: return
        fileChooser = null
        pending.timeout?.let(mainHandler::removeCallbacks)
        pending.cancellation.cancel()
        pending.callback.onReceiveValue(uris)
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (::chatAttachmentHost.isInitialized && chatAttachmentHost.onActivityResult(requestCode, resultCode, data)) return
        if (requestCode != REQUEST_FILES) {
            @Suppress("DEPRECATION")
            super.onActivityResult(requestCode, resultCode, data)
            return
        }
        pickerLaunched = false
        val pending = fileChooser ?: return
        if (resultCode != RESULT_OK || !canChooseFiles() || pending.port != loadedPort ||
            pending.startedAt != loadedStart) {
            finishFileChooser(null)
            return
        }
        try {
            val uris = linkedSetOf<Uri>()
            data?.data?.let(uris::add)
            data?.clipData?.let { clip ->
                for (i in 0 until clip.itemCount) uris.add(clip.getItemAt(i).uri)
            }
            if (uris.isEmpty() || (!pending.multiple && uris.size != 1)) {
                finishFileChooser(null)
                fileChooserError("未收到有效文件，请重新选择")
                return
            }
            val selected = uris.toTypedArray()
            val timeout = Runnable {
                if (fileChooser === pending) {
                    finishFileChooser(null)
                    fileChooserError("读取文件超时；云端文件请先下载到本机后重试")
                }
            }
            pending.timeout = timeout
            mainHandler.postDelayed(timeout, 60_000L)
            fileReader.execute {
                val readable = try {
                    selected.forEach { uri ->
                        require(uri.scheme == "content" && !uri.authority.isNullOrBlank())
                        val provider = packageManager.resolveContentProvider(uri.authority!!, 0)
                        require(provider != null && provider.applicationInfo.uid != applicationInfo.uid)
                        require(checkUriPermission(uri, Process.myPid(), Process.myUid(),
                            Intent.FLAG_GRANT_READ_URI_PERMISSION) == PackageManager.PERMISSION_GRANTED)
                        pending.cancellation.throwIfCanceled()
                        // Probe actual bytes off the UI thread, including cloud hydration.
                        val descriptor = contentResolver.openAssetFileDescriptor(uri, "r", pending.cancellation)
                            ?: throw java.io.IOException("Missing document stream")
                        descriptor.use { asset ->
                            asset.createInputStream().use { stream ->
                                pending.cancellation.setOnCancelListener {
                                    try { stream.close() } catch (_: java.io.IOException) { }
                                }
                                try {
                                    pending.cancellation.throwIfCanceled()
                                    stream.read()
                                } finally {
                                    pending.cancellation.setOnCancelListener(null)
                                }
                            }
                        }
                    }
                    true
                } catch (_: Exception) {
                    false
                }
                mainHandler.post {
                    if (fileChooser === pending) {
                        if (readable && canChooseFiles() && pending.port == loadedPort &&
                            pending.startedAt == loadedStart) {
                            // Activity read grants last through WebView's upload. Do not
                            // persist grants or copy here; the upload endpoint owns the copy.
                            finishFileChooser(selected)
                        } else {
                            finishFileChooser(null)
                            fileChooserError("无法读取所选文件；请从系统“文件”重新选择，云端文件可先下载到本机")
                        }
                    }
                }
            }
        } catch (_: RuntimeException) {
            finishFileChooser(null)
            fileChooserError("文件选择结果无效，请重新选择")
        }
    }

    override fun onResume() {
        super.onResume()
        activityResumed = true
        if (!::web.isInitialized) {
            renderRuntime()
            return
        }
        web.onResume()
        web.evaluateJavascript("window.hermesResume && window.hermesResume()", null)
    }

    override fun onPause() {
        activityResumed = false
        if (::web.isInitialized) web.onPause()
        super.onPause()
    }

    override fun onDestroy() {
        chatConnection?.close()
        chatConnection = null
        if (::chatAttachmentHost.isInitialized) chatAttachmentHost.cancel()
        HermesRuntime.removeListener(runtimeListener)
        dashboardScriptHandler?.let { it.remove() }
        dashboardScriptHandler = null
        authenticatedPageReady = false
        finishFileChooser(null)
        mainHandler.removeCallbacksAndMessages(null)
        fileReader.shutdownNow()
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }

    private fun openExternal(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (_: ActivityNotFoundException) {
            Toast.makeText(this, "没有可以打开此链接的应用", Toast.LENGTH_SHORT).show()
        }
    }

    private fun bridgeAuthorized(nonce: String): Boolean {
        return nonce == bridgeNonce && shellPageReady
    }

    /** Controls for the bundled mobile shell. Every call carries a per-activity nonce. */
    inner class Bridge {

        fun start(nonce: String) {
            if (bridgeAuthorized(nonce)) HermesService.send(this@MainActivity, HermesService.ACTION_START)
        }


        fun stop(nonce: String) {
            if (bridgeAuthorized(nonce)) HermesService.send(this@MainActivity, HermesService.ACTION_STOP)
        }


        fun restart(nonce: String) {
            if (bridgeAuthorized(nonce)) HermesService.send(this@MainActivity, HermesService.ACTION_RESTART)
        }


        fun keepAwake(nonce: String): Boolean = bridgeAuthorized(nonce) && Prefs.keepAwake(this@MainActivity)


        fun setKeepAwake(nonce: String, value: Boolean) {
            if (bridgeAuthorized(nonce)) Prefs.setKeepAwake(this@MainActivity, value)
        }


        fun autoStart(nonce: String): Boolean = bridgeAuthorized(nonce) && Prefs.autoStart(this@MainActivity)


        fun setAutoStart(nonce: String, value: Boolean) {
            if (bridgeAuthorized(nonce)) Prefs.setAutoStart(this@MainActivity, value)
        }


        fun batteryOptimized(nonce: String): Boolean {
            if (!bridgeAuthorized(nonce)) return false
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            return !pm.isIgnoringBatteryOptimizations(packageName)
        }

        @SuppressLint("BatteryLife")

        fun requestBatteryExemption(nonce: String) {
            if (!bridgeAuthorized(nonce)) return
            runOnUiThread {
                try {
                    startActivity(
                        Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")),
                    )
                } catch (_: ActivityNotFoundException) {
                    startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
                }
            }
        }


        fun openAppSettings(nonce: String) {
            if (!bridgeAuthorized(nonce)) return
            runOnUiThread {
                startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")))
            }
        }


        fun openExternal(nonce: String, url: String) {
            if (!bridgeAuthorized(nonce)) return
            val uri = Uri.parse(url)
            if (uri.scheme == "http" || uri.scheme == "https") runOnUiThread { this@MainActivity.openExternal(uri) }
        }


        fun copyText(nonce: String, text: String) {
            if (!bridgeAuthorized(nonce)) return
            runOnUiThread {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText("Hermes", text))
                Toast.makeText(this@MainActivity, "已复制", Toast.LENGTH_SHORT).show()
            }
        }


        fun shareText(nonce: String, text: String) {
            if (!bridgeAuthorized(nonce)) return
            runOnUiThread {
                val send = Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, text)
                startActivity(Intent.createChooser(send, "分享"))
            }
        }


        fun takeSharedText(nonce: String): JSONObject {
            return if (bridgeAuthorized(nonce)) {
                synchronized(sharedTextLock) {
                    JSONObject().put("text", sharedText).put("generation", sharedTextGeneration)
                }
            } else JSONObject().put("text", "").put("generation", -1)
        }

        fun clearSharedText(nonce: String, generation: Long): Boolean {
            if (!bridgeAuthorized(nonce)) return false
            return synchronized(sharedTextLock) {
                val matches = generation == sharedTextGeneration
                if (matches) sharedText = ""
                matches
            }
        }


        fun toast(nonce: String, text: String) {
            if (bridgeAuthorized(nonce)) runOnUiThread { Toast.makeText(this@MainActivity, text, Toast.LENGTH_SHORT).show() }
        }


        fun deviceInfo(nonce: String): String = if (bridgeAuthorized(nonce)) {
            "Android ${Build.VERSION.RELEASE} (API ${Build.VERSION.SDK_INT}) · ${Build.MANUFACTURER} ${Build.MODEL}"
        } else ""

        fun registerAgentJob(
            nonce: String,
            sessionId: String,
            prompt: String,
            goalContinuationId: String,
            operationToken: String,
        ): String = if (bridgeAuthorized(nonce)) AgentJobCoordinator.registerUiJob(
            sessionId,
            prompt,
            goalContinuationId.takeIf { it.isNotBlank() },
            operationToken.takeIf { it.isNotBlank() },
        ) else ""

        fun activateAgentJob(nonce: String, jobId: String): Boolean =
            bridgeAuthorized(nonce) && AgentJobCoordinator.activateJob(jobId)

        fun reconcileAgentJob(nonce: String, operationToken: String): String =
            if (bridgeAuthorized(nonce)) AgentJobCoordinator.reconcileUiJob(operationToken) else ""

        fun bindAgentJob(
            nonce: String,
            jobId: String,
            streamId: String,
            runId: String,
            mirrorToken: String,
            executionGeneration: String,
        ): Boolean = bridgeAuthorized(nonce) && AgentJobCoordinator.bindUiStream(
            jobId,
            streamId,
            runId.takeIf { it.isNotBlank() },
            mirrorToken.takeIf { it.isNotBlank() },
            executionGeneration.takeIf { it.isNotBlank() },
        )

        fun scheduleAgentJob(
            nonce: String,
            sessionId: String,
            prompt: String,
            delayMs: Long,
            intervalMs: Long,
        ): String = if (bridgeAuthorized(nonce)) AgentJobCoordinator.scheduleNativeJob(
            sessionId = sessionId,
            prompt = prompt,
            delayMs = delayMs,
            intervalMs = intervalMs.takeIf { it > 0L },
        ) else ""

        fun resumeAgentJob(nonce: String, jobId: String): Boolean =
            bridgeAuthorized(nonce) && AgentJobCoordinator.resumeJob(jobId)

        fun pauseAgentJob(nonce: String, jobId: String): Boolean =
            bridgeAuthorized(nonce) && AgentJobCoordinator.pauseJob(jobId)

        fun cancelAgentJob(nonce: String, jobId: String): Boolean =
            bridgeAuthorized(nonce) && AgentJobCoordinator.cancelJob(jobId)
    }

    companion object {
        private const val STATUS_TEXT_SIZE_SP = 16f
        private const val REQUEST_FILES = 7001
        private const val REQUEST_NOTIFICATIONS = 7002
        const val EXTRA_JOB_ID = "hermes_agent_job_id"
        private const val BRIDGE_NAME = "HermesAndroid"
    }
}
