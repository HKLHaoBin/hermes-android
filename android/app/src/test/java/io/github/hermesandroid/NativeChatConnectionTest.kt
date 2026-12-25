package io.github.hermesandroid

import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.ModelInventoryRepository
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.chat.ChatStartupStatus
import io.github.hermesandroid.ui.chat.HermesChatActionDispatcher
import io.github.hermesandroid.ui.chat.HermesChatActionResult
import io.github.hermesandroid.ui.chat.HermesChatStateHolder
import io.github.hermesandroid.ui.chat.HermesModelControlPort
import io.github.hermesandroid.ui.chat.HermesSessionActions
import io.github.hermesandroid.ui.chat.ModelControlStatus
import java.util.concurrent.Executor
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

private fun admittedSnapshot() = HermesRuntime.Snapshot(
    phase = HermesRuntime.Phase.RUNNING,
    port = 17444,
    token = "fixture-session",
    webCookie = "hermes_session=fixture-cookie; Path=/",
    pid = 42,
    startedAt = 7L,
    runtimeJobId = "job",
    payloadId = "bundle",
)

private fun readSuccess(intent: ReadSessionIntent) = SessionReadSucceeded(
    fence = intent.fence,
    operationToken = intent.operationToken,
    snapshot = SessionReadSnapshot(
        session = SessionState(
            fence = intent.fence,
            title = intent.sessionId,
            profileId = "default",
            status = SessionStatus.READY,
            running = false,
        ),
        messages = listOf(MessageState("history-1", MessageRole.USER, "${intent.sessionId} history")),
    ),
)

private fun sessionSurface() = HermesSessionActions(
    catalog = HermesSessionActions.Catalog(emptyList()),
    selected = null,
    listing = HermesSessionActions.Phase.Idle,
    history = HermesSessionActions.Phase.Idle,
    creation = HermesSessionActions.Creation.Idle,
    stopped = false,
    busy = false,
    canCreate = false,
    dispatch = {},
)

private class FakeConnectionModel(
    override val repository: ModelInventoryRepository,
    private val events: MutableList<String>,
) : HermesModelControlPort {
    override val status: ModelControlStatus = ModelControlStatus()
    var closes = 0
    override fun nextToken(): String = "model-token"
    override fun submit(intent: HermesFeatureIntent, selected: ModelRef?) = Unit
    override fun refresh(fence: SessionFence, selected: ModelRef?) = Unit
    override fun synchronize() = Unit
    override fun busy(): Boolean = false
    fun close() {
        closes++
        events.add("model")
    }
}

