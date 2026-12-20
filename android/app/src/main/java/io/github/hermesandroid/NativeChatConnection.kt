package io.github.hermesandroid

import android.os.Handler
import android.os.Looper
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.chat.ChatStartupStatus
import io.github.hermesandroid.ui.chat.HermesChatConnectionHost
import io.github.hermesandroid.ui.chat.HermesChatStateHolder
import io.github.hermesandroid.ui.chat.HermesModelControlPort
import io.github.hermesandroid.ui.chat.HermesSessionActions

/** Complete runtime identity tuple for one admitted RUNNING generation. Never exposed to UI. */
internal data class NativeChatRuntimeIdentity(
    val port: Int,
    val token: String,
    val webCookie: String,
    val pid: Int,
    val startedAt: Long,
    val runtimeJobId: String,
    val payloadId: String,
) {
    companion object {
        fun admit(snapshot: HermesRuntime.Snapshot): NativeChatRuntimeIdentity? {
            if (snapshot.phase != HermesRuntime.Phase.RUNNING) return null
            if (snapshot.port !in 1..65535) return null
            if (snapshot.pid <= 0 || snapshot.startedAt <= 0L) return null
            if (snapshot.token.isBlank() || snapshot.webCookie.isBlank()) return null
            if (snapshot.runtimeJobId.isBlank() || snapshot.payloadId.isBlank()) return null
            return NativeChatRuntimeIdentity(
                port = snapshot.port,
                token = snapshot.token,
                webCookie = snapshot.webCookie,
                pid = snapshot.pid,
                startedAt = snapshot.startedAt,
                runtimeJobId = snapshot.runtimeJobId,
                payloadId = snapshot.payloadId,
            )
        }
    }
}

/** Only for an unadmitted generation. Never forward arbitrary exception text or private paths. */
private fun HermesRuntime.Snapshot.chatStartupStatus(): ChatStartupStatus = when (phase) {
    HermesRuntime.Phase.IDLE -> ChatStartupStatus()
    HermesRuntime.Phase.INSTALLING -> ChatStartupStatus(
        message = when {
            progress == 1f -> "Runtime installed. Preparing to start Hermes…"
            message == "配置运行环境" -> "Configuring the local Hermes runtime…"
            message == "切换运行环境" -> "Activating the local Hermes runtime…"
            else -> "Installing the local Hermes runtime…"
        },
        installPercent = if (progress in 0f..1f) (progress * 100).toInt() else null,
    )
    HermesRuntime.Phase.STARTING -> ChatStartupStatus(
        if (exitCode == null) "Starting Hermes…" else "Hermes exited (code $exitCode). Restarting…",
    )
    HermesRuntime.Phase.RUNNING -> ChatStartupStatus("Chat unavailable: the local runtime identity is incomplete.")
    HermesRuntime.Phase.STOPPING -> ChatStartupStatus("Stopping Hermes…")
    HermesRuntime.Phase.STOPPED -> ChatStartupStatus("Hermes is not running.")
    HermesRuntime.Phase.ERROR -> ChatStartupStatus(
        when {
            exitCode != null -> "Hermes exited unexpectedly (code $exitCode)."
            message.startsWith("存储空间不足") || "ENOSPC" in message ->
                "Hermes startup failed: not enough storage. Use Android Settings to free up space outside Hermes. " +
                    "Do not clear app data."
            message.startsWith("这个安装包没有内置") -> "Hermes startup failed: this app is missing its runtime."
            message == "runtime ledger admission failed" -> "Hermes startup failed: could not confirm the runtime job."
            else -> "Hermes startup failed. Check free space in Android Settings. Do not clear app data. " +
                "If you report this issue, include your Hermes and Android versions."
        },
    )
}

/** Injectable session-owner seam; production wraps the real NativeSessionActions. */
internal interface NativeChatSessions : AutoCloseable {
    fun observe(listener: () -> Unit)
    /** Typed selection snapshot for host presentation only; never a runtime or transport handle. */
    val sessionActions: HermesSessionActions? get() = null
}

