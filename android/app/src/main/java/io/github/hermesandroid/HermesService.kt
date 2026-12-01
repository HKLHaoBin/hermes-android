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
import java.util.concurrent.CountDownLatch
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
        val lineage: ProcUtil.OwnedLineage,
        val generation: Long,
    )
    /** Exact handle to a shell that has not been allowed to execute the runtime. */
    private data class PendingProcessLaunch(
        val process: java.lang.Process,
        val root: String,
        val ownerToken: String,
        val generation: Long,
    )
    private data class ProcessOwnerRecord(
        val root: String,
        val ownerToken: String,
        val lineage: MutableMap<Int, Long>,
        val lineageUnresolved: Boolean,
        val unresolvedIdentities: MutableSet<Int>,
    )
    private data class TeardownLease(
        val epoch: Long,
        val commandGeneration: Long,
        val localGeneration: Long,
        val owner: Boolean,
        val completion: CountDownLatch,
        val result: AtomicReference<Boolean?>,
        val token: String,
    )
    private data class PendingStartSnapshot(
        val generation: Long,
        val command: Command,
    )
    private data class AutoRestartLease(
        val generation: Long,
        val processCommandGeneration: Long,
        val failedWorker: Thread,
    )
    private enum class RunningPublicationResult { PUBLISHED, COMMAND_CANCELLED }
    private class UnexpectedRunningPublicationException(message: String) : IOException(message)

    private val lifecycleLock = Any()
    private val serviceOwnerToken = Any()
    private var worker: Thread? = null
    private var workerRetiring = false
    @Volatile private var process: java.lang.Process? = null
    @Volatile private var processOwner: ProcessOwner? = null
    @Volatile private var pendingProcessLaunch: PendingProcessLaunch? = null
    @Volatile private var processGeneration: Long? = null
    @Volatile private var processRoot: String? = null
    @Volatile private var pid: Int = 0
    @Volatile private var stopping = false
    @Volatile private var serviceProcessCommandGeneration = -1L
    @Volatile private var ignoreDestroyForRejectedHandoff = false
    private var commandGeneration = 0L
    private var activeTeardownGeneration = 0L
    private var activeTeardownProcessGeneration = 0L
    private var activeTeardownLeaseEpoch = -1L
    private var activeTeardownLeaseCommandGeneration = -1L
    private var activeTeardownLeaseLocalGeneration = -1L
    private var teardownStartId = 0
    private var teardownInProgress = false
    private var pendingStart = false
    private var pendingRestart = false
    private var pendingRestartGeneration: Long? = null
    private var terminalFailureGeneration: Long? = null
    private var failedTeardownRetryScheduled = false
    private var processWideTeardownStopSelfWhenDone = false
    private var latestCommand = Command.START
    private var autoRestartLease: AutoRestartLease? = null
    private var autoRestartOwnerGeneration: Long? = null
    private var autoRestartOwner: Thread? = null
    private val processOwnerRecord: File
        get() = File(filesDir, ".hermes-process-owner.json")
    private var wakeLock: PowerManager.WakeLock? = null
    private val crashTimes = java.util.concurrent.CopyOnWriteArrayList<Long>()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_START
        val command = when (action) {
            ACTION_STOP -> Command.STOP
            ACTION_RESTART -> Command.RESTART
            else -> Command.START
        }
        startForeground(NOTIFICATION_ID, notification())
        val syntheticHandoff = intent?.getBooleanExtra(EXTRA_TEARDOWN_HANDOFF, false) == true
        if (syntheticHandoff && !acceptTeardownHandoff(intent)) {
            // A stale handoff must not keep a fresh service foreground forever.
            // Only stop this delivery when no local or process-wide ownership
            // belongs to this service; a newer command remains authoritative.
            ignoreDestroyForRejectedHandoff = true
            val canStopRejectedHandoff = synchronized(lifecycleLock) {
                val localState = worker != null || process != null || processOwner != null || pendingProcessLaunch != null
                synchronized(processWideCommandLock) {
                    !localState && processWideTeardownOwner !== serviceOwnerToken &&
                        processWideHandoffClaimedOwner.get() !== serviceOwnerToken
                }
            }
            if (canStopRejectedHandoff && stopSelfResult(startId)) stopForegroundCompat()
            return START_NOT_STICKY
        }
        ignoreDestroyForRejectedHandoff = false
        val liveWorkerStart = command == Command.START && !syntheticHandoff && synchronized(lifecycleLock) {
            worker?.isAlive == true && !workerRetiring && process?.isAliveCompat() != false &&
                !stopping && !teardownInProgress &&
                !processWideTeardownRequested.get()
        }
        if (!syntheticHandoff && !liveWorkerStart) {
            recordProcessCommand(command)
        } else if (liveWorkerStart) {
            serviceProcessCommandGeneration = currentProcessCommandGeneration()
        }
        val processWideHandoff = if (!liveWorkerStart &&
            (processWideTeardownRequested.get() || processWideTeardownFence.isLocked) &&
            command != Command.START && !processWideTeardownFence.isHeldByCurrentThread) {
            markProcessWideTeardownRequested()
        } else {
            null
        }
        val processWideOwnerHandoff = processWideHandoff?.owner == true
        if (!liveWorkerStart && (processWideHandoff != null || ((processWideTeardownRequested.get() || processWideTeardownFence.isLocked) &&
            !processWideTeardownFence.isHeldByCurrentThread))) {
            synchronized(lifecycleLock) {
                clearAutoRestartLocked()
                latestCommand = command
                commandGeneration += 1L
                when (command) {
                    Command.STOP, Command.DESTROY -> {
                        invalidateTeardownLeaseLocked()
                        pendingStart = false
                        pendingRestart = false
                        pendingRestartGeneration = null
                        stopping = true
                    }
                    Command.RESTART -> {
                        invalidateTeardownLeaseLocked()
                        pendingStart = !processWideOwnerHandoff
                        pendingRestart = !processWideOwnerHandoff
                        pendingRestartGeneration = commandGeneration
                        stopping = processWideOwnerHandoff || teardownInProgress
                        activeTeardownGeneration = commandGeneration
                    }
                    else -> {
                        invalidateTeardownLeaseLocked()
                        pendingStart = true
                        pendingRestart = false
                        pendingRestartGeneration = null
                        stopping = stopping && teardownInProgress
                        activeTeardownGeneration = commandGeneration
                        activeTeardownProcessGeneration = currentProcessCommandGeneration()
                    }
                }
            }
            if (processWideOwnerHandoff) {
                synchronized(lifecycleLock) {
                    requestTeardownLocked(startId, restart = command == Command.RESTART,
                        stopSelfWhenDone = command == Command.STOP)
                }
            } else if (processWideHandoff != null) {
                if (command == Command.RESTART) queueProcessWideStart()
                synchronized(lifecycleLock) {
                    attachToTeardownLocked(processWideHandoff, startId, command == Command.STOP)
                }
            } else if (!syntheticHandoff && (command == Command.START || command == Command.RESTART)) {
                queueProcessWideStart()
            }
            return if (action == ACTION_STOP) START_NOT_STICKY else START_STICKY
        }
        synchronized(lifecycleLock) {
            when (action) {
                ACTION_STOP -> {
                    clearAutoRestartLocked()
                    latestCommand = Command.STOP
                    commandGeneration += 1L
                    invalidateTeardownLeaseLocked()
                    requestTeardownLocked(startId, restart = false)
                }
                ACTION_RESTART -> {
                    clearAutoRestartLocked()
                    latestCommand = Command.RESTART
                    commandGeneration += 1L
                    invalidateTeardownLeaseLocked()
                    requestTeardownLocked(startId, restart = true)
                }
                else -> {
                    if (stopping || teardownInProgress) {
                        clearAutoRestartLocked()
                        latestCommand = Command.START
                        commandGeneration += 1L
                        invalidateTeardownLeaseLocked()
                        pendingStart = true
                        pendingRestart = false
                        pendingRestartGeneration = null
                        activeTeardownGeneration = commandGeneration
                        activeTeardownProcessGeneration = currentProcessCommandGeneration()
                        stopping = stopping && teardownInProgress
                        if (!stopping && !teardownInProgress && worker?.isAlive != true) launchLocked()
                    } else if (worker?.isAlive != true) {
                        clearAutoRestartLocked()
                        latestCommand = Command.START
                        commandGeneration += 1L
                        launchLocked()
                    } else if (worker?.isAlive == true &&
                        (workerRetiring || process?.isAliveCompat() == false)) {
                        clearAutoRestartLocked()
                        latestCommand = Command.START
                        commandGeneration += 1L
                        invalidateTeardownLeaseLocked()
                        pendingStart = true
                        pendingRestart = false
                        pendingRestartGeneration = null
                        activeTeardownGeneration = commandGeneration
                        activeTeardownProcessGeneration = currentProcessCommandGeneration()
                        stopping = false
                    }
                }
            }
        }
        return if (action == ACTION_STOP) START_NOT_STICKY else START_STICKY
    }

    override fun onDestroy() {
        HermesRuntime.removeListener(notifier)
        synchronized(lifecycleLock) {
            synchronized(processWidePublicationLock) {
                synchronized(processWideCommandLock) {
                    val localState = worker != null || process != null || processOwner != null || pendingProcessLaunch != null
                    val ownsTeardown = processWideTeardownOwner === serviceOwnerToken
                    val ownsHandoff = processWideHandoffClaimedOwner.get() === serviceOwnerToken
                    val commandCurrent = serviceProcessCommandGeneration == processWideCommandGeneration.get()
                    val foreignTeardown = (processWideTeardownOwner != null && !ownsTeardown) ||
                        (processWideHandoffClaimedOwner.get() != null && !ownsHandoff)
                    val suppressRejectedDestroy = ignoreDestroyForRejectedHandoff &&
                        !localState && !ownsTeardown && !ownsHandoff
                    if (suppressRejectedDestroy || !commandCurrent || foreignTeardown ||
                        (!localState && !ownsTeardown && !ownsHandoff)) {
                        false
                    } else {
                        val generation = processWideCommandGeneration.incrementAndGet()
                        processWideLastCommand.set(Command.DESTROY)
                        processWidePendingStart.set(false)
                        processWideHandoffPending.set(false)
                        processWideHandoffClaimedOwner.set(null)
                        serviceProcessCommandGeneration = generation
                        clearAutoRestartLocked()
                        latestCommand = Command.DESTROY
                        commandGeneration += 1L
                        pendingStart = false
                        pendingRestart = false
                        pendingRestartGeneration = null
                        requestTeardownLocked(0, restart = false, stopSelfWhenDone = false)
                        true
                    }
                }
            }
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
        val processCommandGeneration = currentProcessCommandGeneration()
        if (!isProcessCommandCurrent(processCommandGeneration) ||
            latestCommand !in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)) {
            pendingStart = false
            pendingRestart = false
            pendingRestartGeneration = null
            return
        }
        if (processWideStartHandoffPending() && !processWideStartHandoffClaimedByThisService()) {
            pendingStart = true
            return
        }
        if ((processWideTeardownRequested.get() || processWideTeardownFence.isLocked) &&
            !processWideTeardownFence.isHeldByCurrentThread) {
            pendingStart = true
            queueProcessWideStart()
            return
        }
        stopping = false
        workerRetiring = false
        pendingStart = false
        pendingRestart = false
        pendingRestartGeneration = null
        terminalFailureGeneration = null
        val generation = commandGeneration
        worker = thread(name = "hermes-runtime") { runRuntime(generation, processCommandGeneration) }
    }

    private fun requestTeardownLocked(startId: Int, restart: Boolean, stopSelfWhenDone: Boolean = true) {
        clearAutoRestartLocked()
        val teardownCommandGeneration = commandGeneration
        val lease = markProcessWideTeardownRequested(teardownCommandGeneration)
        installTeardownLeaseLocked(lease)
        if (lease.owner && stopSelfWhenDone) processWideTeardownStopSelfWhenDone = true
        activeTeardownGeneration = teardownCommandGeneration
        activeTeardownProcessGeneration = currentProcessCommandGeneration()
        teardownStartId = startId
        pendingRestart = restart
        pendingStart = restart
        pendingRestartGeneration = null
        if (restart) {
            // Keep an explicit restart intent newer than the teardown lease. A
            // failed cleanup must preserve this intent for the retry that proves
            // the old process is gone.
            commandGeneration += 1L
            pendingRestartGeneration = commandGeneration
        }
        stopping = true
        if (!lease.owner) {
            if (restart) queueProcessWideStart()
            attachToTeardownLocked(lease, startId, stopSelfWhenDone)
            return
        }
        if (teardownInProgress) {
            if (!restart && stopSelfWhenDone) attachToTeardownLocked(lease, startId, stopSelfWhenDone = true)
            return
        }
        teardownInProgress = true
        thread(name = if (restart) "hermes-restart" else "hermes-stop") {
            teardownLoop(stopSelfWhenDone)
        }
    }

    private fun attachToTeardownLocked(lease: TeardownLease, startId: Int, stopSelfWhenDone: Boolean) {
        installTeardownLeaseLocked(lease)
        if (teardownInProgress) {
            if (stopSelfWhenDone) {
                thread(name = "hermes-stop-follower") {
                    awaitTeardownHandoff(lease, startId, stopSelfWhenDone = true)
                }
            }
            return
        }
        teardownInProgress = true
        thread(name = "hermes-teardown-follower") {
            awaitTeardownHandoff(lease, startId, stopSelfWhenDone)
        }
    }

    private fun invalidateTeardownLeaseLocked() {
        activeTeardownLeaseEpoch = -1L
        activeTeardownLeaseCommandGeneration = -1L
        activeTeardownLeaseLocalGeneration = -1L
    }

    private fun installTeardownLeaseLocked(lease: TeardownLease) {
        activeTeardownLeaseEpoch = lease.epoch
        activeTeardownLeaseCommandGeneration = lease.commandGeneration
        activeTeardownLeaseLocalGeneration = lease.localGeneration
    }

    private fun isCurrentTeardownLeaseLocked(lease: TeardownLease): Boolean =
        teardownInProgress &&
            activeTeardownLeaseEpoch == lease.epoch &&
            activeTeardownLeaseCommandGeneration == lease.commandGeneration &&
            activeTeardownLeaseLocalGeneration == lease.localGeneration

    private fun capturePendingStart(expectedCommandGeneration: Long): PendingStartSnapshot? =
        synchronized(processWideCommandLock) {
            val generation = processWideCommandGeneration.get()
            val command = processWideLastCommand.get()
            if (generation > expectedCommandGeneration &&
                processWidePendingStart.get() &&
                command in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)) {
                PendingStartSnapshot(generation, command)
            } else {
                null
            }
        }

    private fun consumePendingStart(snapshot: PendingStartSnapshot): Boolean =
        synchronized(processWideCommandLock) {
            processWideCommandGeneration.get() == snapshot.generation &&
                processWidePendingStart.get() &&
                processWideLastCommand.get() == snapshot.command
        }

    private fun preservePendingStart(expectedCommandGeneration: Long, expectedLocalGeneration: Long): Boolean {
        val processSnapshot = capturePendingStart(expectedCommandGeneration)
        val processPreserved = processSnapshot != null && consumePendingStart(processSnapshot)
        val processGeneration = processSnapshot?.generation ?: currentProcessCommandGeneration()
        var preserved = false
        synchronized(lifecycleLock) {
            val localPreserved = commandGeneration != expectedLocalGeneration &&
                pendingStart &&
                latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)
            val restartPreserved = pendingRestart &&
                pendingRestartGeneration == commandGeneration &&
                latestCommand == Command.RESTART
            val processStillCurrent = processPreserved &&
                latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)
            if (processStillCurrent || localPreserved || restartPreserved) {
                pendingStart = true
                pendingRestart = pendingRestart || latestCommand == Command.RESTART
                activeTeardownGeneration = commandGeneration
                activeTeardownProcessGeneration = processGeneration
                stopping = true
                preserved = true
            } else if (commandGeneration == expectedLocalGeneration) {
                pendingStart = false
                pendingRestart = false
                pendingRestartGeneration = null
                stopping = true
            }
        }
        return preserved
    }

    private fun awaitTeardownHandoff(lease: TeardownLease, startId: Int, stopSelfWhenDone: Boolean) {
        var interrupted = false
        while (true) {
            try {
                lease.completion.await()
                break
            } catch (_: InterruptedException) {
                interrupted = true
            }
        }
        val success = lease.result.get() == true
        var currentLease = synchronized(lifecycleLock) { isCurrentTeardownLeaseLocked(lease) }
        if (!currentLease) {
            if (success && stopSelfWhenDone) {
                if (stopSelfResult(startId)) stopForegroundCompat()
            }
            if (interrupted) Thread.currentThread().interrupt()
            return
        }
        val preservedStart = !success && preservePendingStart(lease.commandGeneration, lease.localGeneration)
        var launchAfterHandoff = false
        synchronized(lifecycleLock) {
            if (!isCurrentTeardownLeaseLocked(lease)) {
                currentLease = false
            } else {
                teardownInProgress = false
                if (!success) {
                    if (!preservedStart) {
                        stopping = true
                        pendingStart = false
                        pendingRestart = false
                        pendingRestartGeneration = null
                    } else {
                        stopping = true
                    }
                } else {
                    stopping = false
                    if (pendingStart && latestCommand == Command.START &&
                        processWideStartHandoffClaimedByThisService() && worker?.isAlive != true) {
                        pendingStart = false
                        pendingRestartGeneration = null
                        commandGeneration += 1L
                        launchAfterHandoff = true
                    }
                }
            }
        }
        if (!currentLease) {
            if (success && stopSelfWhenDone) {
                if (stopSelfResult(startId)) stopForegroundCompat()
            }
            if (interrupted) Thread.currentThread().interrupt()
            return
        }
        if (launchAfterHandoff) {
            synchronized(lifecycleLock) { launchLocked() }
        }
        if (success && stopSelfWhenDone) {
            if (stopSelfResult(startId)) stopForegroundCompat()
        }
        if (interrupted) Thread.currentThread().interrupt()
    }

    private fun clearAutoRestartLocked() {
        autoRestartLease = null
        autoRestartOwnerGeneration = null
        autoRestartOwner = null
    }

    private fun fenceTerminalFailure(generation: Long) {
        synchronized(lifecycleLock) {
            if (commandGeneration == generation) {
                terminalFailureGeneration = generation
                if (worker === Thread.currentThread()) workerRetiring = true
                pendingStart = false
            }
        }
    }

    private fun recordProcessCommand(command: Command): Long {
        synchronized(processWidePublicationLock) {
            synchronized(processWideCommandLock) {
                val generation = processWideCommandGeneration.incrementAndGet()
                processWideLastCommand.set(command)
                processWideHandoffPending.set(false)
                processWideHandoffClaimedOwner.set(null)
                if (command == Command.STOP || command == Command.DESTROY) processWidePendingStart.set(false)
                serviceProcessCommandGeneration = generation
                return generation
            }
        }
    }

    private fun acceptTeardownHandoff(intent: Intent?): Boolean {
        val epoch = intent?.getLongExtra(EXTRA_TEARDOWN_EPOCH, -1L) ?: return false
        val generation = intent.getLongExtra(EXTRA_TEARDOWN_GENERATION, -1L)
        val token = intent.getStringExtra(EXTRA_TEARDOWN_TOKEN) ?: return false
        return synchronized(processWidePublicationLock) {
            synchronized(processWideCommandLock) {
                if (epoch != processWideTeardownEpoch.get() ||
                    token != processWideTeardownToken ||
                    processWideTeardownOwner != null ||
                    processWideCommandGeneration.get() != generation ||
                    !processWideHandoffPending.get() ||
                    (processWideLastCommand.get() != Command.START &&
                        processWideLastCommand.get() != Command.RESTART &&
                        processWideLastCommand.get() != Command.AUTO_RESTART)) {
                    false
                } else {
                    val acceptedGeneration = processWideCommandGeneration.incrementAndGet()
                    processWideLastCommand.set(Command.START)
                    processWidePendingStart.set(false)
                    processWideHandoffPending.set(false)
                    processWideHandoffClaimedOwner.set(serviceOwnerToken)
                    serviceProcessCommandGeneration = acceptedGeneration
                    true
                }
            }
        }
    }

    private fun claimAutoRestart(expectedGeneration: Long): Long? = synchronized(processWidePublicationLock) {
        synchronized(processWideCommandLock) {
            if (processWideCommandGeneration.get() != expectedGeneration ||
                (processWideLastCommand.get() != Command.START &&
                    processWideLastCommand.get() != Command.AUTO_RESTART) ||
                processWideTeardownOwner != null) {
                if (processWideTeardownOwner != null &&
                    processWideLastCommand.get() in setOf(Command.START, Command.AUTO_RESTART)) {
                    processWidePendingStart.set(true)
                }
                null
            } else {
                val next = processWideCommandGeneration.incrementAndGet()
                processWideLastCommand.set(Command.AUTO_RESTART)
                serviceProcessCommandGeneration = next
                next
            }
        }
    }

    private fun markProcessWideTeardownRequested(localGeneration: Long? = null): TeardownLease {
        val expectedLocalGeneration = localGeneration ?: synchronized(lifecycleLock) { commandGeneration }
        synchronized(processWidePublicationLock) {
            synchronized(processWideCommandLock) {
                if (processWideTeardownOwner == null) {
                    processWideTeardownOwner = serviceOwnerToken
                    processWideTeardownToken = UUID.randomUUID().toString()
                    processWideTeardownCompletion = CountDownLatch(1)
                    processWideTeardownResult = AtomicReference<Boolean?>(null)
                    processWideTeardownRequested.set(true)
                    processWideTeardownFailed = false
                    processWideHandoffClaimedOwner.set(null)
                    processWideTeardownEpoch.incrementAndGet()
                }
                return TeardownLease(
                    processWideTeardownEpoch.get(),
                    processWideCommandGeneration.get(),
                    expectedLocalGeneration,
                    processWideTeardownOwner === serviceOwnerToken,
                    processWideTeardownCompletion ?: CountDownLatch(0),
                    processWideTeardownResult ?: AtomicReference<Boolean?>(null),
                    processWideTeardownToken ?: "",
                )
            }
        }
    }

    private fun currentProcessCommandGeneration(): Long = synchronized(processWideCommandLock) {
        processWideCommandGeneration.get()
    }

    private fun processWideStartHandoffPending(): Boolean = synchronized(processWideCommandLock) {
        processWideHandoffPending.get() || processWideHandoffClaimedOwner.get() != null
    }

    private fun processWideStartHandoffClaimedByThisService(): Boolean = synchronized(processWideCommandLock) {
        processWideHandoffClaimedOwner.get() === serviceOwnerToken
    }

    private fun isProcessCommandCurrent(generation: Long): Boolean = synchronized(processWideCommandLock) {
        processWideCommandGeneration.get() == generation &&
            processWideLastCommand.get() != Command.STOP &&
            processWideLastCommand.get() != Command.DESTROY
    }

    private fun queueProcessWideStart() {
        synchronized(processWideCommandLock) {
            if (processWideLastCommand.get() != Command.STOP && processWideLastCommand.get() != Command.DESTROY) {
                processWidePendingStart.compareAndSet(false, true)
            }
        }
    }

    private fun releaseProcessWideTeardown(
        epoch: Long,
        success: Boolean,
        workerToWait: Thread? = null,
        stopSelfWhenDone: Boolean = false,
    ) {
        if (workerToWait != null && workerToWait === Thread.currentThread()) {
            // Keep the logical owner and completion gate until this retiring
            // worker has actually returned. The fence lock itself cannot be
            // transferred across threads, so successors remain blocked by the
            // owner/requested state while this thread finishes its finally path.
            if (processWideTeardownFence.isHeldByCurrentThread) {
                processWideTeardownFence.unlock()
            }
            thread(name = "hermes-teardown-owner-release") {
                var interrupted = false
                while (true) {
                    try {
                        workerToWait.join()
                        break
                    } catch (_: InterruptedException) {
                        interrupted = true
                    }
                }
                finalizeProcessWideTeardown(epoch, success, stopSelfWhenDone)
                if (interrupted) Thread.currentThread().interrupt()
            }
            return
        }
        if (processWideTeardownFence.isHeldByCurrentThread) {
            processWideTeardownFence.unlock()
        }
        finalizeProcessWideTeardown(epoch, success, stopSelfWhenDone)
    }

    private fun finalizeProcessWideTeardown(epoch: Long, success: Boolean, stopSelfWhenDone: Boolean = false) {
        var shouldStart = false
        var handoffGeneration = -1L
        var handoffToken = ""
        var retryNeeded = false
        var retryStopSelfWhenDone = stopSelfWhenDone
        synchronized(processWideCommandLock) {
            if (processWideTeardownEpoch.get() == epoch && processWideTeardownOwner === serviceOwnerToken) {
                processWideTeardownResult?.set(success)
                if (!success) {
                    // Keep the logical owner and gate until a later retry proves
                    // that the old worker and every descendant are gone.
                    processWideTeardownFailed = true
                    processWideTeardownRequested.set(true)
                    retryNeeded = true
                    retryStopSelfWhenDone = retryStopSelfWhenDone || processWideTeardownStopSelfWhenDone
                } else {
                    processWideTeardownFailed = false
                    processWideTeardownOwner = null
                    processWideTeardownRequested.set(false)
                    processWideTeardownStopSelfWhenDone = false
                    if (processWidePendingStart.compareAndSet(true, false) &&
                        processWideLastCommand.get() != Command.STOP &&
                        processWideLastCommand.get() != Command.DESTROY) {
                        processWideHandoffPending.set(true)
                        processWideHandoffClaimedOwner.set(null)
                        shouldStart = true
                        handoffGeneration = processWideCommandGeneration.get()
                        handoffToken = processWideTeardownToken.orEmpty()
                    }
                    processWideTeardownCompletion?.countDown()
                }
            }
        }
        if (retryNeeded) {
            synchronized(lifecycleLock) {
                if (!teardownInProgress) {
                    teardownInProgress = true
                    stopping = true
                    activeTeardownGeneration = commandGeneration
                    activeTeardownProcessGeneration = currentProcessCommandGeneration()
                }
            }
            scheduleFailedTeardownRetry(stopSelfWhenDone = retryStopSelfWhenDone)
        }
        if (shouldStart) {
            dispatchTeardownStartIfCurrent(epoch, handoffGeneration, handoffToken)
        }
    }

    private fun dispatchTeardownStartIfCurrent(epoch: Long, generation: Long, token: String) {
        val current = synchronized(processWideCommandLock) {
            processWideTeardownEpoch.get() == epoch &&
                processWideHandoffPending.get() &&
                processWideCommandGeneration.get() == generation &&
                processWideLastCommand.get() in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)
        }
        if (current) dispatchTeardownStart(epoch, generation, token)
    }

    private fun dispatchTeardownStart(epoch: Long, generation: Long, token: String) {
        val intent = Intent(this, HermesService::class.java)
            .setAction(ACTION_START)
            .putExtra(EXTRA_TEARDOWN_HANDOFF, true)
            .putExtra(EXTRA_TEARDOWN_EPOCH, epoch)
            .putExtra(EXTRA_TEARDOWN_GENERATION, generation)
            .putExtra(EXTRA_TEARDOWN_TOKEN, token)
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(intent) else startService(intent)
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
            val processGeneration: Long
            synchronized(lifecycleLock) {
                generation = activeTeardownGeneration
                processGeneration = activeTeardownProcessGeneration
            }
            try {
                if (!stopRuntime(generation, stopSelfWhenDone)) {
                    if (processWideTeardownFailedForThisService()) {
                        scheduleFailedTeardownRetry(stopSelfWhenDone)
                        return
                    }
                    continue
                }
            } catch (cleanupFailure: Throwable) {
                log("停止清理未完成：$cleanupFailure")
                val preservedStart = preservePendingStart(processGeneration, generation)
                fail("运行环境停止清理未完成，请查看日志", updateError = "payload-stop-failed")
                synchronized(lifecycleLock) {
                    if (!preservedStart) {
                        pendingStart = false
                        pendingRestart = false
                        pendingRestartGeneration = null
                    }
                    stopping = true
                }
                scheduleFailedTeardownRetry(stopSelfWhenDone)
                return
            }
            var generationMatched = false
            var superseded = false
            synchronized(lifecycleLock) {
                if (generation == activeTeardownGeneration) {
                    generationMatched = true
                }
                if (generationMatched && (pendingStart || pendingRestart) &&
                    latestCommand != Command.STOP && latestCommand != Command.DESTROY) {
                    if (currentProcessCommandGeneration() != activeTeardownProcessGeneration) {
                        pendingStart = true
                        pendingRestart = pendingRestart || latestCommand == Command.RESTART
                        activeTeardownGeneration = commandGeneration
                        activeTeardownProcessGeneration = currentProcessCommandGeneration()
                        stopping = true
                        superseded = true
                    } else {
                        val launchAllowed = isProcessCommandCurrent(currentProcessCommandGeneration()) &&
                            latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)
                        if (!launchAllowed) {
                            pendingStart = false
                            pendingRestart = false
                            pendingRestartGeneration = null
                            teardownInProgress = false
                            stopping = false
                            if (stopSelfWhenDone && latestCommand != Command.DESTROY) {
                                if (stopSelfResult(teardownStartId)) stopForegroundCompat()
                            }
                            return
                        }
                        pendingStart = false
                        pendingRestart = false
                        pendingRestartGeneration = null
                        teardownInProgress = false
                        stopping = false
                        crashTimes.clear()
                        if (processWideStartHandoffPending()) {
                            if (processWideStartHandoffClaimedByThisService() &&
                                isProcessCommandCurrent(currentProcessCommandGeneration()) &&
                                latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)) {
                                launchLocked()
                            }
                            return
                        }
                        if (isProcessCommandCurrent(currentProcessCommandGeneration()) &&
                            latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART)) {
                            launchLocked()
                        } else {
                            pendingStart = false
                            pendingRestart = false
                            pendingRestartGeneration = null
                        }
                        return
                    }
                }
                if (generationMatched && !superseded) {
                    teardownInProgress = false
                    stopping = false
                    if (stopSelfWhenDone && latestCommand != Command.DESTROY) {
                        if (stopSelfResult(teardownStartId)) stopForegroundCompat()
                    }
                    return
                }
            }
            if (superseded) continue
            // A newer command superseded the teardown while process cleanup ran.
            // Re-read the active generation outside the synchronized block.
            continue
        }
    }

    private fun processWideTeardownFailedForThisService(): Boolean = synchronized(processWideCommandLock) {
        processWideTeardownFailed && processWideTeardownOwner === serviceOwnerToken
    }

    private fun scheduleFailedTeardownRetry(stopSelfWhenDone: Boolean) {
        val schedule = synchronized(lifecycleLock) {
            if (!teardownInProgress || !processWideTeardownFailedForThisService() || failedTeardownRetryScheduled) {
                false
            } else {
                failedTeardownRetryScheduled = true
                true
            }
        }
        if (!schedule) return
        thread(name = "hermes-teardown-retry") {
            try {
                Thread.sleep(500L)
            } catch (_: InterruptedException) {
                synchronized(lifecycleLock) { failedTeardownRetryScheduled = false }
                return@thread
            }
            try {
                val retry = synchronized(lifecycleLock) {
                    teardownInProgress && processWideTeardownFailedForThisService()
                }
                if (retry) {
                    // This retry owns the scheduling slot only until the
                    // teardown loop starts. A failed retry must be able to
                    // rearm another bounded attempt before this thread exits.
                    synchronized(lifecycleLock) { failedTeardownRetryScheduled = false }
                    try {
                        teardownLoop(stopSelfWhenDone)
                    } catch (failure: Throwable) {
                        log("停止重试未完成：$failure")
                        scheduleFailedTeardownRetry(stopSelfWhenDone)
                    }
                }
            } finally {
                synchronized(lifecycleLock) {
                    if (!processWideTeardownFailedForThisService()) failedTeardownRetryScheduled = false
                }
            }
        }
    }

    private fun retainFailedTeardownForRetry(generation: Long?) {
        val retryGeneration = generation ?: synchronized(lifecycleLock) { commandGeneration }
        val retryProcessGeneration = currentProcessCommandGeneration()
        val lease = markProcessWideTeardownRequested(retryGeneration)
        if (lease.owner) {
            synchronized(processWideCommandLock) {
                if (processWideTeardownOwner === serviceOwnerToken) {
                    processWideTeardownFailed = true
                    processWideTeardownRequested.set(true)
                }
            }
        }
        synchronized(lifecycleLock) {
            activeTeardownGeneration = retryGeneration
            activeTeardownProcessGeneration = retryProcessGeneration
            stopping = true
            teardownInProgress = true
        }
        scheduleFailedTeardownRetry(stopSelfWhenDone = false)
    }

    private fun scheduleAutoRestart(generation: Long, processCommandGeneration: Long, delayMs: Long) {
        val failedWorker = Thread.currentThread()
        val lease = AutoRestartLease(generation, processCommandGeneration, failedWorker)
        val ownsFailure = synchronized(lifecycleLock) {
            val eligible = generation == commandGeneration &&
                isProcessCommandCurrent(processCommandGeneration) &&
                (latestCommand == Command.START || latestCommand == Command.AUTO_RESTART) &&
                !stopping && !teardownInProgress && worker === failedWorker
            if (eligible) {
                autoRestartLease = lease
                autoRestartOwnerGeneration = generation
                autoRestartOwner = failedWorker
            }
            eligible
        }
        if (!ownsFailure) return
        thread(name = "hermes-relaunch") {
            var failedWorkerTerminated = false
            try {
                failedWorker.join()
                failedWorkerTerminated = true
                Thread.sleep(delayMs)
            } catch (_: InterruptedException) {
                synchronized(lifecycleLock) {
                    if (autoRestartLease === lease) clearAutoRestartLocked()
                }
                return@thread
            }
            synchronized(lifecycleLock) {
                val ownsFailure = autoRestartLease === lease &&
                    autoRestartOwnerGeneration == generation &&
                    autoRestartOwner === lease.failedWorker &&
                    failedWorkerTerminated && !lease.failedWorker.isAlive &&
                    commandGeneration == generation &&
                    isProcessCommandCurrent(processCommandGeneration) &&
                    (latestCommand == Command.START || latestCommand == Command.AUTO_RESTART) &&
                    !stopping && !teardownInProgress
                if (ownsFailure) {
                    val claimedGeneration = claimAutoRestart(processCommandGeneration)
                    if (claimedGeneration != null) {
                        clearAutoRestartLocked()
                        commandGeneration += 1L
                        latestCommand = Command.AUTO_RESTART
                        launchLocked()
                    }
                }
            }
        }
    }

    private fun runRuntime(generation: Long, processCommandGeneration: Long) {
        val installer = PayloadInstaller(this)
        var readyFile: File? = null
        var attemptedRoot: String? = null
        var launchedProcess: java.lang.Process? = null
        var pump: Thread? = null
        var expectedPendingGeneration: Long? = null
        var launchedOwnerToken: String? = null
        try {
            requireGeneration(generation)
            if (!isProcessCommandCurrent(processCommandGeneration)) throw PayloadInstaller.InstallCancelledException()
            attemptedRoot = installer.root.absolutePath
            if (!installer.hasPayload()) {
                throw IOException("这个安装包没有内置 Hermes 运行时（构建时缺少 payload）")
            }
            val includedManifest = installer.manifest()
            if (installer.activeSlotId() == null) quiescePayload(installer.root.absolutePath)
            val legacyResult = installer.migrateLegacy({
                !isGenerationCurrent(generation) ||
                    !isProcessCommandCurrent(processCommandGeneration) ||
                    processWideTeardownRequested.get()
            }, ::quiescePayload)
            if (legacyResult == PayloadInstaller.LegacyMigrationResult.NO_TRUSTED_MANIFEST) {
                log("旧版运行环境缺少可信 manifest/sidecar；本次升级不提供 previous-good fallback")
            }
            requireGeneration(generation)
            val recovery = recoverPendingIfTeardownFree(installer, generation, processCommandGeneration) ?: return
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
            HermesRuntime.update { it.copy(exitCode = null) }

            quiescePayload(installer.root.absolutePath)
            requireGeneration(generation)
            installer.pruneStaleSlots(::quiescePayload)
            // Pruning can promote previous-good after deleting a corrupt active
            // slot. Refresh the root before any install or launch decisions.
            attemptedRoot = installer.root.absolutePath

            requireGeneration(generation)
            val needsInstall = installer.needsInstall(manifest)
            val canReuse = installer.canReuseSlot(manifest)
            if (needsInstall && !canReuse) {
                val payloadBytes = manifest.optLong("total_bytes", 0L).coerceAtLeast(0L)
                val need = payloadBytes * 2L + 200L * 1024 * 1024
                val free = filesDir.usableSpace
                if (free < need) {
                    if (!isGenerationCurrent(generation)) return
                    fenceTerminalFailure(generation)
                    failIfCurrent(
                        "存储空间不足：需要约 ${need / 1_000_000} MB，当前可用 ${free / 1_000_000} MB",
                        generation,
                        processCommandGeneration,
                    )
                    return
                }
            }
            if (needsInstall) {
                requireGeneration(generation)
                HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.INSTALLING, progress = 0f, message = "首次运行，正在解压运行环境…") }
                try {
                    expectedPendingGeneration = installer.install(
                        manifest,
                        { p, label -> HermesRuntime.update { it.copy(progress = p, message = label) } },
                        {
                            !isGenerationCurrent(generation) ||
                                !isProcessCommandCurrent(processCommandGeneration) ||
                                processWideTeardownRequested.get()
                        },
                        ::quiescePayload,
                        processWidePublicationLock,
                    )
                } catch (cancellation: PayloadInstaller.InstallCancelledException) {
                    if (cancellation.expectedPendingGeneration != null) {
                        expectedPendingGeneration = cancellation.expectedPendingGeneration
                    }
                    throw cancellation
                }
                requireGeneration(generation)
                attemptedRoot = installer.root.absolutePath
                log("运行环境已安装：$payloadId")
            }
            if (!isGenerationCurrent(generation)) {
                if (installer.activationPending() && expectedPendingGeneration != null) {
                    installer.markPendingActivationCancelled(
                        expectedPendingGeneration,
                        payloadId,
                        processWidePublicationLock,
                    )
                    val rollback = rollbackIfTeardownFree(
                        installer,
                        generation,
                        processCommandGeneration,
                        attemptedRoot,
                        launchedOwnerToken,
                        ::quiescePayload,
                        rejectFailed = false,
                        expectedPendingGeneration = expectedPendingGeneration,
                    ) ?: return
                    if (rollback.committed) {
                        val published = publishManifestIdentityIfCurrent(
                            installer,
                            installer.installedManifest() ?: org.json.JSONObject(),
                            "payload-install-cancelled",
                            generation,
                            processCommandGeneration,
                            launchedOwnerToken,
                        )
                        if (published && rollback.slotId != null) {
                            log("停止期间取消运行环境激活，恢复 previous-good：${rollback.slotId}")
                        }
                    }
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
            launchedOwnerToken = ownerToken
            HermesRuntime.update {
                it.copy(phase = HermesRuntime.Phase.STARTING, progress = -1f, port = port, token = "", webCookie = "",
                    message = "正在启动 Hermes…", startedAt = System.currentTimeMillis())
            }
            acquireWakeLock()

            val launchRoot = attemptedRoot
                ?: throw IOException("payload root unavailable before launch")
            val cmd = RuntimeEnv.command(File(launchRoot), manifest, port)
            val pb = ProcessBuilder(ProcUtil.gatedCommand(cmd))
                .directory(RuntimeEnv.home(this))
                .redirectErrorStream(true)
            val env = pb.environment()
            RuntimeEnv.SCRUB.forEach { env.remove(it) }
            env.putAll(RuntimeEnv.environment(this, File(launchRoot), manifest, token))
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
            processWideTeardownFence.lock()
            try {
                synchronized(lifecycleLock) {
                    if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration) ||
                        processWideTeardownRequested.get()) {
                        throw PayloadInstaller.InstallCancelledException()
                    }
                    // A failed start leaves no durable empty owner. Until the gate
                    // opens, the exact Process handle is sufficient to cancel the
                    // blocked shell, which cannot yet have payload descendants.
                    proc = pb.start()
                    launchedProcess = proc
                    process = proc
                    processGeneration = generation
                    processRoot = launchRoot
                    pendingProcessLaunch = PendingProcessLaunch(proc, launchRoot, ownerToken, generation)
                    if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration) ||
                        processWideTeardownRequested.get()) {
                        throw PayloadInstaller.InstallCancelledException()
                    }
                }
            } finally {
                processWideTeardownFence.unlock()
            }
            val child = ProcUtil.findOwnedChild(ownerToken)
                ?: throw IOException("Hermes runtime child owner was not observed before timeout")
            if (child.pid <= 0 || child.startTime <= 0L) {
                throw IOException("Hermes runtime child owner identity is invalid")
            }
            val childPid = child.pid
            val childStartTime = child.startTime
            val launchedLineage = ProcUtil.captureOwnedLineage(launchRoot, ownerToken, ProcUtil.list())
            if (launchedLineage.identities.isEmpty() || !launchedLineage.identities.containsKey(childPid)) {
                throw IOException("Hermes runtime owner lineage was not observed before launch publication")
            }
            synchronized(lifecycleLock) {
                synchronized(processWidePublicationLock) {
                    val pending = pendingProcessLaunch
                    if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration) ||
                        pending == null || !pendingLaunchIsCurrentLocked(pending) || pending.ownerToken != ownerToken) {
                        throw PayloadInstaller.InstallCancelledException()
                    }
                    if (!ProcUtil.isCurrent(childPid, childStartTime, ownerToken, launchRoot)) {
                        throw IOException("pending process identity changed before launch publication")
                    }
                    // No runtime code executes before this complete, nonempty
                    // identity is durable. Discovery/persistence failures retain
                    // the blocked launch handle for normal cleanup and STOP.
                    if (launchedLineage.unresolved) {
                        throw IOException("Hermes runtime owner lineage is unresolved before launch publication")
                    }
                    writeProcessOwnerRecord(launchRoot, ownerToken, launchedLineage.identities, launchedLineage.unresolved)
                    pid = childPid
                    processOwner = ProcessOwner(
                        proc,
                        childPid,
                        childStartTime,
                        launchRoot,
                        ownerToken,
                        launchedLineage,
                        generation,
                    )
                    pendingProcessLaunch = null
                    proc.outputStream.use { gate ->
                        gate.write((ownerToken + "\n").toByteArray(Charsets.UTF_8))
                        gate.flush()
                    }
                }
            }
            HermesRuntime.update { it.copy(pid = pid) }
            pump = thread(name = "hermes-log") { pumpLog(proc) }

            if (waitHealthy(
                    port,
                    proc,
                    ready,
                    generation,
                    processCommandGeneration,
                    launchRoot,
                    ownerToken,
                    launchedLineage,
                )) {
                val cookie = ready.readText()
                ready.delete()
                when (publishRunningIfCurrent(
                    installer,
                    manifest,
                    updateError,
                    proc,
                    cookie,
                    generation,
                    processCommandGeneration,
                    expectedPendingGeneration,
                )) {
                    RunningPublicationResult.COMMAND_CANCELLED ->
                        throw PayloadInstaller.InstallCancelledException(expectedPendingGeneration, payloadId)
                    RunningPublicationResult.PUBLISHED -> log("Hermes 已就绪：http://127.0.0.1:$port")
                }

            } else {
                throw IOException("运行环境未通过启动健康检查")
            }
            val code = waitForProcessExit(proc, launchRoot, ownerToken, launchedLineage)
            markWorkerRetiring()
            stopOwnedProcess(attemptedRoot, generation, proc, processCommandGeneration, ownerToken)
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
                fenceTerminalFailure(generation)
                failIfCurrent(
                    "Hermes 进程意外退出（代码 $code$hint），请查看日志",
                    generation,
                    processCommandGeneration,
                    code,
                    expectedOwnerToken = launchedOwnerToken,
                )
            }
        } catch (t: Throwable) {
            log("错误：${t}")
            try {
                val cancellation = t as? PayloadInstaller.InstallCancelledException
                if (cancellation != null && cancellation.expectedPendingGeneration != null) {
                    expectedPendingGeneration = cancellation.expectedPendingGeneration
                }
                if (expectedPendingGeneration != null) {
                    try {
                        installer.markPendingActivationCancelled(
                            expectedPendingGeneration!!,
                            cancellation?.expectedPendingPayloadId,
                            processWidePublicationLock,
                        )
                    } catch (provenanceFailure: Throwable) {
                        log("取消 provenance 写入失败：$provenanceFailure")
                    }
                }
                markWorkerRetiring()
                stopOwnedProcess(attemptedRoot, generation, launchedProcess, processCommandGeneration, launchedOwnerToken)
                pump?.join(2000)
                val cancelled = !isGenerationCurrent(generation) ||
                    !isProcessCommandCurrent(processCommandGeneration) ||
                    t is PayloadInstaller.InstallCancelledException ||
                    cancellation != null
                if (cancelled) {
                    val activationPending = installer.activationPending()
                    if (activationPending && expectedPendingGeneration == null) {
                        failIfCurrent(
                            "运行环境激活状态未完成，拒绝发布未提交 payload",
                            generation,
                            processCommandGeneration,
                            updateError = "payload-recovery-pending",
                            expectedOwnerToken = launchedOwnerToken,
                        )
                        return
                    }
                    if (activationPending) {
                        if (expectedPendingGeneration != null) {
                            installer.markPendingActivationCancelled(
                                expectedPendingGeneration,
                                cancellation?.expectedPendingPayloadId,
                                processWidePublicationLock,
                            )
                        }
                        val rollback = rollbackIfTeardownFree(
                            installer,
                            generation,
                            processCommandGeneration,
                            attemptedRoot,
                            launchedOwnerToken,
                            ::quiescePayload,
                            rejectFailed = false,
                            expectedPendingGeneration = expectedPendingGeneration,
                        ) ?: return
                        if (rollback.committed) {
                            val published = publishManifestIdentityIfCurrent(
                                installer,
                                installer.installedManifest() ?: org.json.JSONObject(),
                                "payload-install-cancelled",
                                generation,
                                processCommandGeneration,
                                launchedOwnerToken,
                            )
                            if (published && rollback.slotId != null) {
                                log("运行环境安装已取消，恢复 previous-good：${rollback.slotId}")
                            }
                        }
                    } else {
                        publishManifestIdentityIfCurrent(
                            installer,
                            installer.installedManifest() ?: org.json.JSONObject(),
                            "payload-install-cancelled",
                            generation,
                            processCommandGeneration,
                            launchedOwnerToken,
                        )
                    }
                    return
                }
                val activationPending = installer.activationPending()
                if (activationPending && expectedPendingGeneration == null) {
                    fenceTerminalFailure(generation)
                    failIfCurrent(
                        "运行环境激活状态未完成，拒绝发布未提交 payload",
                        generation,
                        processCommandGeneration,
                        updateError = "payload-recovery-pending",
                        expectedOwnerToken = launchedOwnerToken,
                    )
                    return
                }
                if (activationPending) {
                    val rollback = rollbackIfTeardownFree(
                        installer,
                        generation,
                        processCommandGeneration,
                        attemptedRoot,
                        launchedOwnerToken,
                        ::quiescePayload,
                        expectedPendingGeneration = expectedPendingGeneration,
                    ) ?: return
                    if (rollback.committed) {
                        val restoredManifest = installer.installedManifest()
                        if (restoredManifest != null) {
                            val published = publishManifestIdentityIfCurrent(
                                installer,
                                restoredManifest,
                                "payload-activation-rollback",
                                generation,
                                processCommandGeneration,
                                launchedOwnerToken,
                            )
                            if (published && rollback.slotId != null) {
                                log("运行环境激活失败，已回滚到 ${rollback.slotId}，重新启动 previous-good")
                                queueRollbackRestart(generation, processCommandGeneration)
                                return
                            }
                        }
                    }
                } else {
                    publishManifestIdentityIfCurrent(
                        installer,
                        installer.installedManifest() ?: org.json.JSONObject(),
                        "payload-activation-failed",
                        generation,
                        processCommandGeneration,
                        launchedOwnerToken,
                    )
                }
            } catch (recoveryFailure: Throwable) {
                // Do not activate another slot while quiescence or state durability is uncertain.
                log("回滚未完成：${recoveryFailure}")
                if (expectedPendingGeneration != null) {
                    try {
                        installer.markPendingActivationCancelled(
                            expectedPendingGeneration!!,
                            (t as? PayloadInstaller.InstallCancelledException)?.expectedPendingPayloadId,
                            processWidePublicationLock,
                        )
                    } catch (provenanceFailure: Throwable) {
                        log("取消 provenance 重试写入失败：$provenanceFailure")
                    }
                }
                val preservedStart = preservePendingStart(processCommandGeneration, generation)
                synchronized(lifecycleLock) {
                    if (!preservedStart) {
                        pendingStart = false
                        pendingRestart = false
                        pendingRestartGeneration = null
                    }
                    // This branch means cleanup or rollback failed. Keep the
                    // service blocked even when a newer START was preserved;
                    // only a process-wide retry may admit its replacement.
                    stopping = true
                    teardownInProgress = true
                }
                if (!preservedStart) fenceTerminalFailure(generation)
                retainFailedTeardownForRetry(generation)
                failIfCurrent(
                    "运行环境清理或回滚未完成，请查看日志",
                    generation,
                    processCommandGeneration,
                    updateError = "payload-recovery-failed",
                    expectedOwnerToken = launchedOwnerToken,
                )
                return
            }
            fenceTerminalFailure(generation)
            failIfCurrent(
                t.message ?: t.toString(),
                generation,
                processCommandGeneration,
                updateError = "payload-activation-failed",
                expectedOwnerToken = launchedOwnerToken,
            )
        } finally {
            readyFile?.let { it.delete(); File(it.parentFile, "${it.nameWithoutExtension}.tmp").delete() }
            releaseWakeLock()
            finishRuntimeWorker()
        }
    }

    private fun publishRunningIfCurrent(
        installer: PayloadInstaller,
        manifest: org.json.JSONObject,
        updateError: String,
        proc: java.lang.Process,
        cookie: String,
        generation: Long,
        processCommandGeneration: Long,
        expectedPendingGeneration: Long?,
    ): RunningPublicationResult {
        synchronized(lifecycleLock) {
            synchronized(processWidePublicationLock) {
                if (generation != commandGeneration || stopping ||
                    !isProcessCommandCurrent(processCommandGeneration)) {
                    return RunningPublicationResult.COMMAND_CANCELLED
                }
                val owner = processOwner
                    ?: throw UnexpectedRunningPublicationException("Hermes process owner disappeared before RUNNING publication")
                if (owner.process !== proc) {
                    throw UnexpectedRunningPublicationException("Hermes process owner changed before RUNNING publication")
                }
                if (!proc.isAliveCompat()) {
                    throw UnexpectedRunningPublicationException("Hermes process exited before RUNNING publication")
                }
                if (!ownerIsCurrentLocked(owner)) {
                    throw UnexpectedRunningPublicationException("Hermes process identity changed before RUNNING publication")
                }
                if (!installer.markHealthy(
                        expectedPendingGeneration,
                        ::quiescePayload,
                        processWidePublicationLock,
                    )) {
                    throw UnexpectedRunningPublicationException("payload healthy-state CAS failed before RUNNING publication")
                }
                applyManifestIdentity(installer, manifest, updateError)
                HermesRuntime.update {
                    it.copy(
                        phase = HermesRuntime.Phase.RUNNING,
                        webCookie = cookie,
                        message = "运行中",
                        pid = owner.pid,
                    )
                }
                return RunningPublicationResult.PUBLISHED
            }
        }
    }

    private fun markWorkerRetiring() {
        synchronized(lifecycleLock) {
            if (worker === Thread.currentThread()) workerRetiring = true
        }
    }

    private fun finishRuntimeWorker() {
        val retiredWorker = Thread.currentThread()
        var scheduleReplacement = false
        synchronized(lifecycleLock) {
            if (worker !== retiredWorker) return
            val terminalFailure = terminalFailureGeneration == commandGeneration
            scheduleReplacement = pendingStart &&
                !terminalFailure &&
                latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART) &&
                !stopping && !teardownInProgress &&
                !processWideTeardownRequested.get() &&
                autoRestartLease == null &&
                isProcessCommandCurrent(currentProcessCommandGeneration())
            if (!scheduleReplacement) {
                worker = null
                workerRetiring = false
            }
        }
        if (scheduleReplacement) scheduleLaunchAfterWorkerExit(retiredWorker)
    }

    private fun scheduleLaunchAfterWorkerExit(retiredWorker: Thread) {
        thread(name = "hermes-runtime-replacement") {
            var interrupted = false
            while (true) {
                try {
                    retiredWorker.join()
                    break
                } catch (_: InterruptedException) {
                    interrupted = true
                }
            }
            synchronized(lifecycleLock) {
                if (worker !== retiredWorker) return@synchronized
                worker = null
                workerRetiring = false
                val terminalFailure = terminalFailureGeneration == commandGeneration
                if (pendingStart && !terminalFailure && latestCommand in setOf(Command.START, Command.RESTART, Command.AUTO_RESTART) && !stopping && !teardownInProgress &&
                    !processWideTeardownRequested.get() &&
                    isProcessCommandCurrent(currentProcessCommandGeneration()) &&
                    (!processWideStartHandoffPending() || processWideStartHandoffClaimedByThisService())) {
                    pendingStart = false
                    launchLocked()
                }
            }
            if (interrupted) Thread.currentThread().interrupt()
        }
    }

    private fun queueRollbackRestart(generation: Long, processCommandGeneration: Long): Boolean {
        synchronized(lifecycleLock) {
            if (generation != commandGeneration || stopping || teardownInProgress ||
                !isProcessCommandCurrent(processCommandGeneration)) {
                return false
            }
            pendingStart = true
            pendingRestart = true
            pendingRestartGeneration = commandGeneration
            activeTeardownGeneration = commandGeneration
            activeTeardownProcessGeneration = processCommandGeneration
        }
        queueProcessWideStart()
        return true
    }

    private fun rollbackIfTeardownFree(
        installer: PayloadInstaller,
        generation: Long,
        processCommandGeneration: Long,
        expectedRoot: String?,
        expectedOwnerToken: String?,
        beforeDiscard: (String, () -> Boolean) -> Unit,
        rejectFailed: Boolean = true,
        expectedPendingGeneration: Long? = null,
    ): PayloadInstaller.RollbackResult? = synchronized(lifecycleLock) {
        synchronized(processWidePublicationLock) {
            synchronized(processWideCommandLock) {
                if (!rollbackAdmissionCurrentLocked(generation, processCommandGeneration, expectedRoot, expectedOwnerToken)) {
                    null
                } else {
                    val guardedBeforeDiscard: (String) -> Unit = { root ->
                        if (!rollbackAdmissionCurrentLocked(generation, processCommandGeneration, expectedRoot, expectedOwnerToken)) {
                            throw IOException("rollback admission changed before quiescence")
                        }
                        beforeDiscard(root) {
                            rollbackAdmissionCurrentLocked(generation, processCommandGeneration, expectedRoot, expectedOwnerToken)
                        }
                        if (!rollbackAdmissionCurrentLocked(generation, processCommandGeneration, expectedRoot, expectedOwnerToken)) {
                            throw IOException("rollback admission changed during quiescence")
                        }
                    }
                    installer.rollbackWithCommit(
                        guardedBeforeDiscard,
                        rejectFailed,
                        expectedPendingGeneration,
                    )
                }
            }
        }
    }

    private fun rollbackAdmissionCurrentLocked(
        generation: Long,
        processCommandGeneration: Long,
        expectedRoot: String?,
        expectedOwnerToken: String?,
    ): Boolean {
        if (!runtimePublicationIsCurrentLocked(generation, processCommandGeneration, expectedOwnerToken) ||
            worker !== Thread.currentThread()) {
            return false
        }
        val owner = processOwner
        val pending = pendingProcessLaunch
        if (expectedOwnerToken != null) {
            if (owner != null && (owner.ownerToken != expectedOwnerToken ||
                    (expectedRoot != null && owner.root != expectedRoot))) return false
            if (pending != null && (pending.ownerToken != expectedOwnerToken ||
                    (expectedRoot != null && pending.root != expectedRoot))) return false
            if (owner == null && pending == null && process != null) return false
        }
        return true
    }

    private fun recoverPendingIfTeardownFree(
        installer: PayloadInstaller,
        generation: Long,
        processCommandGeneration: Long,
    ): PayloadInstaller.Recovery? = synchronized(lifecycleLock) {
        synchronized(processWidePublicationLock) {
            synchronized(processWideCommandLock) {
                if (!runtimePublicationIsCurrentLocked(generation, processCommandGeneration)) {
                    null
                } else {
                    val guardedBeforeDiscard: (String) -> Unit = { root ->
                        if (!runtimePublicationIsCurrentLocked(generation, processCommandGeneration)) {
                            throw IOException("pending rollback admission changed before quiescence")
                        }
                        quiescePayload(root) {
                            runtimePublicationIsCurrentLocked(generation, processCommandGeneration)
                        }
                        if (!runtimePublicationIsCurrentLocked(generation, processCommandGeneration)) {
                            throw IOException("pending rollback admission changed during quiescence")
                        }
                    }
                    val recovery = installer.recoverPending(guardedBeforeDiscard)
                    if (recovery.hadPendingActivation && !recovery.committed) null else recovery
                }
            }
        }
    }

    private fun publishManifestIdentityIfCurrent(
        installer: PayloadInstaller,
        manifest: org.json.JSONObject,
        updateError: String,
        generation: Long,
        processCommandGeneration: Long,
        expectedOwnerToken: String? = null,
    ): Boolean {
        synchronized(lifecycleLock) {
            synchronized(processWidePublicationLock) {
                if (!runtimePublicationIsCurrentLocked(generation, processCommandGeneration, expectedOwnerToken)) {
                    return false
                }
                applyManifestIdentity(installer, manifest, updateError)
                return true
            }
        }
    }

    private fun runtimePublicationIsCurrentLocked(
        generation: Long,
        processCommandGeneration: Long,
        expectedOwnerToken: String? = null,
    ): Boolean = synchronized(processWideCommandLock) {
        if (generation != commandGeneration || stopping || !isProcessCommandCurrent(processCommandGeneration)) {
            return@synchronized false
        }
        val teardownOwnedHere = processWideTeardownOwner === serviceOwnerToken
        if (processWideTeardownRequested.get() && !teardownOwnedHere) {
            return@synchronized false
        }
        if (processWideTeardownFence.isLocked && !processWideTeardownFence.isHeldByCurrentThread) {
            return@synchronized false
        }
        if (expectedOwnerToken != null) {
            val owner = processOwner
            val pending = pendingProcessLaunch
            if (owner != null && (owner.ownerToken != expectedOwnerToken || owner.generation != generation)) {
                return@synchronized false
            }
            if (owner == null && pending != null &&
                (pending.ownerToken != expectedOwnerToken || pending.generation != generation)) {
                return@synchronized false
            }
            if (owner == null && pending == null && process != null) {
                return@synchronized false
            }
        }
        true
    }

    private fun failIfCurrent(
        message: String,
        generation: Long,
        processCommandGeneration: Long,
        code: Int? = null,
        updateError: String = "",
        expectedOwnerToken: String? = null,
    ): Boolean {
        synchronized(lifecycleLock) {
            synchronized(processWidePublicationLock) {
                if (!runtimePublicationIsCurrentLocked(generation, processCommandGeneration, expectedOwnerToken)) {
                    return false
                }
                fail(message, code, updateError)
                return true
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

    private fun pendingLaunchIsCurrentLocked(launch: PendingProcessLaunch): Boolean {
        return pendingProcessLaunch === launch && process === launch.process && processOwner == null &&
            processRoot == launch.root && processGeneration == launch.generation
    }

    private fun exactProcessHandleMatchesLocked(
        expectedProcess: java.lang.Process?,
        expectedRoot: String?,
        expectedGeneration: Long?,
        expectedOwnerToken: String?,
    ): Boolean {
        val current = process ?: return false
        if (expectedProcess != null && current !== expectedProcess) return false
        if (expectedRoot != null && processRoot != expectedRoot) return false
        if (expectedGeneration != null && processGeneration != expectedGeneration) return false
        val owner = processOwner
        val pending = pendingProcessLaunch
        if (owner == null && pending == null) return false
        if (expectedOwnerToken != null &&
            owner?.ownerToken != expectedOwnerToken && pending?.ownerToken != expectedOwnerToken) return false
        return (owner != null && owner.process === current) || (pending != null && pending.process === current)
    }

    /** Only a blocked, never-released launch may use exact-handle cancellation. */
    private fun cancelPendingLaunch(launch: PendingProcessLaunch) {
        synchronized(lifecycleLock) {
            if (!pendingLaunchIsCurrentLocked(launch)) {
                throw IOException("pending process launch changed during cleanup")
            }
            launch.process.destroy()
        }
        var interrupted = false
        while (true) {
            try {
                launch.process.waitFor()
                break
            } catch (_: InterruptedException) {
                interrupted = true
            }
        }
        if (interrupted) Thread.currentThread().interrupt()
    }

    private fun clearExitedFollowerState(requestedProcess: java.lang.Process?, generation: Long?) {
        if (requestedProcess == null || requestedProcess.isAliveCompat()) return
        synchronized(lifecycleLock) {
            if (process !== requestedProcess ||
                (generation != null && processGeneration != generation) ||
                requestedProcess.isAliveCompat()) {
                return
            }
            process = null
            pendingProcessLaunch = null
            processGeneration = null
            processRoot = null
            if (processOwner?.process === requestedProcess) processOwner = null
            pid = 0
        }
    }

    /** Stop the process before changing the slot it was executing from. */
    private fun stopOwnedProcess(
        root: String?,
        generation: Long?,
        expectedProcess: java.lang.Process? = null,
        expectedProcessCommandGeneration: Long? = null,
        expectedOwnerToken: String? = null,
    ) {
        val requestedProcess = expectedProcess ?: synchronized(lifecycleLock) {
            processOwner?.process ?: process
        }
        val commandAdmission = expectedProcessCommandGeneration == null ||
            (serviceProcessCommandGeneration == expectedProcessCommandGeneration &&
                currentProcessCommandGeneration() == expectedProcessCommandGeneration)
        val exactHandleAdmission = synchronized(lifecycleLock) {
            exactProcessHandleMatchesLocked(requestedProcess, root, generation, expectedOwnerToken)
        }
        if (!commandAdmission && !exactHandleAdmission) return
        val durableOwnerAdmission = if (expectedOwnerToken == null) {
            true
        } else {
            val ownerRoot = synchronized(lifecycleLock) { processOwner?.root ?: pendingProcessLaunch?.root }
            if (ownerRoot == null) {
                throw IOException("in-memory process owner has no trusted root")
            }
            try {
                val durableToken = readProcessOwnerRecord(ownerRoot)
                durableToken == null || durableToken == expectedOwnerToken
            } catch (error: IOException) {
                throw IOException("无法读取 process owner record during cleanup", error)
            }
        }
        if (!durableOwnerAdmission) {
            throw IOException("process owner record changed during cleanup")
        }
        val targetMatches = synchronized(lifecycleLock) {
            if (stopping && teardownInProgress) {
                false
            } else {
                val current = process
                val owner = processOwner
                val pending = pendingProcessLaunch
                val processMatches = requestedProcess != null && current === requestedProcess &&
                    (root == null || processRoot == root) &&
                    (generation == null || processGeneration == generation)
                val ownerMatches = owner != null && processMatches && current === owner.process &&
                    (root == null || owner.root == root) &&
                    (generation == null || owner.generation == generation)
                val unownedMatches = owner == null && processMatches
                val tokenMatches = expectedOwnerToken == null ||
                    (owner != null && owner.ownerToken == expectedOwnerToken &&
                        owner.root == (root ?: owner.root) && owner.generation == generation) ||
                    (owner == null && pending != null && pending.ownerToken == expectedOwnerToken &&
                        pending.root == (root ?: pending.root) && pending.generation == generation)
                val workerMatches = worker === Thread.currentThread()
                (ownerMatches || unownedMatches) && tokenMatches && workerMatches
            }
        }
        // A retired worker must not acquire a teardown lease for a successor.
        if (!targetMatches) return
        val retiredWorker = synchronized(lifecycleLock) {
            worker?.takeIf { it === Thread.currentThread() }
        }
        val teardownLease = markProcessWideTeardownRequested(generation)
        if (!teardownLease.owner) {
            val pendingFollower = synchronized(lifecycleLock) {
                pendingProcessLaunch?.takeIf { process === requestedProcess && processOwner == null }
            }
            if (pendingFollower != null) cancelPendingLaunch(pendingFollower)
            awaitTeardownHandoff(teardownLease, 0, stopSelfWhenDone = false)
            // The active owner may have swept a different service instance's
            // fields. Reconcile only an exited exact handle; never acquire a
            // fresh lease or quiesce a durable successor from stale fields.
            val handoffCompleted = teardownLease.result.get() == true
            val stillOwned = synchronized(lifecycleLock) {
                process === requestedProcess || pendingProcessLaunch?.process === requestedProcess
            }
            if (handoffCompleted && stillOwned) {
                clearExitedFollowerState(requestedProcess, generation)
            }
            return
        }
        processWideTeardownFence.lock()
        var fenceAcquired = true
        var interrupted = Thread.interrupted()
        var success = false
        try {
            val exactHandleStillOwned = synchronized(lifecycleLock) {
                exactProcessHandleMatchesLocked(requestedProcess, root, generation, expectedOwnerToken)
            }
            if (expectedProcessCommandGeneration != null &&
                (serviceProcessCommandGeneration != expectedProcessCommandGeneration ||
                    currentProcessCommandGeneration() != expectedProcessCommandGeneration) &&
                !exactHandleStillOwned) {
                success = true
                return
            }
            if (synchronized(lifecycleLock) { stopping && teardownInProgress }) {
                success = true
                return
            }
            val proc: java.lang.Process?
            val owner: ProcessOwner?
            val pending: PendingProcessLaunch?
            val target: Int
            val ownerMatches: Boolean
            synchronized(lifecycleLock) {
                owner = processOwner
                proc = process
                pending = pendingProcessLaunch
                val processMatches = proc != null && proc === requestedProcess &&
                    (root == null || processRoot == root) &&
                    (generation == null || processGeneration == generation)
                val tokenMatches = expectedOwnerToken == null || owner?.ownerToken == expectedOwnerToken
                val pendingMatches = expectedOwnerToken == null ||
                    (pending != null && pending.ownerToken == expectedOwnerToken &&
                        pending.root == (root ?: pending.root) && pending.generation == generation)
                ownerMatches = processMatches && (
                    (owner != null && proc === owner.process &&
                        (root == null || owner.root == root) &&
                        (generation == null || owner.generation == generation) && tokenMatches) ||
                        (owner == null && pendingMatches)
                    )
                target = if (ownerMatches) owner?.pid ?: 0 else 0
            }
            if (!ownerMatches) {
                // The owner/generation changed while the lease was acquired;
                // abandon this stale cleanup without touching the successor.
                success = true
                return
            }
            if (ownerMatches) {
                if (owner == null && pending != null) {
                    // Join the blocked shell before the unrecorded-root scan;
                    // it has not executed any payload and has no descendants.
                    cancelPendingLaunch(pending)
                }
                val identityCurrent = synchronized(lifecycleLock) {
                    proc == null || !proc.isAliveCompat() ||
                        (owner != null && ownerIsCurrentLocked(owner))
                }
                if (!identityCurrent) {
                    throw IOException("owned process identity changed during cleanup")
                }
                synchronized(lifecycleLock) {
                    if (owner != null && target > 0 && proc?.isAliveCompat() == true &&
                        ownerIsCurrentLocked(owner)) {
                        ProcUtil.stopTree(
                            target,
                            graceMs = 0,
                            expectedStartTime = owner.startTime,
                            ownerToken = owner.ownerToken,
                            rootPath = owner.root,
                        )
                    }
                }
                synchronized(lifecycleLock) {
                    if (proc?.isAliveCompat() == true) {
                        if (owner == null || !ownerIsCurrentLocked(owner)) {
                            throw IOException("owned process identity changed before destroy")
                        }
                        proc.destroy()
                    }
                }
                val cleanupRoot = root ?: owner?.root ?: pending?.root
                if (proc != null && cleanupRoot == null) {
                    throw IOException("owned process has no trusted payload root")
                }
                cleanupRoot?.let {
                    quiescePayload(it, { true }, owner)
                }
                while (true) {
                    try {
                        proc?.waitFor()
                        break
                    } catch (_: InterruptedException) {
                        interrupted = true
                    }
                }
                cleanupRoot?.let {
                    quiescePayload(it, { true }, owner)
                }
                synchronized(lifecycleLock) {
                    val currentOwner = processOwner
                    val stillMatches = process === proc &&
                        (root == null || processRoot == root) &&
                        (generation == null || processGeneration == generation) &&
                        if (owner == null) {
                            currentOwner == null
                        } else {
                            currentOwner === owner && process === owner.process
                        }
                    if (!stillMatches) {
                        throw IOException("owned process changed before cleanup could be committed")
                    }
                    process = null
                    pendingProcessLaunch = null
                    processGeneration = null
                    processRoot = null
                    if (owner == null || processOwner === owner) processOwner = null
                    if (pid == target) pid = 0
                }
                success = true
            }
        } finally {
            var handedToActiveTeardown = false
            synchronized(lifecycleLock) {
                handedToActiveTeardown = stopping && teardownInProgress
                if (handedToActiveTeardown) {
                    // STOP/RESTART owns the shared teardown now. Do not publish
                    // a handoff until its worker has finished the root sweep.
                    if (fenceAcquired && processWideTeardownFence.isHeldByCurrentThread) {
                        processWideTeardownFence.unlock()
                        fenceAcquired = false
                    }
                } else if (teardownLease.owner) {
                    releaseProcessWideTeardown(teardownLease.epoch, success, retiredWorker)
                }
            }
            if (!success && !handedToActiveTeardown) retainFailedTeardownForRetry(generation)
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

    private fun writeProcessOwnerRecord(
        root: String,
        ownerToken: String,
        lineage: Map<Int, Long>,
        lineageUnresolved: Boolean = false,
        unresolvedIdentities: Set<Int> = emptySet(),
    ) {
        synchronized(processWidePublicationLock) {
            if (root.isBlank() || ownerToken.isBlank() || lineage.isEmpty() || lineage.any { it.key <= 0 || it.value <= 0L } ||
                unresolvedIdentities.any { it <= 0 || it !in lineage.keys }) {
                throw IOException("process owner record identity is invalid")
            }
            filesDir.mkdirs()
            if (FileTools.isSymlink(processOwnerRecord)) {
                throw IOException("process owner record is symlink")
            }
            val temp = File(filesDir, "${processOwnerRecord.name}.tmp")
            if (FileTools.isSymlink(temp)) throw IOException("process owner record temp is symlink")
            if (FileTools.exists(temp)) {
                if (!temp.isFile || !temp.delete() || FileTools.exists(temp)) {
                    throw IOException("process owner record temp is not removable")
                }
            }
            val value = org.json.JSONObject()
                .put("format", 1)
                .put("root", root)
                .put("owner_token", ownerToken)
                .put("lineage_unresolved", lineageUnresolved)
                .put("unresolved_pids", org.json.JSONArray().apply {
                    unresolvedIdentities.toSortedSet().forEach { put(it) }
                })
                .put("lineage", org.json.JSONArray().apply {
                    lineage.toSortedMap().forEach { (pid, startTime) ->
                        put(org.json.JSONObject().put("pid", pid).put("start_time", startTime))
                    }
                })
            FileOutputStream(temp).use { output ->
                output.write(value.toString().toByteArray(Charsets.UTF_8))
                output.fd.sync()
            }
            if (!temp.renameTo(processOwnerRecord)) {
                temp.delete()
                throw IOException("无法原子写入 process owner record")
            }
        }
    }

    private fun readProcessOwnerMetadata(root: String? = null): ProcessOwnerRecord? {
        if (!FileTools.exists(processOwnerRecord)) return null
        if (FileTools.isSymlink(processOwnerRecord) || !processOwnerRecord.isFile) {
            throw IOException("process owner record is not a regular file")
        }
        val value = try {
            org.json.JSONObject(processOwnerRecord.readText(Charsets.UTF_8))
        } catch (error: Throwable) {
            throw IOException("process owner record is corrupt", error)
        }
        if (value.optInt("format", -1) != 1) {
            throw IOException("process owner record format is invalid")
        }
        val recordedRoot = value.optString("root").takeIf { it.isNotBlank() }
            ?: throw IOException("process owner record has no root")
        if (root != null && recordedRoot != root) return null
        val ownerToken = value.optString("owner_token").takeIf { it.isNotBlank() }
            ?: throw IOException("process owner record has no owner token")
        if (value.has("lineage_unresolved") && value.get("lineage_unresolved") !is Boolean) {
            throw IOException("process owner record lineage status is invalid")
        }
        if (value.has("unresolved_pids") && value.get("unresolved_pids") !is org.json.JSONArray) {
            throw IOException("process owner record unresolved identities are invalid")
        }
        val lineageUnresolved = value.optBoolean("lineage_unresolved", false)
        val lineage = linkedMapOf<Int, Long>()
        value.optJSONArray("lineage")?.let { entries ->
            for (i in 0 until entries.length()) {
                val entry = entries.getJSONObject(i)
                val pid = entry.getInt("pid")
                val startTime = entry.getLong("start_time")
                if (pid <= 0 || startTime <= 0L) throw IOException("process owner record has invalid lineage")
                lineage[pid] = startTime
            }
        }
        val unresolvedIdentities = linkedSetOf<Int>()
        value.optJSONArray("unresolved_pids")?.let { entries ->
            for (i in 0 until entries.length()) {
                val pid = entries.getInt(i)
                if (pid <= 0 || pid !in lineage) {
                    throw IOException("process owner record has invalid unresolved identity")
                }
                unresolvedIdentities += pid
            }
        }
        return ProcessOwnerRecord(
            recordedRoot,
            ownerToken,
            lineage,
            lineageUnresolved,
            unresolvedIdentities,
        )
    }

    private fun readProcessOwnerRecord(root: String): String? =
        readProcessOwnerMetadata(root)?.ownerToken

    private fun readDurableProcessOwnerRoot(): String? =
        readProcessOwnerMetadata()?.root

    private fun readProcessOwnerLineage(root: String, ownerToken: String?): ProcUtil.OwnedLineage? {
        val record = readProcessOwnerMetadata(root) ?: return null
        if (ownerToken != null && record.ownerToken != ownerToken) {
            throw IOException("process owner record changed during cleanup")
        }
        if (record.lineage.isEmpty()) {
            throw IOException("process owner lineage is unavailable")
        }
        return ProcUtil.OwnedLineage(
            record.root,
            record.ownerToken,
            record.lineage,
            record.lineageUnresolved,
            record.unresolvedIdentities,
        )
    }

    private fun persistProcessOwnerLineage(
        root: String,
        ownerToken: String?,
        lineage: ProcUtil.OwnedLineage,
        allowMissingRecord: Boolean = false,
    ) {
        if (ownerToken == null) return
        synchronized(processWidePublicationLock) {
            val recordedToken = readProcessOwnerRecord(root)
            if (lineage.rootPath != root || lineage.ownerToken != ownerToken ||
                (recordedToken != ownerToken && !(allowMissingRecord && recordedToken == null))) {
                throw IOException("process owner lineage changed during cleanup")
            }
            if (lineage.identities.isEmpty()) {
                if (lineage.unresolved || lineage.unresolvedIdentities.isNotEmpty()) {
                    throw IOException("process owner lineage is unresolved")
                }
                // A lineage refresh may run after the process exits but before
                // stopOwnedProcess consumes the immutable in-memory owner.
                // Keep the durable record until quiescePayload explicitly
                // completes the teardown and clears the gate.
                return
            }
            writeProcessOwnerRecord(
                root,
                ownerToken,
                lineage.identities,
                lineage.unresolved,
                lineage.unresolvedIdentities,
            )
        }
    }

    private fun clearProcessOwnerRecord(root: String, ownerToken: String?) {
        synchronized(processWidePublicationLock) {
            val metadata = readProcessOwnerMetadata(root) ?: return
            if (ownerToken == null || metadata.ownerToken != ownerToken) return
            processOwnerRecord.delete()
            // A failed unlink may mean it was already absent. Only a strict
            // readback can confirm that; unknown I/O must retain the gate.
            if (FileTools.exists(processOwnerRecord)) {
                throw IOException("无法清理 process owner record")
            }
        }
    }

    /** Includes orphaned candidates after app death; failure prevents slot mutation. */
    private fun quiescePayload(root: String) = quiescePayload(root) { true }

    private fun quiescePayload(
        root: String,
        permit: () -> Boolean,
        capturedOwner: ProcessOwner? = null,
    ) {
        val durableOwnerToken = readProcessOwnerRecord(root)
        if (durableOwnerToken != null && capturedOwner != null && durableOwnerToken != capturedOwner.ownerToken) {
            throw IOException("process owner record changed during cleanup")
        }
        if (durableOwnerToken == null && capturedOwner == null) {
            if (!permit()) return
            ProcUtil.ownedCandidates(root, null, ProcUtil.list())
            return
        }
        val ownerToken = durableOwnerToken ?: capturedOwner?.ownerToken
            ?: throw IOException("process owner record missing during cleanup")
        val persistedLineage = readProcessOwnerLineage(root, ownerToken)
        val initialSnapshot = ProcUtil.list()
        val lineage = persistedLineage ?: capturedOwner?.lineage ?: ProcUtil.OwnedLineage(root, ownerToken)
        val allowMissingRecord = capturedOwner != null || persistedLineage != null
        var ownerRecordCleared = false
        try {
            ProcUtil.captureOwnedLineage(root, ownerToken, initialSnapshot, lineage)
            val owners = ProcUtil.ownedCandidates(root, ownerToken, initialSnapshot, lineage)
            owners.forEach {
                if (!permit()) return
                ProcUtil.stopTree(
                    it.pid,
                    graceMs = 0,
                    expectedStartTime = it.startTime,
                    ownerToken = ownerToken,
                    rootPath = root,
                    permit = permit,
                )
            }
            if (!permit()) return
            ProcUtil.sweep(root, ownerToken = ownerToken, lineage = lineage, permit = permit)
            persistProcessOwnerLineage(root, ownerToken, lineage, allowMissingRecord)
            val deadline = android.os.SystemClock.elapsedRealtime() + 5000L
            while (true) {
                val remaining = ProcUtil.ownedCandidates(root, ownerToken, lineage = lineage)
                if (remaining.isEmpty()) break
                persistProcessOwnerLineage(root, ownerToken, lineage, allowMissingRecord)
                if (!permit()) return
                if (android.os.SystemClock.elapsedRealtime() >= deadline) throw IOException("payload process cleanup timed out")
                Thread.sleep(50)
            }
            if (!permit()) return
            clearProcessOwnerRecord(root, ownerToken)
            ownerRecordCleared = true
        } finally {
            // Persist every lineage mutation, including mutations made by a
            // later sweep or reconciliation scan before it fails closed. Do
            // not recreate a record after successful quiescence cleared it.
            if (ownerToken != null && !ownerRecordCleared && permit()) {
                persistProcessOwnerLineage(root, ownerToken, lineage, allowMissingRecord)
            }
        }
    }

    /** Capture lineage while the owner is alive, before forked children can orphan. */
    private fun refreshOwnedLineage(
        root: String,
        ownerToken: String,
        lineage: ProcUtil.OwnedLineage,
    ) {
        val snapshot = ProcUtil.list()
        try {
            ProcUtil.captureOwnedLineage(root, ownerToken, snapshot, lineage)
        } finally {
            // Persist an unresolved marker even when the final snapshot catches
            // a tokenless/reparented child and capture rejects cleanup.
            persistProcessOwnerLineage(root, ownerToken, lineage)
        }
    }

    private fun waitForProcessExit(
        proc: java.lang.Process,
        root: String,
        ownerToken: String,
        lineage: ProcUtil.OwnedLineage,
    ): Int {
        while (proc.isAliveCompat()) {
            refreshOwnedLineage(root, ownerToken, lineage)
            Thread.sleep(100)
        }
        refreshOwnedLineage(root, ownerToken, lineage)
        return proc.waitFor()
    }

    private fun waitHealthy(
        port: Int,
        proc: java.lang.Process,
        ready: File,
        generation: Long,
        processCommandGeneration: Long,
        root: String,
        ownerToken: String,
        lineage: ProcUtil.OwnedLineage,
    ): Boolean {
        val deadline = System.currentTimeMillis() + 10 * 60 * 1000L
        while (System.currentTimeMillis() < deadline) {
            if (!isGenerationCurrent(generation) || !isProcessCommandCurrent(processCommandGeneration) ||
                !proc.isAliveCompat()) return false
            refreshOwnedLineage(root, ownerToken, lineage)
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

    private fun teardownGenerationOwns(generation: Long): Boolean {
        val local = synchronized(lifecycleLock) { generation == activeTeardownGeneration }
        val owner = synchronized(processWideCommandLock) { processWideTeardownOwner === serviceOwnerToken }
        return local && owner
    }

    private fun stopRuntime(generation: Long, stopSelfWhenDone: Boolean = false): Boolean {
        val teardownLease = markProcessWideTeardownRequested(generation)
        if (!teardownLease.owner) {
            awaitTeardownHandoff(teardownLease, 0, stopSelfWhenDone = false)
            return teardownLease.result.get() == true
        }
        processWideTeardownFence.lock()
        var fenceHeld = true
        var success = false
        try {
            val proc: java.lang.Process?
            val owner: ProcessOwner?
            val pending: PendingProcessLaunch?
            val processRootSnapshot: String?
            val processPidSnapshot: Int
            val target: Int
            synchronized(lifecycleLock) {
                if (!teardownGenerationOwns(generation)) return false
                stopping = true
                proc = process
                owner = processOwner
                pending = pendingProcessLaunch
                processRootSnapshot = processRoot
                processPidSnapshot = pid
                target = owner?.pid ?: 0
                if (proc != null || target > 0 || worker?.isAlive == true) {
                    HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPING, message = "正在停止…") }
                }
                val processAlive = proc?.isAliveCompat() == true
                val ownerVerified = owner != null && processAlive && ownerIsCurrentLocked(owner)
                val pendingVerified = pending != null && processAlive && pendingLaunchIsCurrentLocked(pending)
                if (processAlive && !ownerVerified && !pendingVerified) {
                    throw IOException("owned process identity unresolved during teardown")
                }
                if (ownerVerified && target > 0 && teardownGenerationOwns(generation)) {
                    ProcUtil.stopTree(
                        target,
                        expectedStartTime = owner!!.startTime,
                        ownerToken = owner!!.ownerToken,
                        rootPath = owner!!.root,
                        permit = { teardownGenerationOwns(generation) },
                    )
                } else if (processAlive && !teardownGenerationOwns(generation)) {
                    return false
                }
                if (proc?.isAliveCompat() == true) {
                    val currentIdentity = if (pending != null) pendingLaunchIsCurrentLocked(pending)
                        else owner != null && ownerIsCurrentLocked(owner)
                    if (!currentIdentity || !teardownGenerationOwns(generation)) {
                        throw IOException("owned process identity changed during teardown")
                    }
                    proc.destroy()
                }
            }
            // The retiring worker may be trying to finish through
            // stopOwnedProcess. It must not wait for this fence while this
            // teardown thread waits for that worker to join.
            processWideTeardownFence.unlock()
            fenceHeld = false
            try {
                proc?.waitFor()
            } catch (_: InterruptedException) {
            }
            worker?.join()
            processWideTeardownFence.lock()
            fenceHeld = true
            if (!teardownGenerationOwns(generation)) return false
            val durableRoot = readDurableProcessOwnerRoot()
            if (owner != null && durableRoot != null && durableRoot != owner.root) {
                throw IOException("durable process owner root changed during teardown")
            }
            if (pending != null && durableRoot != null && durableRoot != pending.root) {
                throw IOException("durable process owner root changed during pending teardown")
            }
            val cleanupRoot = durableRoot ?: owner?.root ?: pending?.root
            val noProcessToClean = proc == null && owner == null && pending == null &&
                processRootSnapshot == null && processPidSnapshot == 0 && durableRoot == null
            if (!noProcessToClean) {
                if (cleanupRoot == null || (processRootSnapshot != null && cleanupRoot != processRootSnapshot)) {
                    throw IOException("无法确定 durable payload root，拒绝发布 STOPPED")
                }
                quiescePayload(cleanupRoot, { teardownGenerationOwns(generation) }, owner)
            }
            if (!teardownGenerationOwns(generation)) return false
            synchronized(lifecycleLock) {
                if (!teardownGenerationOwns(generation)) return false
                process = null
                processOwner = null
                pendingProcessLaunch = null
                processGeneration = null
                processRoot = null
                pid = 0
                if (generation == activeTeardownGeneration) {
                    HermesRuntime.update { it.copy(phase = HermesRuntime.Phase.STOPPED, message = "已停止", pid = 0) }
                }
            }
            success = true
            return true
        } finally {
            if (!fenceHeld) {
                processWideTeardownFence.lock()
                fenceHeld = true
            }
            releaseProcessWideTeardown(teardownLease.epoch, success, stopSelfWhenDone = stopSelfWhenDone)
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
        private const val EXTRA_TEARDOWN_HANDOFF = "io.github.hermesandroid.extra.TEARDOWN_HANDOFF"
        private const val EXTRA_TEARDOWN_EPOCH = "io.github.hermesandroid.extra.TEARDOWN_EPOCH"
        private const val EXTRA_TEARDOWN_GENERATION = "io.github.hermesandroid.extra.TEARDOWN_GENERATION"
        private const val EXTRA_TEARDOWN_TOKEN = "io.github.hermesandroid.extra.TEARDOWN_TOKEN"
        private val processWideTeardownFence = ReentrantLock(true)
        private val processWideTeardownRequested = AtomicBoolean(false)
        private val processWideTeardownEpoch = AtomicLong(0L)
        private val processWideCommandGeneration = AtomicLong(0L)
        private val processWideLastCommand = AtomicReference(Command.START)
        private val processWidePendingStart = AtomicBoolean(false)
        private val processWideHandoffPending = AtomicBoolean(false)
        private val processWideHandoffClaimedOwner = AtomicReference<Any?>(null)
        private val processWidePublicationLock = Any()
        private val processWideCommandLock = Any()
        private var processWideTeardownOwner: Any? = null
        private var processWideTeardownToken: String? = null
        private var processWideTeardownCompletion: CountDownLatch? = null
        private var processWideTeardownResult: AtomicReference<Boolean?>? = null
        private var processWideTeardownFailed = false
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
