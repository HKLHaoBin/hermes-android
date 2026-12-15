package io.github.hermesandroid

import io.github.hermesandroid.NativeModelExchange.Result as Wire
import io.github.hermesandroid.ui.*
import io.github.hermesandroid.ui.chat.HermesChatActionDispatcher
import io.github.hermesandroid.ui.chat.HermesChatActionResult
import io.github.hermesandroid.ui.chat.ModelChange
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import org.junit.Assert.*
import org.junit.Test

/** Real queue, preferences, action owner and inventory admission. Only the exchanges are local. */
class NativeModelControlBindingTest {
    private val fence = SessionFence("test", 3)
    private val a = ModelRef("shared", "a")
    private val b = ModelRef("shared", "b")
    private var catalog = ModelInventoryState(listOf(ModelOption(a), ModelOption(b)), a, b)
    private val initial = HermesUiState(connection = ConnectionState(ConnectionStatus.CONNECTED),
        session = SessionState(fence, status = SessionStatus.READY), composer = ComposerState(draftText = "draft"))
    private val repo = InMemoryHermesUiRepository(initial)
    private var applies = 0
    private val repository = object : ModelInventoryRepository by repo {
        override fun apply(result: HermesFeatureResult): ApplyResult {
            applies++
            return repo.apply(result)
        }
    }
    private val workers = ArrayDeque<Runnable>()
    private val posts = ArrayDeque<Runnable>()
    private val reads = mutableListOf<String>()
    private var onOwner = true
    private var inline = false
    private var lost = false
    private var denied = false
    private var ignoreWrite = false
    private var uncertain = false
    private var missingEffort = false
    private var writes = 0
    private var effort = "high"
    private val identity = Any()
    private fun runAs(owner: Boolean, task: Runnable) {
        val previous = onOwner
        onOwner = owner
        try { task.run() } finally { onOwner = previous }
    }
    private val worker = Executor { if (inline) runAs(false, it) else workers.addLast(it) }
    private val owner = Executor {
        if (lost) throw RejectedExecutionException()
        if (inline) runAs(true, it) else posts.addLast(it)
    }
    private fun write(op: NativeModelExchange.Operation, change: () -> Unit): Wire {
        writes++
        if (uncertain) return Wire.Uncertain
        if (!ignoreWrite) change()
        return Wire.Decoded(identity, op, emptyMap<String, Any>())
    }
    private val preferences = NativeModelPreferences(
        readModels = {
            reads.add(it.operationToken)
            NativeModelReadResult.Loaded(it.fence, it.operationToken, catalog)
        },
        updateSession = { op, _, model -> write(op) { catalog = catalog.copy(currentModel = model) } },
        updateDefault = { op, model -> write(op) { catalog = catalog.copy(defaultModel = model) } },
        readEffort = { op, _ -> if (missingEffort) Wire.ReadFailed else Wire.Decoded(identity, op,
            mapOf("supports_reasoning_effort" to true, "supported_efforts" to listOf("low", "high"),
                "reasoning_effort" to effort)) },
        writeEffort = { op, _, value -> write(op) { effort = value } },
        owns = { reply, op -> reply.owner === identity && reply.operation === op },
        runtimeCurrent = { true }, onWorker = { !onOwner },
    )
    private val binding = NativeModelControlBinding(repository) { same, snapshot ->
        val queue = NativeActionQueue(worker, owner, { onOwner }, { snapshot()?.sessionFence })
        NativeModelActions(preferences, queue, same, snapshot, { denied && it == b }, { true }, { onOwner })
    }
    private fun work() = runAs(false, workers.removeFirst())
    private fun deliver() {
        runAs(true, posts.removeFirst())
        binding.synchronize()
    }
    private fun finish() { work(); deliver() }
    private fun load() { binding.synchronize(); finish() }
    private val pick = SelectModelIntent(fence, "pick", b)