private class Harness(
    initial: HermesRuntime.Snapshot,
    val realSessions: Boolean = false,
    private val deferredMain: Boolean = false,
    private val rejectTurn: Boolean = false,
    private val rejectPost: Boolean = false,
) {
    var runtime: HermesRuntime.Snapshot = initial
    private var mainAllowed = true
    val events = mutableListOf<String>()
    val mainTasks = ArrayDeque<Runnable>()
    val workerTasks = ArrayDeque<Runnable>()
    val reads = mutableListOf<String>()
    val rows = listOf(NativeSessionRow("A", "Alpha", ""), NativeSessionRow("B", "Beta", ""))
    val repositories = mutableListOf<InMemoryHermesUiRepository>()
    val models = mutableListOf<FakeConnectionModel>()
    val sessions = mutableListOf<TestSessions>()
    val boundSnapshots = mutableListOf<HermesRuntime.Snapshot>()
    var runtimeListener: ((HermesRuntime.Snapshot) -> Unit)? = null
    var listenerRemovals = 0
    var onCreateRepository: (() -> Unit)? = null

    val connection = NativeChatConnection(
        runtime = { runtime },
        onMain = { mainAllowed },
        postMain = { task ->
            if (deferredMain) {
                mainTasks.add(Runnable { task() })
            } else {
                task()
            }
        },
        addRuntimeListener = { listener -> runtimeListener = listener },
        removeRuntimeListener = { listenerRemovals++ },
        createRepository = {
            events.add("repo")
            onCreateRepository?.invoke()
            InMemoryHermesUiRepository(
                HermesUiState(connection = ConnectionState(status = ConnectionStatus.CONNECTED)),
            ).also { repositories.add(it) }
        },
        bindSessions = { admitted, repository ->
            events.add("session-bind")
            boundSnapshots.add(admitted)
            TestSessions(this, repository as InMemoryHermesUiRepository).also { sessions.add(it) }
        },
        bindModel = { admitted, repository ->
            events.add("model-bind")
            boundSnapshots.add(admitted)
            val model = FakeConnectionModel(repository, events)
            models.add(model)
            object : NativeChatModelControl {
                override val port: HermesModelControlPort = model
                override fun close() = model.close()
            }
        },
        textQueue = if (!rejectTurn) null else ({
            NativeActionQueue(
                Executor { throw java.util.concurrent.RejectedExecutionException() },
                Executor {
                    if (rejectPost) throw java.util.concurrent.RejectedExecutionException()
                    mainTasks.add(it)
                }, { mainAllowed }, { repositories.last().state.sessionFence },
            )
        }),
    )

    fun setMain(allowed: Boolean) {
        mainAllowed = allowed
    }

    fun holder(): NativeChatStateHolder = connection.stateHolder as NativeChatStateHolder

    fun runMain() {
        while (mainTasks.isNotEmpty()) mainTasks.removeFirst().run()
    }

    fun runWorker() {
        while (workerTasks.isNotEmpty()) workerTasks.removeFirst().run()
    }

    class TestSessions(
        private val harness: Harness,
        val repository: InMemoryHermesUiRepository,
    ) : NativeChatSessions {
        var observer: (() -> Unit)? = null
        var closes = 0
        var owner: NativeSessionOwner? = null
        override val sessionActions: HermesSessionActions = sessionSurface()

        init {
            if (harness.realSessions) {
                val created = NativeSessionOwner(
                    repository,
                    Executor { task -> harness.workerTasks.add(task) },
                    { true },
                    { NativeSessionListResult.Loaded(harness.rows.toList()) },
                    { intent ->
                        harness.reads.add(intent.sessionId)
                        readSuccess(intent)
                    },
                )
                owner = created
                created.refreshList()
            }
        }

        override fun observe(listener: () -> Unit) {
            observer = listener
            val live = owner
            if (live == null) listener() else live.observe { listener() }
        }

        override fun close() {
            closes++
            harness.events.add("session")
            owner?.close()
        }
    }
}

class NativeChatConnectionTest {
    @Test
    fun notificationOnlyServiceReportsStoppedWithoutAutoStartOrWorker() {
        val idle = HermesRuntime.Snapshot(appVisible = true, runtimeJobId = "previous", agentJobs = 1)
        val harness = Harness(idle)
        val connection = harness.connection
        connection.start()
        val checking = connection.startupStatus
        for (control in listOf(HermesService.ACTION_CANCEL_JOB, HermesService.ACTION_PAUSE_JOB)) {
            val owner = InitialRuntimeLaunch()
            owner.record(control, "queued-not-due")
            harness.runtime = owner.resolve(idle, autoStart = false, workerAlive = false)
            connection.reconcile()
            assertEquals(HermesRuntime.Phase.STOPPED, harness.runtime.phase)
            assertEquals("previous", harness.runtime.runtimeJobId)
            assertEquals(1, harness.runtime.agentJobs)
            val stoppedMessage = requireNotNull(connection.startupStatus.message)
            assertTrue(stoppedMessage.contains("not running"))
            assertNull(connection.stateHolder)
            for (pending in listOf(
                owner.resolve(idle, autoStart = true, workerAlive = false),
                owner.resolve(idle, autoStart = false, workerAlive = true),
            )) {
                harness.runtime = pending
                connection.reconcile()
                assertSame(idle, pending)
                assertEquals(checking, connection.startupStatus)
                assertNull(connection.stateHolder)
            }
        }
        assertTrue(harness.repositories.isEmpty())
        connection.close()
    }

