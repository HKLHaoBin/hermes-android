package io.github.hermesandroid

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.ServerSocket
import java.net.URL
import java.security.SecureRandom
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import java.util.concurrent.locks.ReentrantLock
import android.util.Base64
import kotlin.concurrent.thread

/**
 * Foreground service that owns the Hermes runtime process: unpacks the payload on
 * first run, starts `hermes dashboard` on 127.0.0.1, pumps its log, and stops the
 * whole process tree on request.
 */
class HermesService : Service() {

    private enum class Command { START, AUTO_RESTART, STOP, RESTART, DESTROY }
    private data class ProcessOwner(
        val process: java.lang.Process,
        val pid: Int,
        val startTime: Long,
        val root: String,
        val ownerToken: String,
        val generation: Long,
    )

    private val lifecycleLock = Any()
    private var worker: Thread? = null
    @Volatile private var process: java.lang.Process? = null
    @Volatile private var processOwner: ProcessOwner? = null
    @Volatile private var pid: Int = 0
    @Volatile private var stopping = false
    private var commandGeneration = 0L
    private var activeTeardownGeneration = 0L
    private var teardownStartId = 0
    private var teardownInProgress = false
    private var pendingStart = false
    private var pendingRestart = false
    private var latestCommand = Command.START
    private var autoRestartOwnerGeneration: Long? = null
    private var autoRestartOwner: Thread? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private val crashTimes = java.util.concurrent.CopyOnWriteArrayList<Long>()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForeground(NOTIFICATION_ID, notification())
        val action = intent?.action ?: ACTION_START
        val command = when (action) {
            ACTION_STOP -> Command.STOP
            ACTION_RESTART -> Command.RESTART
            else -> Command.START
        }
        recordProcessCommand(command)
        if ((processWideTeardownRequested.get() || processWideTeardownFence.isLocked) &&
            !processWideTeardownFence.isHeldByCurrentThread) {
            synchronized(lifecycleLock) {
                clearAutoRestartLocked()
                latestCommand = command
                commandGeneration += 1L
                when (command) {
                    Command.STOP, Command.DESTROY -> {
                        pendingStart = false
                        pendingRestart = false
                        stopping = true
                    }
                    Command.RESTART -> {
                        pendingStart = true
                        pendingRestart = true
                        stopping = teardownInProgress
                        activeTeardownGeneration = commandGeneration
                    }
                    else -> {
                        pendingStart = true
                        stopping = stopping && teardownInProgress
                        activeTeardownGeneration = commandGeneration
                    }
                }
            }
            if (command == Command.START || command == Command.RESTART) queueProcessWideStart()
            return if (action == ACTION_STOP) START_NOT_STICKY else START_STICKY
        }
        synchronized(lifecycleLock) {
            when (action) {
                ACTION_STOP -> {
                    clearAutoRestartLocked()
                    latestCommand = Command.STOP
                    commandGeneration += 1L
                    requestTeardownLocked(startId, restart = false)
                }
                ACTION_RESTART -> {
                    clearAutoRestartLocked()
                    latestCommand = Command.RESTART
                    commandGeneration += 1L
                    requestTeardownLocked(startId, restart = true)
                }
                else -> {
                    if (stopping || teardownInProgress) {
                        clearAutoRestartLocked()
                        latestCommand = Command.START
                        commandGeneration += 1L
                        pendingStart = true
                        activeTeardownGeneration = commandGeneration
                    } else if (worker?.isAlive != true) {
                        clearAutoRestartLocked()
                        latestCommand = Command.START
                        commandGeneration += 1L
                        launchLocked()
                    } else {
                        clearAutoRestartLocked()
                        latestCommand = Command.START
                        commandGeneration += 1L
                        pendingStart = true
                    }
                }
            }
        }
        return if (action == ACTION_STOP) START_NOT_STICKY else START_STICKY
    }

    override fun onDestroy() {
        HermesRuntime.removeListener(notifier)
        recordProcessCommand(Command.DESTROY)
        synchronized(lifecycleLock) {
            clearAutoRestartLocked()
            latestCommand = Command.DESTROY
            commandGeneration += 1L
            pendingStart = false
            pendingRestart = false
            requestTeardownLocked(0, restart = false, stopSelfWhenDone = false)
        }
        releaseWakeLock()
        super.onDestroy()
    }

    private val notifier: (HermesRuntime.Snapshot) -> Unit = { updateNotification() }

    override fun onCreate() {
        super.onCreate()
        HermesRuntime.addListener(notifier)
    }

    private fun launchLocked() {
        if (worker?.isAlive == true) return
        if ((processWideTeardownRequested.get() || processWideTeardownFence.isLocked) &&
            !processWideTeardownFence.isHeldByCurrentThread) {
            pendingStart = true
            queueProcessWideStart()
            return
        }
        stopping = false
        pendingStart = false
        pendingRestart = false
        val generation = commandGeneration
        val processCommandGeneration = currentProcessCommandGeneration()
        worker = thread(name = "hermes-runtime") { runRuntime(generation, processCommandGeneration) }
    }

    private fun requestTeardownLocked(startId: Int, restart: Boolean, stopSelfWhenDone: Boolean = true) {
        clearAutoRestartLocked()
        markProcessWideTeardownRequested()
        activeTeardownGeneration = commandGeneration
        teardownStartId = startId
        pendingRestart = restart
        pendingStart = restart
        stopping = true
        if (teardownInProgress) return
        teardownInProgress = true
        thread(name = if (restart) "hermes-restart" else "hermes-stop") {
            teardownLoop(stopSelfWhenDone)
        }
    }

    private fun clearAutoRestartLocked() {
        autoRestartOwnerGeneration = null
        autoRestartOwner = null
    }

    private fun recordProcessCommand(command: Command): Long {
        val generation = processWideCommandGeneration.incrementAndGet()
        processWideLastCommand.set(command)
        if (command == Command.STOP || command == Command.DESTROY) processWidePendingStart.set(false)
        return generation
    }

    private fun markProcessWideTeardownRequested(): Long {
        processWideTeardownRequested.set(true)
        return processWideTeardownEpoch.incrementAndGet()
    }

    private fun currentProcessCommandGeneration(): Long = processWideCommandGeneration.get()

    private fun isProcessCommandCurrent(generation: Long): Boolean =
        currentProcessCommandGeneration() == generation &&
            processWideLastCommand.get() != Command.STOP &&
            processWideLastCommand.get() != Command.DESTROY

    private fun queueProcessWideStart() {
        processWidePendingStart.set(true)
    }

    private fun releaseProcessWideTeardown(epoch: Long) {
        if (processWideTeardownEpoch.get() == epoch) processWideTeardownRequested.set(false)
        processWideTeardownFence.unlock()
        if (processWideTeardownEpoch.get() == epoch) {
            val command = processWideLastCommand.get()
            if (processWidePendingStart.getAndSet(false) &&
                command != Command.STOP && command != Command.DESTROY) {
                send(this, ACTION_START)
            }
        }
    }

    private fun isGenerationCurrent(generation: Long): Boolean = synchronized(lifecycleLock) {
        generation == commandGeneration && !stopping
    }

    private fun requireGeneration(generation: Long) {
        if (!isGenerationCurrent(generation)) throw PayloadInstaller.InstallCancelledException()
    }

    private fun teardownLoop(stopSelfWhenDone: Boolean) {
        while (true) {
            val generation: Long
            synchronized(lifecycleLock) {
                generation = activeTeardownGeneration
            }
            try {
                stopRuntime(generation)
            } catch (cleanupFailure: Throwable) {
                log("停止清理未完成：$cleanupFailure")
                fail("运行环境停止清理未完成，请查看日志", updateError = "payload-stop-failed")
                synchronized(lifecycleLock) {
                    pendingStart = false
                    pendingRestart = false
                    stopping = true
                    teardownInProgress = true
                }
                return
            }
            var generationMatched = false
            synchronized(lifecycleLock) {
                if (generation == activeTeardownGeneration) {
                    generationMatched = true
                }
                if (generationMatched && (pendingStart || pendingRestart) &&
                    latestCommand != Command.STOP && latestCommand != Command.DESTROY) {
                    pendingStart = false
                    pendingRestart = false
                    teardownInProgress = false
                    stopping = false
                    crashTimes.clear()
                    launchLocked()
                    return
                }
                if (generationMatched) {
                    teardownInProgress = false
                    stopping = false
                    if (stopSelfWhenDone && latestCommand != Command.DESTROY) {
                        stopForegroundCompat()
                        stopSelfResult(teardownStartId)
                    }
                    return
                }
            }
            // A newer command superseded the teardown while process cleanup ran.
            // Re-read the active generation outside the synchronized block.
            continue
        }
    }

    private fun scheduleAutoRestart(generation: Long, processCommandGeneration: Long, delayMs: Long) {
        val failedWorker = Thread.currentThread()
        synchronized(lifecycleLock) {
            val ownsFailure = generation == commandGeneration &&
                isProcessCommandCurrent(processCommandGeneration) &&
                (latestCommand == Command.START || latestCommand == Command.AUTO_RESTART) &&
                !stopping && !teardownInProgress && worker === failedWorker
            if (ownsFailure) {
                autoRestartOwnerGeneration = generation
                autoRestartOwner = failedWorker
            }
        }
        thread(name = "hermes-relaunch") {
            try {
                failedWorker.join()
                Thread.sleep(delayMs)
            } catch (_: InterruptedException) {
                synchronized(lifecycleLock) {
                    if (autoRestartOwnerGeneration == generation && autoRestartOwner === failedWorker) {
                        clearAutoRestartLocked()
                    }
                }
                return@thread
            }
            synchronized(lifecycleLock) {
                val ownsFailure = autoRestartOwnerGeneration == generation &&
                    autoRestartOwner === failedWorker && worker === failedWorker &&
                    !failedWorker.isAlive && commandGeneration == generation &&
                    isProcessCommandCurrent(processCommandGeneration) &&
                    (latestCommand == Command.START || latestCommand == Command.AUTO_RESTART) &&
                    !stopping && !teardownInProgress
                if (ownsFailure) {
                    clearAutoRestartLocked()
                    recordProcessCommand(Command.AUTO_RESTART)
                    commandGeneration += 1L
                    latestCommand = Command.AUTO_RESTART
                    launchLocked()
                }
            }
        }
    }

    private fun runRuntime(generation: Long, processCommandGeneration: Long) {
        val installer = PayloadInstaller(this)
        var readyFile: File? = null
        var attemptedRoot: String? = null
        var pump: Thread? = null
        try {
            requireGeneration(generation)
            if (!isProcessCommandCurrent(processCommandGeneration)) throw PayloadInstaller.InstallCancelledException()
            attemptedRoot = installer.root.absolutePath
            if (!installer.hasPayload()) {
                throw IOException("这个安装包没有内置 Hermes 运行时（构建时缺少 payload）")
            }
            val includedManifest = installer.manifest()
            if (installer.activeSlotId() == null) quiescePayload(installer.root.absolutePath)
            val legacyResult = installer.migrateLegacy { !isGenerationCurrent(generation) }
            if (legacyResult == PayloadInstaller.LegacyMigrationResult.NO_TRUSTED_MANIFEST) {
                log("旧版运行环境缺少可信 manifest/sidecar；本次升级不提供 previous-good fallback")
            }
            requireGeneration(generation)
            val recovery = installer.recoverPending(::quiescePayload)
            attemptedRoot = installer.root.absolutePath
            val manifest = installer.selectedManifest(includedManifest)
            val usingFallback = manifest.getString("payload_id") != includedManifest.getString("payload_id")
            val updateError = when {
                installer.legacyMigrationStatus() == "no-trusted-manifest" -> "legacy-no-fallback"
                usingFallback -> "payload-startup-rollback"
                else -> ""
            }
            if (recovery.hadPendingActivation && recovery.restoredPayloadId != null) {
                log("上次运行环境未通过启动检查，改用 previous-good：${recovery.restoredPayloadId}")
            } else if (usingFallback) {
                log("跳过已拒绝的 APK payload，继续使用 previous-good")
            }
            val payloadId = manifest.getString("payload_id")
            applyManifestIdentity(installer, manifest, updateError)
            HermesRuntime.update { it.copy(exitCode = null) }

            quiescePayload(installer.root.absolutePath)
            requireGeneration(generation)
            installer.pruneStaleSlots(::quiescePayload)

            requireGeneration(generation)
            val needsInstall = installer.needsInstall(manifest)
            val canReuse = installer.canReuseSlot(manifest)
            if (needsInstall && !canReuse) {
                val payloadBytes = manifest.optLong("total_bytes", 0L).coerceAtLeast(0L)
                val need = payloadBytes * 2L + 200L * 1024 * 1024
                val free = filesDir.usableSpace
                if (free < need) {
                    if (!isGenerationCurrent(generation)) return
                    fail("存储空间不足：需要约 ${need / 1_000_000} MB，当前可用 ${free / 1_000_000} MB")
                    return
                }
            }
            if (needsInstall) {
                requireGeneration(generation)
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.INSTALLING, progress = 0f, message = "首次运行，正在解压运行环境…") }
                installer.install(
                    manifest,
                    { p, label -> HermesRuntime.update { it.copy(progress = p, message = label) } },
                    { !isGenerationCurrent(generation) },
                    ::quiescePayload,
                )
                requireGeneration(generation)
                attemptedRoot = installer.root.absolutePath
                applyManifestIdentity(installer, manifest, updateError)
                log("运行环境已安装：$payloadId")
            }
            if (!isGenerationCurrent(generation)) {
                if (installer.activationPending()) {
                    val restored = installer.rollback(::quiescePayload, rejectFailed = false)
                    applyManifestIdentity(installer, installer.installedManifest() ?: org.json.JSONObject(), "payload-install-cancelled")
                    if (restored != null) log("停止期间取消运行环境激活，恢复 previous-good：$restored")
                }
                return
            }

            try {
                RuntimeEnv.installConsoleThemes(this)
            } catch (e: Exception) {
                log("控制台主题写入失败：${e.message}")
            }
            val port = choosePort(Prefs.port(this))
            val token = newToken()
            val ownerToken = UUID.randomUUID().toString()
            HermesRuntime.update {
                it.copy(phase = HermesRuntime.Phase.STARTING, progress = -1f, port = port, token = "", webCookie = "",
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
            env[ProcUtil.OWNER_ENV] = ownerToken
            env.remove("HERMES_DASHBOARD_SESSION_TOKEN")
            log("启动：Hermes WebUI，手机本地端口 $port")
            val proc: java.lang.Process
            synchronized(lifecycleLock) {
                if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration)) {
                    throw PayloadInstaller.InstallCancelledException()
                }
                proc = pb.start()
                process = proc
            }
            val child = ProcUtil.findOwnedChild(ownerToken)
            val childPid = child?.pid ?: 0
            val childStartTime = child?.startTime ?: 0L
            synchronized(lifecycleLock) {
                if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration)) {
                    proc.destroy()
                    throw PayloadInstaller.InstallCancelledException()
                }
                pid = childPid
                processOwner = ProcessOwner(
                    proc,
                    childPid,
                    childStartTime,
                    attemptedRoot ?: installer.root.absolutePath,
                    ownerToken,
                    generation,
                )
            }
            HermesRuntime.update { it.copy(pid = pid) }
            pump = thread(name = "hermes-log") { pumpLog(proc) }

            if (waitHealthy(port, proc, ready, generation, processCommandGeneration)) {
                val cookie = ready.readText()
                ready.delete()
                synchronized(lifecycleLock) {
                    requireGeneration(generation)
                    installer.markHealthy()
                }
                applyManifestIdentity(installer, manifest, updateError)
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.RUNNING, webCookie = cookie, message = "运行中") }
                log("Hermes 已就绪：http://127.0.0.1:$port")
            } else {
                throw IOException("运行环境未通过启动健康检查")
            }
            val code = proc.waitFor()
            stopOwnedProcess(attemptedRoot, generation)
            pump?.join(2000)
            if (!isGenerationCurrent(generation) || !isProcessCommandCurrent(processCommandGeneration)) {
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPED, message = "已停止", exitCode = code, pid = 0) }
            } else {
                val killed = code == 137 || code == 9
                val hint = if (killed) "，可能被系统的后台限制结束" else ""
                val now = System.currentTimeMillis()
                crashTimes.removeIf { now - it > 10 * 60 * 1000L }
                crashTimes.add(now)
                if (crashTimes.size <= MAX_AUTO_RESTARTS && isProcessCommandCurrent(processCommandGeneration)) {
                    log("Hermes 进程退出（代码 $code$hint），自动重启（${crashTimes.size}/$MAX_AUTO_RESTARTS）")
                    HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STARTING, message = "正在自动重启…", exitCode = code, pid = 0) }
                    releaseWakeLock()
                    scheduleAutoRestart(generation, processCommandGeneration, 2000L * crashTimes.size)
                    return
                }
                fail("Hermes 进程意外退出（代码 $code$hint），请查看日志", code)
            }
        } catch (t: Throwable) {
            log("错误：${t}")
            try {
                stopOwnedProcess(attemptedRoot, generation)
                pump?.join(2000)
                val cancelled = !isGenerationCurrent(generation) ||
                    !isProcessCommandCurrent(processCommandGeneration) ||
                    t is PayloadInstaller.InstallCancelledException
                if (cancelled) {
                    if (installer.activationPending()) {
                        val restored = installer.rollback(::quiescePayload, rejectFailed = false)
                        val restoredManifest = installer.installedManifest()
                        applyManifestIdentity(installer, restoredManifest ?: org.json.JSONObject(), "payload-install-cancelled")
                        if (restored != null) log("运行环境安装已取消，恢复 previous-good：$restored")
                    } else {
                        applyManifestIdentity(installer, installer.installedManifest() ?: org.json.JSONObject(), "payload-install-cancelled")
                    }
                    return
                }
                if (installer.activationPending()) {
                    val restored = installer.rollback(::quiescePayload)
                    val restoredManifest = installer.installedManifest()
                    applyManifestIdentity(installer, restoredManifest ?: org.json.JSONObject(), "payload-activation-rollback")
                    if (isGenerationCurrent(generation) && isProcessCommandCurrent(processCommandGeneration) &&
                        restored != null && restoredManifest != null) {
                        log("运行环境激活失败，已回滚到 $restored，重新启动 previous-good")
                        return runRuntime(generation, processCommandGeneration)
                    }
                } else {
                    applyManifestIdentity(installer, installer.installedManifest() ?: org.json.JSONObject(), "payload-activation-failed")
                }
            } catch (recoveryFailure: Throwable) {
                // Do not activate another slot while quiescence or state durability is uncertain.
                log("回滚未完成：${recoveryFailure}")
                synchronized(lifecycleLock) {
                    pendingStart = false
                    pendingRestart = false
                    stopping = true
                    teardownInProgress = true
                }
                fail("运行环境清理或回滚未完成，请查看日志", updateError = "payload-recovery-failed")
                return
            }
            fail(t.message ?: t.toString(), updateError = "payload-activation-failed")
        } finally {
            readyFile?.let { it.delete(); File(it.parentFile, "${it.nameWithoutExtension}.tmp").delete() }
            releaseWakeLock()
            finishRuntimeWorker()
        }
    }

    private fun finishRuntimeWorker() {
        synchronized(lifecycleLock) {
            if (worker !== Thread.currentThread()) return
            if (pendingStart && latestCommand == Command.START && !stopping && !teardownInProgress &&
                isProcessCommandCurrent(currentProcessCommandGeneration())) {
                pendingStart = false
                worker = null
                launchLocked()
            }
        }
    }

    private fun applyManifestIdentity(installer: PayloadInstaller, manifest: org.json.JSONObject, updateError: String = "") {
        val runtime = manifest.optJSONObject("runtime")
        val webui = manifest.optJSONObject("webui")
        val compatibility = manifest.optJSONObject("compatibility")
        HermesRuntime.update {
            it.copy(
                payloadId = manifest.optString("payload_id"),
                runtimeChannel = runtime?.optString("channel").orEmpty(),
                runtimeVersion = runtime?.optString("version").orEmpty(),
                runtimeCommit = runtime?.optString("source_commit").orEmpty(),
                webuiChannel = webui?.optString("channel").orEmpty(),
                webuiTag = webui?.optString("tag").orEmpty(),
                webuiCommit = webui?.optString("commit").orEmpty(),
                webuiStagedSha256 = webui?.optString("staged_sha256").orEmpty(),
                compatibilityStatus = compatibility?.optString("status", "unknown") ?: "unknown",
                activeSlot = installer.activeSlotId().orEmpty(),
                previousGoodSlot = installer.previousGoodSlotId().orEmpty(),
                activationPending = installer.activationPending(),
                updateError = updateError,
                legacyMigrationStatus = installer.legacyMigrationStatus(),
            )
        }
    }

    private fun fail(message: String, code: Int? = null, updateError: String = "") {
        HermesRuntime.update {
            it.copy(
                phase = HermesRuntime.Phase.ERROR,
                message = message,
                exitCode = code,
                pid = 0,
                progress = -1f,
                updateError = updateError.ifBlank { it.updateError },
            )
        }
    }

    /** Stop the process before changing the slot it was executing from. */
    private fun stopOwnedProcess(root: String?, generation: Long?) {
        val skipForTeardown: Boolean
        synchronized(lifecycleLock) {
            skipForTeardown = stopping && teardownInProgress
        }
        if (skipForTeardown) return
        val teardownEpoch = markProcessWideTeardownRequested()
        processWideTeardownFence.lock()
        var interrupted = Thread.interrupted()
        try {
            val proc: java.lang.Process?
            val owner: ProcessOwner?
            val target: Int
            val ownerMatches: Boolean
            synchronized(lifecycleLock) {
                owner = processOwner
                val current = process
                ownerMatches = owner != null && current === owner.process &&
                    (root == null || owner.root == root) &&
                    (generation == null || owner.generation == generation)
                proc = owner?.process ?: current
                target = if (ownerMatches) owner?.pid ?: 0 else 0
                if (ownerMatches && owner != null && ownerIsCurrentLocked(owner) &&
                    target > 0 && proc?.isAliveCompat() == true) {
                    ProcUtil.stopTree(
                        target,
                        graceMs = 0,
                        expectedStartTime = owner.startTime,
                        ownerToken = owner.ownerToken,
                        rootPath = owner.root,
                    )
                }
            }
            proc?.destroy()
            val cleanupRoot = root ?: owner?.root
            if (proc != null && cleanupRoot == null) throw IOException("owned process has no trusted payload root")
            cleanupRoot?.let { quiescePayload(it) }
            while (true) {
                try {
                    proc?.waitFor()
                    break
                } catch (_: InterruptedException) {
                    interrupted = true
                }
            }
            cleanupRoot?.let { quiescePayload(it) }
            synchronized(lifecycleLock) {
                if (process === proc) {
                    process = null
                    if (processOwner?.process === proc) processOwner = null
                }
            }
            if (pid == target) pid = 0
        } finally {
            releaseProcessWideTeardown(teardownEpoch)
            if (interrupted) Thread.currentThread().interrupt()
        }
    }

    private fun ownerIsCurrentLocked(owner: ProcessOwner): Boolean {
        if (processOwner !== owner || process !== owner.process || !owner.process.isAliveCompat()) return false
        return owner.startTime > 0L && ProcUtil.isCurrent(
            owner.pid,
            owner.startTime,
            owner.ownerToken,
            owner.root,
        )
    }

    /** Includes orphaned candidates after app death; failure prevents slot mutation. */
    private fun quiescePayload(root: String) {
        val owners = ProcUtil.list().filter { it.cmdline.contains(root) }
        owners.forEach {
            ProcUtil.stopTree(it.pid, graceMs = 0, expectedStartTime = it.startTime, rootPath = root)
        }
        ProcUtil.sweep(root)
        val deadline = android.os.SystemClock.elapsedRealtime() + 5000L
        while (ProcUtil.list().any { it.cmdline.contains(root) }) {
            if (android.os.SystemClock.elapsedRealtime() >= deadline) throw IOException("payload process cleanup timed out")
            Thread.sleep(50)
        }
    }

    private fun waitHealthy(
        port: Int,
        proc: java.lang.Process,
        ready: File,
        generation: Long,
        processCommandGeneration: Long,
    ): Boolean {
        val deadline = System.currentTimeMillis() + 10 * 60 * 1000L
        while (System.currentTimeMillis() < deadline) {
            if (!isGenerationCurrent(generation) || !isProcessCommandCurrent(processCommandGeneration) ||
                !proc.isAliveCompat()) return false
            try {
                if (!ready.isFile) { Thread.sleep(500); continue }
                val conn = URL("http://127.0.0.1:$port/health").openConnection(java.net.Proxy.NO_PROXY) as HttpURLConnection
                conn.connectTimeout = 1500
                conn.readTimeout = 3000
                conn.instanceFollowRedirects = false
                val code = conn.responseCode
                conn.disconnect()
                if (code == 200 && proc.isAliveCompat() && isGenerationCurrent(generation) &&
                    isProcessCommandCurrent(processCommandGeneration)) return true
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

    private fun stopRuntime(generation: Long) {
        val teardownEpoch = markProcessWideTeardownRequested()
        processWideTeardownFence.lock()
        try {
            val proc: java.lang.Process?
            val owner: ProcessOwner?
            val target: Int
            synchronized(lifecycleLock) {
                stopping = true
                proc = process
                owner = processOwner
                target = owner?.pid ?: 0
                if (proc != null || target > 0 || worker?.isAlive == true) {
                    HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPING, message = "正在停止…") }
                }
                if (owner != null && target > 0 && ownerIsCurrentLocked(owner) && proc?.isAliveCompat() == true) {
                    ProcUtil.stopTree(
                        target,
                        expectedStartTime = owner.startTime,
                        ownerToken = owner.ownerToken,
                        rootPath = owner.root,
                    )
                } else {
                    proc?.destroy()
                }
            }
            try {
                proc?.waitFor()
            } catch (_: InterruptedException) {
            }
            worker?.join()
            val cleanupRoot = owner?.root ?: runCatching { PayloadInstaller(this).root.absolutePath }.getOrNull()
            if (cleanupRoot == null) throw IOException("无法确定 payload root，拒绝发布 STOPPED")
            quiescePayload(cleanupRoot)
            synchronized(lifecycleLock) {
                process = null
                processOwner = null
                pid = 0
                if (generation == activeTeardownGeneration) {
                    HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPED, message = "已停止", pid = 0) }
                }
            }
        } finally {
            releaseProcessWideTeardown(teardownEpoch)
        }
    }

    private fun choosePort(preferred: Int): Int {
        for (candidate in listOf(preferred) + (9120..9199)) {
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
            HermesRuntime.Phase.RUNNING -> getString(R.string.notif_running) to getString(R.string.notif_running_text)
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

    companion object {
        const val ACTION_START = "io.github.hermesandroid.START"
        const val ACTION_STOP = "io.github.hermesandroid.STOP"
        const val ACTION_RESTART = "io.github.hermesandroid.RESTART"
        private val processWideTeardownFence = ReentrantLock(true)
        private val processWideTeardownRequested = AtomicBoolean(false)
        private val processWideTeardownEpoch = AtomicLong(0L)
        private val processWideCommandGeneration = AtomicLong(0L)
        private val processWideLastCommand = AtomicReference(Command.START)
        private val processWidePendingStart = AtomicBoolean(false)
        private const val NOTIFICATION_ID = 42
        private const val MAX_AUTO_RESTARTS = 3

        fun send(context: Context, action: String) {
            val intent = Intent(context, HermesService::class.java).setAction(action)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent) else context.startService(intent)
        }
    }
}

private fun java.lang.Process.isAliveCompat(): Boolean = try {
    exitValue()
    false
} catch (_: IllegalThreadStateException) {
    true
}