/** Injectable model-control seam; the port always carries the generation's shared repository. */
internal interface NativeChatModelControl : AutoCloseable {
    val port: HermesModelControlPort
}

/** Idempotent typed detach handle returned by NativeChatConnection.attach. */
class NativeChatAttachment internal constructor(private val onClose: () -> Unit) : AutoCloseable {
    private var closed = false

    override fun close() {
        if (closed) return
        closed = true
        onClose()
    }
}

/**
 * Owns one typed connection chain per admitted RUNNING runtime generation:
 * runtime admission -> session owner -> shared repository -> model binding -> state holder.
 * bind/rebind/close are main-thread only. No runtime handle crosses into Composable state.
 */
class NativeChatConnection internal constructor(
    private val runtime: () -> HermesRuntime.Snapshot,
    private val onMain: () -> Boolean,
    private val postMain: (() -> Unit) -> Unit,
    private val addRuntimeListener: ((HermesRuntime.Snapshot) -> Unit) -> Unit,
    private val removeRuntimeListener: ((HermesRuntime.Snapshot) -> Unit) -> Unit,
    private val createRepository: () -> InMemoryHermesUiRepository,
    private val bindSessions: (HermesRuntime.Snapshot, HermesUiRepository) -> NativeChatSessions,
    private val bindModel: (HermesRuntime.Snapshot, InMemoryHermesUiRepository) -> NativeChatModelControl,
    private val textQueue: (() -> NativeActionQueue)? = null,
) : AutoCloseable, HermesChatConnectionHost {

    private class Generation(
        val identity: NativeChatRuntimeIdentity,
        val repository: InMemoryHermesUiRepository,
        val holder: NativeChatStateHolder,
        val sessions: NativeChatSessions,
        val model: NativeChatModelControl,
    ) {
        private var closed = false

        // Model binding first, then session owner/actions, then publish the retired holder.
        fun close() {
            if (closed) return
            closed = true
            try {
                model.close()
            } finally {
                try {
                    sessions.close()
                } finally {
                    holder.retire()
                }
            }
        }
    }

    private val scheduleLock = Any()
    @Volatile private var closed = false
    @Volatile private var isScheduled = false
    private var started = false
    private var runtimeListener: ((HermesRuntime.Snapshot) -> Unit)? = null
    private var current: Generation? = null
    private val observers = LinkedHashSet<(HermesChatStateHolder?) -> Unit>()

    private fun requireMain() {
        check(onMain()) { "NativeChatConnection must be used on the main thread" }
    }

    override val stateHolder: HermesChatStateHolder?
        get() = if (closed) null else current?.holder

    override var startupStatus by mutableStateOf(ChatStartupStatus())
        private set

    /** Starts observing runtime changes. Coalesced callbacks always reconcile the live snapshot. */
    fun start() {
        requireMain()
        if (closed || started) return
        started = true
        val listener: (HermesRuntime.Snapshot) -> Unit = { scheduleReconcile() }
        runtimeListener = listener
        addRuntimeListener(listener)
        reconcile()
    }

    /** Main-thread reconcile: admit, keep the same generation, rebuild on identity change, or tear down. */
    fun reconcile() {
        requireMain()
        if (closed) return
        val snapshot = runtime()
        val identity = NativeChatRuntimeIdentity.admit(snapshot)
        // Progress and failures change while there is still no holder to publish.
        if (identity == null) startupStatus = snapshot.chatStartupStatus()
        val active = current
        if (active != null && identity != null && active.identity == identity) return
        if (active == null && identity == null) return
        teardown()
        if (identity != null) open(snapshot, identity)
    }

    private fun open(snapshot: HermesRuntime.Snapshot, identity: NativeChatRuntimeIdentity) {
        val repository = createRepository()
        val model = bindModel(snapshot, repository)
        val holder = NativeChatStateHolder(onMain)
        var sessions: NativeChatSessions? = null
        try {
            holder.bind(repository, model.port)
            holder.textSender = NativeTextSender(snapshot, runtime, repository, postMain, holder::refresh) {
                textQueue?.invoke() ?: NativeActionQueue.bind { repository.state.sessionFence }
            }
            val opened = bindSessions(snapshot, repository)
            sessions = opened
            val generation = Generation(identity, repository, holder, opened, model)
            opened.observe {
                generation.holder.refresh()
                opened.sessionActions?.let(generation.holder::publishSessionActions)
            }
            current = generation
            val live = NativeChatRuntimeIdentity.admit(runtime())
            if (live != identity) {
                teardown()
                if (live != null) scheduleReconcile()
                return
            }
            notifyObservers()
        } catch (failure: Throwable) {
            val created = sessions
            try {
                model.close()
            } finally {
                try {
                    created?.close()
                } finally {
                    holder.retire()
                }
            }
            throw failure
        }
    }

    private fun teardown() {
        val generation = current ?: return
        current = null
        try {
            generation.close()
        } finally {
            notifyObservers()
        }
    }

    private fun scheduleReconcile() {
        synchronized(scheduleLock) {
            if (closed || isScheduled) return
            isScheduled = true
        }
        try {
            postMain {
                synchronized(scheduleLock) { isScheduled = false }
                if (!closed) reconcile()
            }
        } catch (failure: Throwable) {
            synchronized(scheduleLock) { isScheduled = false }
            throw failure
        }
    }

    private fun notifyObservers() {
        val holder = if (closed) null else current?.holder
        for (observer in observers.toList()) {
            try {
                observer(holder)
            } catch (_: Throwable) {
                // One host listener cannot block generation publication for the others.
            }
        }
    }

    override fun attach(observer: (HermesChatStateHolder?) -> Unit): AutoCloseable {
        requireMain()
        check(!closed) { "NativeChatConnection is closed" }
        observers.add(observer)
        observer(stateHolder)
        return NativeChatAttachment {
            requireMain()
            observers.remove(observer)
        }
    }

    override fun close() {
        requireMain()
        if (closed) return
        closed = true
        runtimeListener?.let(removeRuntimeListener)
        runtimeListener = null
        val hadGeneration = current != null
        try {
            teardown()
            if (!hadGeneration) notifyObservers()
        } finally {
            observers.clear()
        }
    }

    companion object {
        /**
         * Production factory. The single shared repository is passed to NativeModelControlBinding,
         * NativeSessionActions and NativeChatStateHolder. Start it on the main thread.
         */
        fun bind(): NativeChatConnection {
            val main = Looper.getMainLooper()
            return NativeChatConnection(
                runtime = { HermesRuntime.snapshot },
                onMain = { Looper.myLooper() === main },
                postMain = { task -> Handler(main).post(Runnable { task() }) },
                addRuntimeListener = { listener -> HermesRuntime.addListener(listener) },
                removeRuntimeListener = { listener -> HermesRuntime.removeListener(listener) },
                createRepository = {
                    InMemoryHermesUiRepository(
                        HermesUiState(
                            connection = ConnectionState(status = ConnectionStatus.CONNECTED),
                        ),
                    )
                },
                bindSessions = { admitted, repository ->
                    // NativeSessionActions.bind captures HermesRuntime.snapshot under its own lock;
                    // reconcile rechecks the live identity after binding and fails closed on drift.
                    check(NativeChatRuntimeIdentity.admit(admitted) == NativeChatRuntimeIdentity.admit(HermesRuntime.snapshot)) {
                        "Runtime identity changed before session binding"
                    }
                    val actions = NativeSessionActions.bind(repository)
                    object : NativeChatSessions {
                        override val sessionActions: HermesSessionActions get() = actions.state
                        override fun observe(listener: () -> Unit) = actions.observe { listener() }
                        override fun close() = actions.close()
                    }
                },
                bindModel = { admitted, repository ->
                    val binding = NativeModelControlBinding.bind(admitted, repository, { false })
                    object : NativeChatModelControl {
                        override val port: HermesModelControlPort = binding
                        override fun close() = binding.close()
                    }
                },
            )
        }
    }
}