    @Test
    fun queuedLaunchSurvivesLocalControlsButDoesNotLeakIntoTheNextService() {
        val idle = HermesRuntime.Snapshot()
        for (action in listOf(HermesService.ACTION_START, HermesService.ACTION_RESTART,
            HermesService.ACTION_RUN_JOBS, HermesService.ACTION_RESUME_JOB)) {
            val owner = InitialRuntimeLaunch()
            owner.record(action, "job")
            owner.record(HermesService.ACTION_CANCEL_JOB, "another-job")
            assertSame(idle, owner.resolve(idle, autoStart = false, workerAlive = false))
        }
        val next = InitialRuntimeLaunch()
        next.record(HermesService.ACTION_RESUME_JOB, null)
        assertEquals(HermesRuntime.Phase.STOPPED, next.resolve(idle, autoStart = false, workerAlive = false).phase)
        for (phase in HermesRuntime.Phase.values()) {
            if (phase == HermesRuntime.Phase.IDLE) continue
            val newer = admittedSnapshot().copy(phase = phase, message = "diagnostic", exitCode = 9)
            assertSame(newer, next.resolve(newer, autoStart = false, workerAlive = false))
        }
    }

    @Test
    fun coldRecoveryKeepsCheckingUntilInstallationButDisabledAutoStartStops() {
        val initial = HermesRuntime.Snapshot(appVisible = true)
        val harness = Harness(initial)
        val connection = harness.connection
        connection.start()
        val checking = connection.startupStatus
        val recovered = initial.afterRuntimeRecovery(autoStart = true, record = null)
        assertEquals(HermesRuntime.Phase.IDLE, recovered.phase)
        for (step in listOf(recovered, recovered.forRuntimeLaunch(), recovered.copy(runtimeJobId = "job", payloadId = "bundle"))) {
            harness.runtime = step
            connection.reconcile()
            assertEquals(checking, connection.startupStatus)
            assertNull(connection.stateHolder)
        }
        harness.runtime = initial.afterRuntimeRecovery(autoStart = false, record = null)
        connection.reconcile()
        val stoppedMessage = requireNotNull(connection.startupStatus.message)
        assertTrue(stoppedMessage.contains("not running"))
        assertNull(connection.stateHolder)
        assertTrue(harness.repositories.isEmpty())
        connection.close()
    }

    @Test
    fun recoveryCannotRewriteLaterPhasesAndOnlyFreshLaunchClearsPreviousExit() {
        for (phase in HermesRuntime.Phase.values()) {
            if (phase == HermesRuntime.Phase.IDLE) continue
            val snapshot = admittedSnapshot().copy(phase = phase, exitCode = 9)
            assertSame(snapshot, snapshot.afterRuntimeRecovery(autoStart = true, record = null))
            assertSame(snapshot, snapshot.afterRuntimeRecovery(autoStart = false, record = null))
            val launch = snapshot.forRuntimeLaunch()
            if (phase == HermesRuntime.Phase.STOPPED || phase == HermesRuntime.Phase.ERROR) {
                assertEquals(HermesRuntime.Phase.STARTING, launch.phase)
                assertNull(launch.exitCode)
                assertNull(NativeChatRuntimeIdentity.admit(launch))
            } else {
                assertSame(snapshot, launch)
            }
        }
    }

    @Test
    fun genericStartupFailureOffersSafeGuidanceWithoutNotificationAccess() {
        val failure = admittedSnapshot().copy(phase = HermesRuntime.Phase.ERROR)
        val harness = Harness(failure)
        harness.connection.start()
        for (detail in listOf("", "无法启用新的运行环境", "failure /private/fixture-session ${failure.webCookie}")) {
            harness.runtime = failure.copy(message = detail)
            harness.connection.reconcile()
            val text = requireNotNull(harness.connection.startupStatus.message)
            assertTrue(text.contains("failed"))
            assertTrue(text.contains("Android Settings"))
            assertTrue(text.contains("Hermes and Android versions"))
            assertTrue(text.contains("Do not clear app data"))
            assertFalse(text.contains("notification", ignoreCase = true))
            assertFalse(text.contains("fixture-"))
            assertFalse(text.contains("/private"))
            assertNull(harness.connection.stateHolder)
        }
        harness.connection.close()
    }