    @Test fun selectionPublishedOnceThenRefreshUsesNewSelectionAndToken() {
        val read = ReadSessionIntent(fence, "history")
        assertTrue(repo.begin(read))
        val custody = repo.attachmentOwner
        load()
        assertEquals(initial, repo.state.copy(models = initial.models))
        assertSame(custody, repo.attachmentOwner)
        assertFalse(repo.begin(read))
        assertEquals(0, applies)
        binding.submit(pick, a)
        binding.submit(pick, a)
        work()
        assertEquals(ModelChange.PENDING, binding.status.change)
        assertEquals(a, repo.state.models.currentModel)
        deliver()
        assertEquals(ModelChange.CONFIRMED, binding.status.change)
        assertTrue(binding.status.refreshing)
        assertEquals(b, repo.state.models.currentModel)
        finish()
        assertNotEquals(pick.operationToken, reads.last())
        assertNotEquals(reads.first(), reads.last())
        assertEquals(1, writes)
        assertEquals(1, applies)
        assertEquals(setOf(ThinkingLength.SHORT, ThinkingLength.LONG), repo.state.models.availableModels.last().supportedThinkingLengths)
        val history = SessionReadSnapshot(checkNotNull(initial.session), composer = initial.composer)
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, read.operationToken, history)))
        assertEquals(b, repo.state.models.currentModel)
        assertFalse(binding.busy())
    }

    @Test fun inlineDefaultAndAdvertisedThinkingOnly() {
        inline = true
        binding.synchronize()
        binding.submit(SetDefaultModelIntent(fence, "save", a), a)
        assertEquals(a, repo.state.models.defaultModel)
        assertEquals(ModelChange.CONFIRMED, binding.status.change)
        binding.submit(SetThinkingLengthIntent(fence, "unsupported", ThinkingLength.MEDIUM), a)
        assertEquals(ModelChange.REFUSED, binding.status.change)
        assertEquals(1, writes)
        binding.submit(SetThinkingLengthIntent(fence, "short", ThinkingLength.SHORT), a)
        assertEquals(ThinkingLength.SHORT, repo.state.models.thinkingLength)
        assertTrue(binding.status.effortKnown)
        assertFalse(binding.status.pending)
        assertEquals(2, applies)
        assertEquals(2, writes)
    }

    @Test fun wrongDefaultReadbackNeverBecomesConfirmation() {
        load()
        ignoreWrite = true
        binding.submit(SetDefaultModelIntent(fence, "save", a), a)
        finish()
        assertEquals(ModelChange.ERROR, binding.status.change)
        finish()
        assertEquals(ModelChange.ERROR, binding.status.change)
        assertEquals(b, repo.state.models.defaultModel)
        assertEquals(1, writes)
    }

    @Test fun uncertaintyRequiresReadAndCannotReplay() {
        load()
        uncertain = true
        binding.submit(pick, a)
        finish()
        assertTrue(binding.status.refreshing)
        assertEquals(ModelChange.ERROR, binding.status.change)
        finish()
        uncertain = false
        binding.submit(pick, a)
        finish()
        assertEquals(ModelChange.ERROR, binding.status.change)
        assertEquals(1, writes)
        assertEquals(a, repo.state.models.currentModel)
    }

    @Test fun staleWriteDeliveryCannotReachReplacement() {
        load()
        binding.submit(pick, a)
        work()
        binding.invalidate()
        repo.replaceSession("next")
        val next = repo.state
        deliver()
        assertSame(next, repo.state)
        assertEquals(0, applies)
        assertEquals(ModelChange.IDLE, binding.status.change)
    }

    @Test fun providerDenialAndSendingDoNotWrite() {
        load()
        denied = true
        binding.submit(pick, a)
        finish()
        assertEquals(ModelChange.ERROR, binding.status.change)
        assertEquals(HermesErrorCode.PROVIDER_UNAVAILABLE, repo.state.lastError?.code)
        assertTrue(repo.begin(SendMessageIntent(fence, "send", "draft")))
        binding.submit(pick, a)
        assertEquals(ModelChange.REFUSED, binding.status.change)
        assertTrue(workers.isEmpty())
        assertEquals(0, writes)
    }

    @Test fun busyGateProtectsSendAndPreservesProviderError() {
        val port = object : HermesFeaturePort {
            override fun readSession(intent: ReadSessionIntent): SessionReadResult = error("history")
            override fun selectModel(intent: SelectModelIntent): ModelSelectionResult = error("duplicate")
            override fun setDefaultModel(intent: SetDefaultModelIntent): DefaultModelResult = error("duplicate")
            override fun setThinkingLength(intent: SetThinkingLengthIntent): ThinkingLengthResult = error("duplicate")
            override fun stop(intent: StopIntent): StopResult = error("stop")
            override fun send(intent: SendMessageIntent) = SendFailed(intent.fence, intent.operationToken,
                HermesFeatureError(HermesErrorCode.PROVIDER_UNAVAILABLE, "unavailable"))
        }
        val dispatcher = HermesChatActionDispatcher(repository, port, binding)
        val send = SendMessageIntent(fence, "send", "draft")
        binding.synchronize()
        assertEquals(HermesChatActionResult.REJECTED, dispatcher.send(send))
        assertEquals(HermesChatActionResult.REJECTED, dispatcher.selectModel(pick))
        assertFalse(repo.state.composer.isSending)
        finish()
        assertEquals(HermesChatActionResult.PROVIDER_UNAVAILABLE, dispatcher.send(send))
        assertEquals("draft", repo.state.composer.draftText)
    }

    @Test fun unavailableSelectionCanRecoverAndUnknownEffortIsNotEvidence() {
        catalog = catalog.copy(currentModel = null)
        load()
        missingEffort = true
        binding.submit(pick, null)
        finish(); finish()
        assertEquals(b, repo.state.models.currentModel)
        assertFalse(binding.status.effortKnown)
        assertNotNull(binding.status.refreshError)
        binding.submit(SetThinkingLengthIntent(fence, "old", ThinkingLength.SHORT), a)
        assertEquals(ModelChange.REFUSED, binding.status.change)
        assertTrue(workers.isEmpty())
    }

    @Test fun supersededHandleAndClosedCallbackDoNotPublish() {
        binding.synchronize()
        work()
        val other = checkNotNull(repo.prepareInventory(ReadSessionIntent(fence, "other"), null))
        deliver()
        assertEquals(initial, repo.state)
        assertTrue(other.commit(fence, "other", catalog))
        binding.refresh(fence, a)
        work()
        val before = repo.state
        binding.close()
        deliver()
        assertSame(before, repo.state)
        assertEquals(ModelChange.CLOSED, binding.status.change)
    }

    @Test fun lostPostReleasesMutationReservationAndReadsBackWithoutReplay() {
        load()
        val readsBeforeMutation = reads.size
        lost = true
        binding.submit(pick, a)
        work()
        assertTrue(posts.isEmpty())
        assertEquals(1, writes)
        assertEquals(a, repo.state.models.currentModel)
        lost = false
        binding.synchronize()
        assertTrue(binding.status.refreshing)
        assertEquals(a, repo.state.models.currentModel)
        work()
        deliver()
        assertEquals(readsBeforeMutation + 2, reads.size)
        assertEquals(b, repo.state.models.currentModel)
        assertEquals(fence, repo.state.sessionFence)
        assertEquals(1, applies)
        assertEquals(1, writes)
        assertNotEquals(ModelChange.CONFIRMED, binding.status.change)
        assertFalse(binding.status.pending)
    }
}
