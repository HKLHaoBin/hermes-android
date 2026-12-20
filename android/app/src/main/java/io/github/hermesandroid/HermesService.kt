package io.github.hermesandroid

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.ServerSocket
import java.net.URL
import java.security.SecureRandom
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors
import android.util.Base64
import kotlin.concurrent.thread

/**
 * Foreground service that owns the Hermes runtime process: unpacks the payload on
 * first run, starts `hermes dashboard` on 127.0.0.1, pumps its log, and stops the
 * whole process tree on request.
 */
class HermesService : Service() {

    private var worker: Thread? = null
    private val initialLaunch = InitialRuntimeLaunch()
    @Volatile private var process: java.lang.Process? = null
    @Volatile private var pid: Int = 0
    @Volatile private var stopping = false
    @Volatile private var teardownInProgress = false
    @Volatile private var restartPending = false
    @Volatile private var lifecycleGeneration = 0L
    private var latestStartId = 0
    @Volatile private var destroyed = false
    private val mainHandler = Handler(Looper.getMainLooper())
    private val processLock = Any()
    private var serviceGeneration = 0L
    private var wakeLock: PowerManager.WakeLock? = null
    private val crashTimes = java.util.concurrent.CopyOnWriteArrayList<Long>()
    private val runtimeJobs by lazy { RuntimeJobLedger(applicationContext) }
    private data class PendingJobControl(val action: String, val jobId: String, val generation: Long, val sequence: Long)
    private val pendingJobControls = mutableMapOf<String, PendingJobControl>()
    private val latestJobControlSequences = mutableMapOf<String, Long>()
    private var nextJobControlSequence = 0L

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForeground(NOTIFICATION_ID, notification())
        val action = intent?.action ?: ACTION_START
        val jobId = intent?.getStringExtra(EXTRA_JOB_ID)
        val runtimeCommand = action == ACTION_START || action == ACTION_STOP || action == ACTION_RESTART
        val generation = synchronized(this) {
            latestStartId = startId
            initialLaunch.record(action, jobId)
            if (runtimeCommand) lifecycleGeneration += 1L
            if (action == ACTION_STOP || action == ACTION_RESTART) stopping = true
            if (action == ACTION_START && restartPending) stopping = true
            if ((action == ACTION_PAUSE_JOB || action == ACTION_CANCEL_JOB) && !jobId.isNullOrBlank()) {
                val controlJobId = jobId
                latestJobControlSequences[controlJobId] = ++nextJobControlSequence
                pendingJobControls.remove(controlJobId)
            }
            lifecycleGeneration
        }
        lifecycleCommands.execute {
            if (destroyed || !isCurrentProcessGeneration()) return@execute
            // Resume must wait for a live runtime: it reconciles the exact remote
            // owner over HTTP. Pause/cancel are durable ledger operations and are
            // applied immediately below, because deferring them in instance memory
            // could drop an explicit cancel when a STOP/RESTART advances the
            // generation or the process dies, letting the job run later.
            if (action == ACTION_RESUME_JOB && HermesRuntime.snapshot.phase != HermesRuntime.Phase.RUNNING) {
                deferJobControlUntilRuntimeReady(action, jobId, generation)
                return@execute
            }
            // Job controls remain ordered even if a later runtime command supersedes launch.
            when (action) {
                ACTION_RESUME_JOB -> jobId?.let { AgentJobCoordinator.resumeJob(it) }
                ACTION_PAUSE_JOB -> jobId?.let { AgentJobCoordinator.pauseJob(it) }
                ACTION_CANCEL_JOB -> jobId?.let { AgentJobCoordinator.cancelJob(it) }
            }
            if (generation != lifecycleGeneration) return@execute
            when (action) {
                ACTION_STOP -> requestTeardown(false, startId, generation)
                ACTION_RESTART -> requestTeardown(true, startId, generation)
                else -> {
                    // An alarm/control can arrive after STOP but cannot revoke it.
                    if (!runtimeCommand && stopping) {
                        finishStop(startId, generation)
                        return@execute
                    }
                    // A pause/cancel already applied durably above must not launch the
                    // runtime merely to satisfy its notification action.
                    if ((action == ACTION_PAUSE_JOB || action == ACTION_CANCEL_JOB)
                        && HermesRuntime.snapshot.phase != HermesRuntime.Phase.RUNNING) return@execute
                    // A newer START owns a pending STOP's cleanup; never clear stopping
                    // while an older worker can still install or launch a process.
                    if (stopping) stopRuntime()
                    synchronized(this) {
                        if (!destroyed && generation == lifecycleGeneration) {
                            stopping = false
                            launch()
                        }
                    }
                }
            }
        }
        return if (action == ACTION_STOP) START_NOT_STICKY else START_STICKY
    }

    private fun deferJobControlUntilRuntimeReady(
        action: String,
        jobId: String?,
        generation: Long,
    ) {
        if (jobId.isNullOrBlank()) return
        if (generation != lifecycleGeneration || destroyed) return
        // Notification actions must not call resume/cancel against a stopped
        // runtime. Launch first; the persisted job remains in custody until the
        // runtime reaches RUNNING and the exact action is replayed.
        synchronized(this) {
            if (generation != lifecycleGeneration || destroyed) return
            val sequence = ++nextJobControlSequence
            latestJobControlSequences[jobId] = sequence
            pendingJobControls[jobId] = PendingJobControl(action, jobId, generation, sequence)
            if (stopping) stopping = false
            launch()
        }
    }

    override fun onDestroy() {
        synchronized(this) {
            destroyed = true
            lifecycleGeneration += 1L
            stopping = true
        }
        HermesRuntime.removeListener(notifier)
        lifecycleCommands.execute {
            if (isCurrentProcessGeneration()) {
                stopRuntime()
                runCatching { AgentJobCoordinator.onServiceDestroyed() }
                synchronized(PROCESS_LIFECYCLE_LOCK) {
                    ACTIVE_PROCESS_LIFECYCLE = 0L
                    if (activeService === this) activeService = null
                }
            }
            releaseWakeLock()
        }
        super.onDestroy()
    }

    private val notifier: (HermesRuntime.Snapshot) -> Unit = { updateNotification() }

    override fun onCreate() {
        super.onCreate()
        lifecycleCommands.execute {
            if (destroyed) return@execute
            // Initialization shares a lock with persisted job recovery. Never wait for it on the UI thread.
            AgentJobCoordinator.initialize(this)
            // Ownership extends through asynchronous destruction. Drain a predecessor
            // even when its onDestroy callback has not been delivered yet.
            activeService?.takeIf { it !== this }?.let { previous ->
                previous.stopping = true
                previous.stopRuntime()
                runCatching { AgentJobCoordinator.onServiceDestroyed() }
                previous.releaseWakeLock()
            }
            synchronized(PROCESS_LIFECYCLE_LOCK) {
                serviceGeneration = ++PROCESS_LIFECYCLE_COUNTER
                ACTIVE_PROCESS_LIFECYCLE = serviceGeneration
                activeService = this
            }
            ProcUtil.sweep(PayloadInstaller(this).root.absolutePath)
            runCatching { AgentJobCoordinator.recoverAfterProcessDeath(this) }
            runCatching { runtimeJobs.recover() }
        }
        HermesRuntime.addListener(notifier)
    }

    @Synchronized
    private fun launch() {
        if (destroyed || teardownInProgress || !isCurrentProcessGeneration()) return
        if (worker?.isAlive == true) return
        stopping = false
        restartPending = false
        worker = thread(name = "hermes-runtime") { runRuntime() }
    }

    /** Called only by the process-wide serial command executor, never the main thread. */
    private fun requestTeardown(restart: Boolean, startId: Int, generation: Long) {
        if (destroyed || generation != lifecycleGeneration || !isCurrentProcessGeneration()) return
        teardownInProgress = true
        try {
            stopRuntime()

        } finally {
            teardownInProgress = false
        }
        if (restart) {
            synchronized(this) {
                if (!destroyed && generation == lifecycleGeneration) {
                    crashTimes.clear()
                    stopping = false
                    launch()
                }
            }
        } else finishStop(startId, generation)
    }

    private fun finishStop(startId: Int, generation: Long) {
        mainHandler.post {
            synchronized(this) {
                if (!destroyed && stopping && !teardownInProgress && worker?.isAlive != true &&
                    generation == lifecycleGeneration && isCurrentProcessGeneration()) {
                    if (stopSelfResult(maxOf(startId, latestStartId))) stopForegroundCompat()
                }
            }
        }
    }

    private fun runRuntime() {
        if (!isWorkerActive()) return
        val installer = PayloadInstaller(this)
        var readyFile: File? = null
        try {
            // A real retry can spend time opening the ledger before it ever touches the payload.
            HermesRuntime.update { if (isWorkerActive()) it.forRuntimeLaunch() else it }
            if (!isWorkerActive()) return
            val createdRuntimeJob = runtimeJobs.begin()
            if (!isWorkerActive()) {
                runCatching { runtimeJobs.cancel() }
                return
            }
            publishRuntimeJob(createdRuntimeJob)
            if (!installer.hasPayload()) {
                fail("这个安装包没有内置 Hermes 运行时（构建时缺少 payload）")
                return
            }
            val manifest = installer.manifest()
            val payloadId = manifest.getString("payload_id")
            if (!isWorkerActive()) return
            runtimeJobs.attachRuntimeId(payloadId)?.let(::publishRuntimeJob)
            HermesRuntime.update { it.copy(payloadId = payloadId, exitCode = null) }

            val swept = ProcUtil.sweep(installer.root.absolutePath)
            if (swept > 0) log("清理了 $swept 个残留进程")

            if (installer.needsInstall(manifest)) {
                val need = manifest.optLong("total_bytes", 0L) + 200L * 1024 * 1024
                val free = filesDir.usableSpace
                if (free in 1 until need) {
                    fail("存储空间不足：需要约 ${need / 1_000_000} MB，当前可用 ${free / 1_000_000} MB")
                    return
                }
                if (!isWorkerActive()) return
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.INSTALLING, progress = 0f, message = "正在准备 Hermes 运行环境…") }
                installer.install(
                    manifest = manifest,
                    progress = { p, label ->
                        if (isWorkerActive()) HermesRuntime.update { it.copy(progress = p, message = label) }
                    },
                    shouldContinue = { isWorkerActive() },
                )
                log("运行环境已安装：$payloadId")
            }
            if (stopping) {
                runtimeJobs.cancel()
                publishRuntimeJob(runtimeJobs.current())
                return
            }

            try {
                RuntimeEnv.installConsoleThemes(this)
            } catch (e: Exception) {
                log("控制台主题写入失败：${e.message}")
            }
            val port = choosePort(Prefs.port(this))
            val token = newToken()
            if (!isWorkerActive()) return
            HermesRuntime.update {
                it.copy(phase = HermesRuntime.Phase.STARTING, progress = -1f, port = port, token = token, webCookie = "",
                    message = "正在启动 Hermes…", startedAt = System.currentTimeMillis())
            }
            acquireWakeLock()

            val cmd = RuntimeEnv.command(installer.root, manifest, port)
            val pb = ProcessBuilder(cmd)
                .directory(RuntimeEnv.home(this))
                .redirectErrorStream(true)
            val env = pb.environment()
            RuntimeEnv.SCRUB.forEach { env.remove(it) }
            env.putAll(RuntimeEnv.environment(this, installer.root, manifest, token))
            val ready = File(cacheDir, "webui-$token.ready")
            readyFile = ready
            env["HERMES_ANDROID_READY"] = ready.absolutePath
            env["HERMES_WEBUI_HOST"] = "127.0.0.1"
            env["HERMES_WEBUI_PORT"] = port.toString()
            env["HERMES_WEBUI_AGENT_DIR"] = env.getValue("HERMES_PYTHON_SRC_ROOT")
            env["HERMES_WEBUI_PASSWORD"] = token
            env["HERMES_ANDROID_WEBVIEW"] = "1"
            env["HERMES_WEBUI_ALLOWED_ORIGINS"] = "http://${AssetServer.SHELL_HOST}:${AssetServer.SHELL_PORT}"
            env.remove("HERMES_DASHBOARD_SESSION_TOKEN")
            log("启动：Hermes WebUI，手机本地端口 $port")
            val proc = synchronized(processLock) {
                if (!isWorkerActive()) return
                pid = 0
                pb.start().also { process = it }
            }
            val childPid = ProcUtil.findChild(cmd[0]) ?: 0
            synchronized(processLock) {
                if (process === proc && isWorkerActive()) pid = childPid
            }
            if (isCurrentProcessGeneration()) HermesRuntime.update { it.copy(pid = pid) }
            val pump = thread(name = "hermes-log") { pumpLog(proc) }

            if (waitHealthy(port, proc, ready)) {
                val cookie = ready.readText()
                ready.delete()
                if (!isWorkerActive()) return
                val admittedRuntimeJob = runtimeJobs.markRunning() ?: error("runtime ledger admission failed")
                if (!isWorkerActive()) return
                publishRuntimeJob(admittedRuntimeJob)
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.RUNNING, webCookie = cookie, message = "运行中") }
                AgentJobCoordinator.onRuntimeReady(HermesRuntime.snapshot)
                replayDeferredJobControls()
                log("Hermes 已就绪：http://127.0.0.1:$port")
            } else if (!stopping && proc.isAliveCompat()) {
                proc.destroy()
            }
            val code = proc.waitFor()
            pump.join(2000)
            synchronized(processLock) {
                if (process === proc) {
                    process = null
                    pid = 0
                }
            }
            if (isCurrentProcessGeneration() && stopping) {
                AgentJobCoordinator.onRuntimeUnavailable()
                runtimeJobs.cancel()?.let(::publishRuntimeJob)
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPED, message = "已停止", exitCode = code, pid = 0) }
            } else if (isCurrentProcessGeneration()) {
                val killed = code == 137 || code == 9
                val hint = if (killed) "，可能被系统的后台限制结束" else ""
                AgentJobCoordinator.onRuntimeUnavailable()
                runtimeJobs.markFailed("Hermes 进程意外退出（代码 $code$hint）")?.let(::publishRuntimeJob)
                val now = System.currentTimeMillis()
                crashTimes.removeIf { now - it > 10 * 60 * 1000L }
                crashTimes.add(now)
                if (crashTimes.size <= MAX_AUTO_RESTARTS) {
                    restartPending = true
                    val failedWorker = Thread.currentThread()
                    val failedGeneration = lifecycleGeneration
                    log("Hermes 进程退出（代码 $code$hint），自动重启（${crashTimes.size}/$MAX_AUTO_RESTARTS）")
                    HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STARTING, message = "正在自动重启…", exitCode = code, pid = 0) }
                    releaseWakeLock()
                    Thread.sleep(2000L * crashTimes.size)
                    if (isCurrentProcessGeneration() && !stopping) {
                        lifecycleCommands.execute {
                            failedWorker.join()
                            synchronized(this) {
                                if (isWorkerActive() && worker === failedWorker &&
                                    lifecycleGeneration == failedGeneration) launch()
                            }
                        }
                    }
                    return
                }
                fail("Hermes 进程意外退出（代码 $code$hint），请查看日志", code)
            }
        } catch (t: Throwable) {
            if (isWorkerActive()) {
                log("运行时启动失败：${t.javaClass.simpleName}")
                fail(t.message ?: t.toString())
            }
        } finally {
            if (!isWorkerActive()) runCatching { runtimeJobs.cancel() }
            readyFile?.let { it.delete(); File(it.parentFile, "${it.nameWithoutExtension}.tmp").delete() }
            releaseWakeLock()
        }
    }

    private fun publishRuntimeJob(record: JobRecord?) {
        if (record == null || !isCurrentProcessGeneration()) return
        HermesRuntime.update {
            it.copy(runtimeJobId = record.jobId, runtimeJobState = record.state.value)
        }
    }

    private fun replayDeferredJobControls() {
        val pending = synchronized(this) {
            val values = pendingJobControls.values.toList()
            pendingJobControls.clear()
            values
        }
        for (control in pending) {
            lifecycleCommands.execute {
                if (destroyed || control.generation != lifecycleGeneration) return@execute
                val currentSequence = synchronized(this) {
                    latestJobControlSequences[control.jobId]
                }
                if (currentSequence != control.sequence) return@execute
                if (HermesRuntime.snapshot.phase != HermesRuntime.Phase.RUNNING) {
                    synchronized(this) {
                        if (!destroyed && control.generation == lifecycleGeneration) {
                            pendingJobControls[control.jobId] = control
                            if (!stopping) launch()
                        }
                    }
                    return@execute
                }
                when (control.action) {
                    ACTION_RESUME_JOB -> AgentJobCoordinator.resumeJob(control.jobId)
                    ACTION_PAUSE_JOB -> AgentJobCoordinator.pauseJob(control.jobId)
                    ACTION_CANCEL_JOB -> AgentJobCoordinator.cancelJob(control.jobId)
                }
            }
        }
    }

    private fun fail(message: String, code: Int? = null) {
        if (!isCurrentProcessGeneration()) return
        runCatching { AgentJobCoordinator.onRuntimeUnavailable() }
        runCatching { terminateRuntimeProcess() }
        runCatching { ProcUtil.sweep(PayloadInstaller(this).root.absolutePath) }
        runCatching { runtimeJobs.markFailed(message)?.let(::publishRuntimeJob) }
        HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.ERROR, message = message, exitCode = code, pid = 0, progress = -1f) }
    }

    private fun waitHealthy(port: Int, proc: java.lang.Process, ready: File): Boolean {
        val deadline = System.currentTimeMillis() + 10 * 60 * 1000L
        while (System.currentTimeMillis() < deadline) {
            if (stopping || !proc.isAliveCompat()) return false
            try {
                if (!ready.isFile) { Thread.sleep(500); continue }
                val conn = URL("http://127.0.0.1:$port/health").openConnection(java.net.Proxy.NO_PROXY) as HttpURLConnection
                conn.connectTimeout = 1500
                conn.readTimeout = 3000
                conn.instanceFollowRedirects = false
                val code = conn.responseCode
                conn.disconnect()
                if (code == 200 && proc.isAliveCompat()) return true
            } catch (_: Exception) {
            }
            Thread.sleep(700)
        }
        log("等待 Hermes 就绪超时")
        return false
    }

    private fun pumpLog(proc: java.lang.Process) {
        val logFile = File(RuntimeEnv.logDir(this), "hermes.log")
        if (logFile.length() > 4L * 1024 * 1024) {
            logFile.renameTo(File(logFile.parentFile, "hermes.log.1"))
        }
        FileOutputStream(logFile, true).bufferedWriter().use { out ->
            out.write("\n===== ${stamp()} start =====\n")
            try {
                proc.inputStream.bufferedReader().forEachLine { line ->
                    HermesRuntime.appendLog(line)
                    out.write(line)
                    out.write("\n")
                    out.flush()
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun stopRuntime() {
        val ownsLifecycle = isCurrentProcessGeneration()
        stopping = true
        if (ownsLifecycle) {
            runCatching { AgentJobCoordinator.onRuntimeUnavailable() }
        }
        if (ownsLifecycle) HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPING, message = "正在停止…") }
        terminateRuntimeProcess()
        worker?.join()
        restartPending = false
        ProcUtil.sweep(PayloadInstaller(this).root.absolutePath)
        synchronized(processLock) {
            process = null
            pid = 0
        }
        if (ownsLifecycle) runCatching { runtimeJobs.cancelOutstanding()?.let(::publishRuntimeJob) }
        if (ownsLifecycle) HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPED, message = "已停止", pid = 0) }
    }

    /** Safe on the runtime worker itself: no self-join and no ledger dependency. */
    private fun terminateRuntimeProcess() {
        val (proc, target) = synchronized(processLock) { process to pid }
        if (target > 0) ProcUtil.stopTree(target) else proc?.destroy()
        try {
            proc?.waitFor()
        } catch (_: InterruptedException) {
        }
        synchronized(processLock) {
            if (process === proc) {
                process = null
                pid = 0
            }
        }
    }

    private fun choosePort(preferred: Int): Int {
        val candidates = (listOf(preferred) + (9120..9199).toList()).distinct()
        for (candidate in candidates) {
            if (candidate !in 1024..65535 || candidate == AssetServer.SHELL_PORT) continue
            try {
                ServerSocket(candidate, 1, InetAddress.getByName("127.0.0.1")).close()
                if (candidate != preferred) Prefs.setPort(this, candidate)
                return candidate
            } catch (_: Exception) {
            }
        }
        throw IllegalStateException("找不到可用的本地端口")
    }

    private fun newToken(): String {
        val bytes = ByteArray(32)
        SecureRandom().nextBytes(bytes)
        return Base64.encodeToString(bytes, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
    }

    private fun log(line: String) {
        HermesRuntime.appendLog("[app] $line")
    }

    private fun stamp() = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date())

    // ── wake lock ──

    private fun acquireWakeLock() {
        if (!Prefs.keepAwake(this)) return
        if (wakeLock?.isHeld == true) return
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "hermes:runtime").apply {
            setReferenceCounted(false)
            acquire()
        }
    }

    private fun releaseWakeLock() {
        try {
            wakeLock?.takeIf { it.isHeld }?.release()
        } catch (_: Exception) {
        }
        wakeLock = null
    }

    // ── notification ──

    private fun notification(): Notification {
        val s = HermesRuntime.snapshot
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_UPDATE_CURRENT or pendingFlags(),
        )
        val stop = PendingIntent.getService(
            this, 1, Intent(this, HermesService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_UPDATE_CURRENT or pendingFlags(),
        )
        val (title, text) = when (s.phase) {
            HermesRuntime.Phase.INSTALLING -> getString(R.string.notif_installing) to
                (if (s.progress >= 0) "${(s.progress * 100).toInt()}%" else "")
            HermesRuntime.Phase.RUNNING -> getString(R.string.notif_running) to
                (getString(R.string.notif_running_text) + " · runtime " + s.runtimeJobId.take(8))
            HermesRuntime.Phase.ERROR -> getString(R.string.notif_error) to s.message
            else -> getString(R.string.notif_starting) to s.message
        }
        val builder = if (Build.VERSION.SDK_INT >= 26) {
            Notification.Builder(this, HermesApp.CHANNEL_ID)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this).setPriority(Notification.PRIORITY_LOW)
        }
        builder.setSmallIcon(R.drawable.ic_stat_hermes)
            .setContentTitle(title)
            .setContentText(text)
            .setContentIntent(open)
            .setOngoing(s.phase != HermesRuntime.Phase.ERROR)
            .setOnlyAlertOnce(true)
            .addAction(
                Notification.Action.Builder(
                    android.graphics.drawable.Icon.createWithResource(this, R.drawable.ic_stat_hermes),
                    getString(R.string.action_stop),
                    stop,
                ).build(),
            )
        if (s.phase == HermesRuntime.Phase.INSTALLING && s.progress >= 0) {
            builder.setProgress(100, (s.progress * 100).toInt(), false)
        }
        return builder.build()
    }

    private var lastNotified = ""

    private fun updateNotification() {
        if (destroyed || !isCurrentProcessGeneration()) return
        val s = HermesRuntime.snapshot
        val key = "${s.phase}|${(s.progress * 50).toInt()}|${s.message}"
        if (key == lastNotified) return
        lastNotified = key
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager
        nm.notify(NOTIFICATION_ID, notification())
    }

    private fun stopForegroundCompat() {
        if (Build.VERSION.SDK_INT >= 24) {
            stopForeground(Service.STOP_FOREGROUND_REMOVE)
        } else {
            @Suppress("DEPRECATION")
            stopForeground(true)
        }
    }

    private fun pendingFlags(): Int = if (Build.VERSION.SDK_INT >= 23) PendingIntent.FLAG_IMMUTABLE else 0

    private fun isCurrentProcessGeneration(): Boolean = synchronized(PROCESS_LIFECYCLE_LOCK) {
        serviceGeneration != 0L && ACTIVE_PROCESS_LIFECYCLE == serviceGeneration
    }

    private fun isWorkerActive(): Boolean = !stopping && !destroyed && isCurrentProcessGeneration()

    companion object {
        const val ACTION_START = "io.github.hermesandroid.START"
        const val ACTION_STOP = "io.github.hermesandroid.STOP"
        const val ACTION_RESTART = "io.github.hermesandroid.RESTART"
        const val ACTION_RUN_JOBS = "io.github.hermesandroid.RUN_JOBS"
        const val ACTION_RESUME_JOB = "io.github.hermesandroid.RESUME_JOB"
        const val ACTION_PAUSE_JOB = "io.github.hermesandroid.PAUSE_JOB"
        const val ACTION_CANCEL_JOB = "io.github.hermesandroid.CANCEL_JOB"
        const val EXTRA_JOB_ID = "agent_job_id"
        private const val RUNTIME_PROFILE = "android-runtime"
        private const val NOTIFICATION_ID = 42
        private const val MAX_AUTO_RESTARTS = 3
        private val PROCESS_LIFECYCLE_LOCK = Any()
        private val lifecycleCommands = Executors.newSingleThreadExecutor()
        @Volatile private var activeService: HermesService? = null
        private var PROCESS_LIFECYCLE_COUNTER = 0L
        @Volatile private var ACTIVE_PROCESS_LIFECYCLE = 0L

        fun recoverPersistedRuntimeJobs(context: Context, autoStart: Boolean) {
            val app = context.applicationContext
            lifecycleCommands.execute {
                val owner = activeService
                if (owner != null) {
                    // A notification control can own the service without starting a worker.
                    // Observe it on the launch executor; never sweep or recover under a live owner.
                    if (HermesRuntime.snapshot.phase == HermesRuntime.Phase.IDLE) {
                        HermesRuntime.update { snapshot ->
                            if (!owner.isWorkerActive()) snapshot
                            else owner.initialLaunch.resolve(snapshot, autoStart, workerAlive = owner.worker?.isAlive == true)
                        }
                    }
                    return@execute
                }
                ProcUtil.sweep(PayloadInstaller(app).root.absolutePath)
                val record = runCatching {
                    val jobs = RuntimeJobLedger(app)
                    jobs.recover()
                    jobs.latest()
                }.getOrNull()
                HermesRuntime.update { it.afterRuntimeRecovery(autoStart, record) }
                runCatching { AgentJobCoordinator.restoreAfterProcessStart(app) }
            }
        }

        fun send(context: Context, action: String) {
            val intent = Intent(context, HermesService::class.java).setAction(action)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent) else context.startService(intent)
        }
    }
}