    @Test
    fun failedNotificationResumeDoesNotPromiseRetryWhenOpeningTheApp() {
        val owner = InitialRuntimeLaunch()
        owner.record(HermesService.ACTION_RESUME_JOB, "paused-job")
        val harness = Harness(HermesRuntime.Snapshot())
        harness.connection.start()
        for (detail in listOf("无法启用新的运行环境", "ENOSPC", "存储空间不足")) {
            val failure = HermesRuntime.Snapshot(phase = HermesRuntime.Phase.ERROR, message = detail)
            for (autoStart in listOf(false, true)) {
                harness.runtime = owner.resolve(failure, autoStart, workerAlive = false)
                assertSame(failure, harness.runtime)
                harness.connection.reconcile()
                val text = requireNotNull(harness.connection.startupStatus.message)
                assertTrue(text.contains("Android Settings"))
                assertTrue(text.contains("Do not clear app data"))
                assertFalse(Regex("reopen|retry|try again|notification", RegexOption.IGNORE_CASE).containsMatchIn(text))
                assertNull(harness.connection.stateHolder)
            }
        }
        assertTrue(harness.repositories.isEmpty())
        harness.connection.close()
    }

    @Test
    fun startupFeedbackTracksTheLiveSnapshotUntilAdmissionAndAfterFailure() {
        val harness = Harness(HermesRuntime.Snapshot(), deferredMain = true)
        val connection = harness.connection
        connection.start()
        val listener = requireNotNull(harness.runtimeListener)
        fun publish(snapshot: HermesRuntime.Snapshot) {
            harness.runtime = snapshot
            listener(snapshot)
            harness.runMain()
        }

        assertNull(connection.stateHolder)
        val startupMessage = connection.startupStatus.message
        assertTrue(startupMessage == null || startupMessage.isNotBlank())
        val installing = admittedSnapshot().copy(phase = HermesRuntime.Phase.INSTALLING, progress = 0.25f)
        publish(installing)
        assertEquals(25, connection.startupStatus.installPercent)
        publish(installing.copy(progress = 0.75f))
        assertEquals(75, connection.startupStatus.installPercent)
        publish(installing.copy(progress = 1f))
        assertNull(connection.stateHolder)
        val installingMessage = requireNotNull(connection.startupStatus.message)
        assertFalse(installingMessage.contains("Ready", ignoreCase = true))
        publish(installing.copy(phase = HermesRuntime.Phase.STARTING))
        assertNull(connection.startupStatus.installPercent)
        val startingMessage = requireNotNull(connection.startupStatus.message)
        assertTrue(startingMessage.contains("Starting"))
        publish(admittedSnapshot().copy(pid = 0))
        assertNull(connection.stateHolder)
        val unavailableMessage = requireNotNull(connection.startupStatus.message)
        assertTrue(unavailableMessage.contains("unavailable"))
        assertTrue(harness.repositories.isEmpty())

        publish(admittedSnapshot())
        assertNotNull(connection.stateHolder)
        assertNull(harness.holder().state.session)
        val failed = installing.copy(phase = HermesRuntime.Phase.ERROR, message = "ENOSPC: /private/fixture-session")
        listener(installing) // Stale queued progress must not replace the live error.
        publish(failed)
        assertNull(connection.stateHolder)
        assertNull(connection.startupStatus.installPercent)
        val storageMessage = requireNotNull(connection.startupStatus.message)
        assertTrue(storageMessage.contains("storage"))
        assertFalse(storageMessage.contains("fixture-"))
        publish(failed.copy(message = ""))
        val failedMessage = requireNotNull(connection.startupStatus.message)
        assertTrue(failedMessage.contains("failed"))
        publish(failed.copy(phase = HermesRuntime.Phase.STOPPED))
        val stoppedMessage = requireNotNull(connection.startupStatus.message)
        assertTrue(stoppedMessage.contains("not running"))
        connection.close()
    }

    @Test
    fun defaultStartupPromptIsUnsetAndResolvesToLocalizedResourceWhileCustomMessageIsKept() {
        // Null means the composable resolves the default localized prompt; a non-blank
        // caller-supplied dynamic message is preserved verbatim and never translated.
        assertNull(ChatStartupStatus().message)
        assertEquals("Custom installer notice", ChatStartupStatus(message = "Custom installer notice").message)
        assertEquals(25, ChatStartupStatus(message = "Installing…", installPercent = 25).installPercent)
    }

    @Test
    fun rejectedCompletionPostRecoversOnlyOnMainWithoutReplay() {
        val harness = Harness(admittedSnapshot(), realSessions = true, deferredMain = true, rejectTurn = true, rejectPost = true)
        harness.connection.start()
        harness.runWorker()
        harness.runMain()
        harness.sessions.single().owner!!.select("A")
        harness.runWorker()
        harness.runMain()
        val holder = harness.holder()
        val submit = requireNotNull(holder.submitText)
        val intent = SendMessageIntent(requireNotNull(holder.state.sessionFence), "send-1", "hello")
        val coordinator = requireNotNull(holder.repository).attachmentOwner.coordinator
        coordinator.editedText = intent.text
        assertTrue(submit(intent))
        assertTrue(holder.state.composer.isSending)
        assertFalse(submit(intent))
        assertEquals(1, harness.mainTasks.size)
        harness.runMain()
        assertFalse(holder.state.composer.isSending)
        assertNull(holder.state.composer.activeOperationToken)
        assertEquals("Message not dispatched. Draft retained.", holder.state.composer.error)
        assertEquals(intent.text, coordinator.editedText)
        assertTrue(harness.workerTasks.isEmpty())
        assertTrue(submit(intent.copy(operationToken = "send-2")))
        harness.connection.close()
        harness.runMain()
        assertNull(holder.repository)
    }

    @Test
    fun connectedTextSendBeginsAndWorkerRefusalRetainsDraft() {
        val harness = Harness(admittedSnapshot(), realSessions = true, rejectTurn = true)
        harness.connection.start()
        harness.runWorker()
        harness.sessions.single().owner!!.select("A")
        harness.runWorker()
        val holder = harness.holder()
        val actions = HermesChatActionDispatcher(holder.repository, holder.featurePort, holder.modelBinding, holder.submitText)
        val intent = SendMessageIntent(requireNotNull(holder.state.sessionFence), "compose-send-1", "hello")
        val coordinator = requireNotNull(actions.attachmentsFor(intent.fence))
        coordinator.editedText = intent.text
        val history = holder.state.messages
        assertNull(holder.featurePort)
        assertNull(actions.dispatchDraft(intent, null))
        assertTrue(holder.state.composer.isSending)
        assertEquals(intent.operationToken, holder.state.composer.activeOperationToken)
        assertEquals(HermesChatActionResult.REJECTED, actions.dispatchDraft(intent, null)?.action)
        harness.runMain()
        assertFalse(holder.state.composer.isSending)
        assertEquals("Message not dispatched. Draft retained.", holder.state.composer.error)
        assertEquals(intent.text, coordinator.draftText(holder.state.composer))
        assertEquals(history, holder.state.messages)
        harness.connection.close()
        assertNull(holder.submitText)
        assertEquals(HermesChatActionResult.REJECTED, actions.dispatchDraft(intent, null)?.action)
    }

    @Test
    fun admitsOnlyRunningGenerationsWithCompleteIdentity() {
        val harness = Harness(admittedSnapshot().copy(phase = HermesRuntime.Phase.IDLE))
        harness.connection.start()
        assertNull(harness.connection.stateHolder)

        val rejected = listOf(
            admittedSnapshot().copy(phase = HermesRuntime.Phase.IDLE),
            admittedSnapshot().copy(phase = HermesRuntime.Phase.INSTALLING),
            admittedSnapshot().copy(phase = HermesRuntime.Phase.STARTING),
            admittedSnapshot().copy(phase = HermesRuntime.Phase.STOPPING),
            admittedSnapshot().copy(phase = HermesRuntime.Phase.STOPPED),
            admittedSnapshot().copy(phase = HermesRuntime.Phase.ERROR),
            admittedSnapshot().copy(port = 0),
            admittedSnapshot().copy(port = 65536),
            admittedSnapshot().copy(pid = 0),
            admittedSnapshot().copy(startedAt = 0L),
            admittedSnapshot().copy(token = " "),
            admittedSnapshot().copy(webCookie = ""),
            admittedSnapshot().copy(runtimeJobId = " "),
            admittedSnapshot().copy(payloadId = ""),
        )
        for (snapshot in rejected) {
            harness.runtime = snapshot
            harness.connection.reconcile()
            assertNull(harness.connection.stateHolder)
            assertEquals(0, harness.repositories.size)
            assertEquals(0, harness.models.size)
            assertEquals(0, harness.sessions.size)
        }

        harness.runtime = admittedSnapshot()
        harness.connection.reconcile()
        assertNotNull(harness.connection.stateHolder)
        assertEquals(1, harness.repositories.size)
        assertEquals(1, harness.models.size)
        assertEquals(1, harness.sessions.size)
        assertEquals(ConnectionStatus.CONNECTED, harness.holder().state.connection.status)
    }