/** Per service, only consulted during initial IDLE. A launch can be queued behind recovery
 * before a worker exists. Later local controls cannot withdraw that request. */
internal class InitialRuntimeLaunch {
    @Volatile private var requested = false

    fun record(action: String, jobId: String?) {
        when (action) {
            HermesService.ACTION_START, HermesService.ACTION_RESTART, HermesService.ACTION_RUN_JOBS -> requested = true
            HermesService.ACTION_RESUME_JOB -> if (!jobId.isNullOrBlank()) requested = true
        }
    }

    fun resolve(snapshot: HermesRuntime.Snapshot, autoStart: Boolean, workerAlive: Boolean): HermesRuntime.Snapshot =
        snapshot.resolveIdleRuntime(launchPending = autoStart || workerAlive || requested)
}

private fun HermesRuntime.Snapshot.resolveIdleRuntime(launchPending: Boolean): HermesRuntime.Snapshot {
    if (phase != HermesRuntime.Phase.IDLE || launchPending) return this
    return copy(phase = HermesRuntime.Phase.STOPPED, message = "运行时未运行")
}

/** A historical job cannot stop a pending cold launch or replace a later service decision. */
internal fun HermesRuntime.Snapshot.afterRuntimeRecovery(autoStart: Boolean, record: JobRecord?): HermesRuntime.Snapshot {
    if (phase != HermesRuntime.Phase.IDLE) return this
    val recovered = copy(runtimeJobId = record?.jobId ?: "", runtimeJobState = record?.state?.value ?: "")
    // Keep the initial checking state through service recovery, manifest inspection and cleanup.
    return recovered.resolveIdleRuntime(launchPending = autoStart)
}

/** Only the active worker can supersede a prior terminal state. Preserve automatic restart diagnostics. */
internal fun HermesRuntime.Snapshot.forRuntimeLaunch(): HermesRuntime.Snapshot {
    if (phase != HermesRuntime.Phase.STOPPED && phase != HermesRuntime.Phase.ERROR) return this
    return copy(
        phase = HermesRuntime.Phase.STARTING, message = "正在检查 Hermes 运行环境…", progress = -1f, exitCode = null,
        port = 0, token = "", webCookie = "", pid = 0, startedAt = 0L,
    )
}

private fun java.lang.Process.isAliveCompat(): Boolean = try {
    exitValue()
    false
} catch (_: IllegalThreadStateException) {
    true
}