    @Test
    fun sameIdentityDoesNotRebuildButEveryIdentityFieldRebuilds() {
        val harness = Harness(admittedSnapshot())
        harness.connection.start()
        val first = harness.holder()

        // Non-identity progress fields do not replace the generation.
        harness.runtime = admittedSnapshot().copy(message = "warming", progress = 0.5f, agentJobs = 2)
        harness.connection.reconcile()
        assertSame(first, harness.connection.stateHolder)
        assertEquals(1, harness.repositories.size)
        assertEquals(1, harness.models.size)
        assertEquals(1, harness.sessions.size)

        val changed = listOf(
            admittedSnapshot().copy(port = 17445),
            admittedSnapshot().copy(token = "other-session"),
            admittedSnapshot().copy(webCookie = "hermes_session=other; Path=/"),
            admittedSnapshot().copy(pid = 43),
            admittedSnapshot().copy(startedAt = 8L),
            admittedSnapshot().copy(runtimeJobId = "job-2"),
            admittedSnapshot().copy(payloadId = "bundle-2"),
        )
        var expected = 1
        for (snapshot in changed) {
            val old = harness.holder()
            harness.runtime = snapshot
            harness.connection.reconcile()
            expected++
            val now = harness.holder()
            assertTrue(old !== now)
            assertTrue(old.closed)
            assertEquals(HermesUiState(), old.state)
            assertNull(old.repository)
            assertEquals(expected, harness.repositories.size)
            assertEquals(expected, harness.models.size)
            assertEquals(expected, harness.sessions.size)
            assertEquals(ConnectionStatus.CONNECTED, now.state.connection.status)
        }
    }

    @Test
    fun replacementClosesModelThenSessionThenRetiresBeforeNewBind() {
        val harness = Harness(admittedSnapshot())
        harness.connection.start()
        val first = harness.holder()
        val firstSession = harness.sessions[0]
        val firstModel = harness.models[0]

        var retiredBeforeNewBind = false
        harness.onCreateRepository = {
            retiredBeforeNewBind = first.closed && first.repository == null && first.state == HermesUiState()
            assertTrue(first.closed)
            assertNull(first.repository)
            assertEquals(HermesUiState(), first.state)
        }
        harness.events.clear()

        harness.runtime = admittedSnapshot().copy(startedAt = 8L)
        harness.connection.reconcile()

        assertEquals(listOf("model", "session", "repo", "model-bind", "session-bind"), harness.events)
        assertTrue(retiredBeforeNewBind)
        assertEquals(1, firstModel.closes)
        assertEquals(1, firstSession.closes)
        assertEquals(2, harness.repositories.size)
        assertSame(harness.repositories[1], harness.holder().repository)
    }

    @Test
    fun closeIsIdempotentAndDetachesRuntimeListener() {
        val harness = Harness(admittedSnapshot())
        harness.connection.start()
        val holder = harness.holder()
        val observed = mutableListOf<HermesChatStateHolder?>()
        harness.connection.attach { observed.add(it) }
        assertEquals(listOf<HermesChatStateHolder?>(holder), observed)
        harness.events.clear()

        harness.connection.close()
        assertEquals(listOf("model", "session"), harness.events)
        assertTrue(holder.closed)
        assertNull(holder.repository)
        assertNull(holder.sessionActions)
        assertEquals(HermesUiState(), holder.state)
        assertNull(harness.connection.stateHolder)
        assertEquals(1, harness.listenerRemovals)
        assertEquals(listOf<HermesChatStateHolder?>(holder, null), observed)

        harness.connection.close()
        assertEquals(listOf("model", "session"), harness.events)
        assertEquals(1, harness.listenerRemovals)
        harness.runtimeListener?.invoke(admittedSnapshot())
        assertNull(harness.connection.stateHolder)
        assertEquals(1, harness.repositories.size)
    }

    @Test
    fun typedAttachAndDetachFollowGenerationReplacement() {
        val harness = Harness(admittedSnapshot())
        harness.connection.start()
        val first = harness.holder()
        val seen = mutableListOf<HermesChatStateHolder?>()
        val attachment = harness.connection.attach { seen.add(it) }
        assertEquals(listOf<HermesChatStateHolder?>(first), seen)

        harness.runtime = admittedSnapshot().copy(pid = 43)
        harness.connection.reconcile()
        val second = harness.holder()
        assertEquals(listOf<HermesChatStateHolder?>(first, null, second), seen)

        attachment.close()
        attachment.close()
        harness.runtime = admittedSnapshot().copy(pid = 44)
        harness.connection.reconcile()
        assertEquals(3, seen.size)
        assertTrue(second.closed)
    }

    @Test
    fun staleCallbacksCannotPublishIntoSuccessorGeneration() {
        val harness = Harness(admittedSnapshot())
        harness.connection.start()
        val oldHolder = harness.holder()
        val staleObserver = harness.sessions[0].observer
        assertNotNull(staleObserver)

        harness.runtime = admittedSnapshot().copy(startedAt = 8L)
        harness.connection.reconcile()
        val newHolder = harness.holder()
        val before = newHolder.state

        oldHolder.refresh()
        staleObserver?.invoke()
        oldHolder.retire()

        assertSame(before, newHolder.state)
        assertNull(oldHolder.sessionActions)
        assertSame(harness.sessions[1].sessionActions, newHolder.sessionActions)
        assertFalse(newHolder.closed)
        assertEquals(ConnectionStatus.CONNECTED, newHolder.state.connection.status)
        assertEquals(2, harness.repositories.size)

        harness.connection.close()
        val listener = harness.runtimeListener
        listener?.invoke(admittedSnapshot().copy(pid = 99))
        assertEquals(2, harness.repositories.size)
        assertNull(harness.connection.stateHolder)
    }

    @Test
    fun coalescedRuntimeCallbacksReconcileTheLiveSnapshot() {
        val harness = Harness(admittedSnapshot(), deferredMain = true)
        harness.connection.start()
        val first = harness.holder()
        val listener = harness.runtimeListener
        assertNotNull(listener)

        harness.runtime = admittedSnapshot().copy(pid = 43)
        listener?.invoke(admittedSnapshot().copy(pid = 43))
        listener?.invoke(admittedSnapshot().copy(pid = 43))
        assertEquals(1, harness.mainTasks.size)

        // A queued stale wake-up must not rebuild to the superseded identity.
        harness.runtime = admittedSnapshot().copy(pid = 44, startedAt = 8L)
        harness.runMain()
        assertEquals(2, harness.repositories.size)
        val latest = harness.holder()
        assertTrue(first.closed)
        assertTrue(first !== latest)
        assertEquals(2, harness.models.size)
        assertEquals(2, harness.sessions.size)
    }

    @Test
    fun oneSharedRepositoryReachesSessionsModelBindingAndStateHolder() {
        val harness = Harness(admittedSnapshot())
        harness.connection.start()
        val holder = harness.holder()
        val repository = harness.repositories.single()

        assertSame(repository, holder.repository)
        assertSame(repository, holder.modelBinding?.repository)
        assertSame(repository, harness.models.single().repository)
        assertSame(repository, harness.sessions.single().repository)
        assertEquals(2, harness.boundSnapshots.size)
        assertSame(harness.boundSnapshots[0], harness.boundSnapshots[1])
        assertEquals(harness.runtime, harness.boundSnapshots[0])
        assertEquals(1, harness.models.size)
        assertEquals(1, harness.sessions.size)
        assertNull(holder.featurePort)
        assertNull(holder.modelBinding?.status?.fence)
        assertNull(holder.state.session)
        assertSame(harness.sessions.single().sessionActions, holder.sessionActions)
    }

    @Test
    fun realSessionListSelectAndHistoryAdmissionTiming() {
        val harness = Harness(admittedSnapshot(), realSessions = true)
        harness.connection.start()
        val holder = harness.holder()

        // Runtime admission gives CONNECTED only; no session or READY state is fabricated.
        assertEquals(ConnectionStatus.CONNECTED, holder.state.connection.status)
        assertNull(holder.state.session)
        assertEquals(1, harness.workerTasks.size) // real list request queued

        harness.runWorker() // list settles, but a list alone never selects or admits a session
        assertNull(holder.state.session)
        assertTrue(harness.reads.isEmpty())
        assertNull(holder.repository?.state?.session)

        val owner = harness.sessions.single().owner
        assertNotNull(owner)
        owner!!.select("A")
        assertEquals("A", holder.state.session?.sessionId)
        assertEquals(SessionStatus.LOADING, holder.state.session?.status)
        assertTrue(holder.state.messages.isEmpty())
        assertEquals(1, harness.workerTasks.size) // history read queued for the real fence

        harness.runWorker()
        assertEquals("A", holder.state.session?.sessionId)
        assertEquals(SessionStatus.READY, holder.state.session?.status)
        assertEquals(listOf("A"), harness.reads)
        assertEquals("A history", holder.state.messages.single().text)

        owner.select("missing")
        assertEquals("A", holder.state.session?.sessionId)
        assertEquals(1, harness.reads.size)
    }

    @Test
    fun settingsRoundTripsKeepListedHistoryAndUnsentEditorOnTheSameFence() {
        val harness = Harness(admittedSnapshot().copy(appVisible = true), realSessions = true)
        harness.connection.start()
        harness.runWorker()
        val owner = requireNotNull(harness.sessions.single().owner)
        owner.select("B")
        harness.runWorker()
        val holder: HermesChatStateHolder = harness.holder()
        val fence = requireNotNull(owner.state.selected)
        val editor = requireNotNull(holder.repository).attachmentOwner.coordinator
        assertEquals("B", fence.sessionId)
        assertEquals(SessionStatus.READY, holder.state.session?.status)

        for (draft in listOf("", "  unsent\nsecond line ")) {
            if (draft.isNotEmpty()) editor.editedText = draft
            val revision = editor.custodyRevision
            // MainActivity handles fontScale in place (manifest contract). Only the Settings
            // visibility changes reach the connection, once for 1.0 -> 1.5 and once for 1.5 -> 1.0.
            repeat(2) {
                for (visible in listOf(false, true)) {
                    harness.runtime = harness.runtime.copy(appVisible = visible)
                    requireNotNull(harness.runtimeListener)(harness.runtime)
                }
                val current = requireNotNull(harness.connection.stateHolder)
                assertSame(holder, current)
                assertEquals(fence, owner.state.selected)
                assertEquals(fence, current.state.sessionFence)
                assertEquals("B history", current.state.messages.single().text)
                val actions = HermesChatActionDispatcher(current.repository, current.featurePort)
                assertSame(editor, actions.attachmentsFor(fence))
                assertEquals(revision, editor.custodyRevision)
                assertEquals(draft, editor.draftText(actions.composerFor(current.state)))
                assertFalse(current.state.composer.isSending)
                assertNull(current.state.composer.activeOperationToken)
                assertTrue(harness.workerTasks.isEmpty())
            }
        }
        assertEquals(listOf("B"), harness.reads)
        harness.connection.close()
    }

    @Test
    fun bindRebindAndCloseRequireMainThread() {
        val harness = Harness(admittedSnapshot())
        harness.setMain(false)
        assertThrows(IllegalStateException::class.java) { harness.connection.start() }
        assertThrows(IllegalStateException::class.java) { harness.connection.reconcile() }
        assertThrows(IllegalStateException::class.java) { harness.connection.close() }
        assertNull(harness.connection.stateHolder)
        assertEquals(0, harness.repositories.size)
    }
}
