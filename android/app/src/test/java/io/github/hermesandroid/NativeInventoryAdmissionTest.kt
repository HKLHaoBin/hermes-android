package io.github.hermesandroid

import io.github.hermesandroid.ui.*
import org.junit.Assert.*
import org.junit.Test

class NativeInventoryAdmissionTest {
    private val fence = SessionFence("session", 7L)
    private val session = SessionState(fence, status = SessionStatus.READY)
    private val a = ModelRef("shared", "a")
    private val b = ModelRef("shared", "b")
    private val read = ReadSessionIntent(fence, "same")
    private val message = MessageState("new", MessageRole.ASSISTANT, "answer")
    private val problem = HermesFeatureError(HermesErrorCode.FAILED, "failed")
    private val catalog = ModelInventoryState(
        listOf(ModelOption(a, supportedThinkingLengths = setOf(ThinkingLength.LONG)), ModelOption(b)),
        currentModel = a, defaultModel = b, thinkingLength = ThinkingLength.LONG,
    )
    private val ready = HermesUiState(connection = ConnectionState(ConnectionStatus.CONNECTED), session = session)
    private val repository = InMemoryHermesUiRepository(ready)
    private val port: ModelInventoryRepository = repository

    private fun prepare() = checkNotNull(port.prepareInventory(read, repository.state.models.currentModel))
    private fun ModelInventoryRepository.Refresh.publish(models: ModelInventoryState = catalog) =
        commit(fence, read.operationToken, models)

    private fun history(snapshot: SessionReadSnapshot) = SessionReadSucceeded(fence, read.operationToken, snapshot)
    private fun admit(snapshot: SessionReadSnapshot) {
        assertTrue(repository.begin(read))
        assertEquals(ApplyResult.APPLIED, repository.apply(history(snapshot)))
    }

    @Test fun onlyModelsChangeAndReadOwnershipSurvives() {
        val binding = AttachmentOperationBinding(fence.sessionId, "draft", "file")
        val initial = ready.copy(
            messages = listOf(message.copy(id = "prior")),
            contextUsage = ContextUsageState(11L, 100L),
            workspace = WorkspaceState(displayName = "work"),
            terminal = TerminalState(TerminalStatus.IDLE, lines = listOf(TerminalLine("output"))),
            composer = ComposerState(draftText = "keep", attachmentOperation = binding,
                attachmentOperations = listOf(binding), attachments = listOf(
                    ComposerAttachmentState("pick", "name", ComposerAttachmentStatus.READY, "file"))),
            lastError = problem,
        )
        val repo = InMemoryHermesUiRepository(initial)
        val owner = repo.attachmentOwner
        assertTrue(repo.begin(read))
        val handle = checkNotNull(repo.prepareInventory(read, null))
        assertSame(initial, repo.state)
        val loaded = NativeModelReadResult.Loaded(fence, read.operationToken, catalog)
        assertTrue(handle.commit(loaded.fence, loaded.operationToken, loaded.models))
        assertEquals(initial.copy(models = catalog), repo.state)
        assertSame(initial.composer, repo.state.composer)
        assertSame(owner, repo.attachmentOwner)
        assertFalse(handle.publish(ModelInventoryState()))
        assertFalse(repo.begin(read))
        val old = history(SessionReadSnapshot(session, listOf(message), ModelInventoryState(currentModel = b)))
        assertEquals(ApplyResult.APPLIED, repo.apply(old))
        assertEquals(listOf(message), repo.state.messages)
        assertEquals(catalog, repo.state.models)
        assertSame(owner, repo.attachmentOwner)
        assertEquals(ApplyResult.REJECTED, repo.apply(old))
    }

    @Test fun historyDuringRefreshAndLaterOmissionDoNotErasePublication() {
        val first = prepare()
        assertTrue(repository.begin(read))
        assertTrue(first.publish())
        val old = catalog.copy(currentModel = b, availableModels = emptyList(), error = "obsolete")
        assertEquals(ApplyResult.APPLIED, repository.apply(history(SessionReadSnapshot(session, models = old))))
        assertEquals(catalog, repository.state.models)
        val next = prepare()
        admit(SessionReadSnapshot(session, listOf(message), composer = ComposerState("edited")))
        assertEquals(catalog, repository.state.models)
        val before = repository.state
        assertTrue(next.publish(catalog.copy(currentModel = b)))
        assertEquals(before.copy(models = catalog.copy(currentModel = b)), repository.state)
        admit(SessionReadSnapshot(session, models = catalog))
        assertEquals(catalog, repository.state.models)
        assertTrue(prepare().publish(ModelInventoryState()))
        assertEquals(ModelInventoryState(), repository.state.models)
    }

    @Test fun sameTokenSupersessionAndOriginalOwnerOnly() {
        val other = InMemoryHermesUiRepository(ready)
        val independent = checkNotNull(other.prepareInventory(read, null))
        val stale = prepare()
        val fresh = prepare()
        stale.invalidate()
        assertFalse(stale.publish())
        assertFalse(fresh.commit(fence.copy(generation = 8L), read.operationToken, catalog))
        assertFalse(fresh.commit(fence, "other", catalog))
        assertFalse(fresh.publish(catalog.copy(isLoading = true)))
        assertFalse(fresh.publish(catalog.copy(error = "unavailable")))
        assertNull(port.prepareInventory(read, a))
        assertNull(port.prepareInventory(read.copy(fence = fence.copy(sessionId = "other")), null))
        assertSame(ready, repository.state)
        assertTrue(fresh.publish())
        assertSame(ready, other.state)
        assertTrue(independent.publish(catalog.copy(currentModel = b)))
        assertEquals(a, repository.state.models.currentModel)
        assertNull(port.prepareInventory(read, null))
        assertNull(port.prepareInventory(read, b))
        val abandoned = prepare()
        abandoned.invalidate()
        abandoned.invalidate()
        assertFalse(abandoned.publish())
        val newest = prepare()
        fresh.invalidate()
        assertFalse(fresh.publish())
        assertTrue(newest.publish())
    }

    @Test fun historySelectionAndBusyRoundTripsRetireTheOriginalHandle() {
        assertTrue(prepare().publish())
        val changed = prepare()
        admit(SessionReadSnapshot(session, models = catalog.copy(currentModel = b)))
        admit(SessionReadSnapshot(session, models = catalog))
        assertFalse(changed.publish())
        val busy = prepare()
        admit(SessionReadSnapshot(session.copy(running = true, status = SessionStatus.RUNNING)))
        assertNull(port.prepareInventory(read, a))
        admit(SessionReadSnapshot(session))
        assertFalse(busy.publish())
        val sending = prepare()
        admit(SessionReadSnapshot(session, composer = ComposerState(activeOperationToken = "remote")))
        assertNull(port.prepareInventory(read, a))
        admit(SessionReadSnapshot(session))
        assertFalse(sending.publish())
        assertTrue(prepare().publish())
    }

    @Test fun interveningPendingMutationsAndConfirmationsOutrankOverlappingHistory() {
        val mutations = listOf(
            SelectModelIntent(fence, "model", b) to ModelSelectionSucceeded(fence, "model", b),
            SetDefaultModelIntent(fence, "default", a) to DefaultModelSucceeded(fence, "default", a, a),
            SetThinkingLengthIntent(fence, "length", ThinkingLength.SHORT) to
                ThinkingLengthSucceeded(fence, "length", ThinkingLength.SHORT),
        )
        for ((intent, result) in mutations) {
            for (historyFirst in listOf(false, true)) {
                assertTrue(prepare().publish())
                val stale = prepare()
                assertTrue(repository.begin(intent))
                assertFalse(stale.publish())
                assertNull(port.prepareInventory(read, a))
                assertTrue(repository.begin(read))
                val overlapping = history(SessionReadSnapshot(session, listOf(message), catalog))
                if (historyFirst) assertEquals(ApplyResult.APPLIED, repository.apply(overlapping))
                assertEquals(ApplyResult.APPLIED, repository.apply(result))
                if (!historyFirst) assertEquals(ApplyResult.APPLIED, repository.apply(overlapping))
                val expected = when (intent) {
                    is SelectModelIntent -> catalog.copy(currentModel = b)
                    is SetDefaultModelIntent -> catalog.copy(defaultModel = a)
                    is SetThinkingLengthIntent -> catalog.copy(thinkingLength = ThinkingLength.SHORT)
                    else -> error("unexpected mutation")
                }
                assertFalse(stale.publish())
                admit(SessionReadSnapshot(session))
                assertEquals(expected, repository.state.models)
            }
        }
    }

    @Test fun pendingSelectionCannotBeDisplacedByHistoryOrRevivedByFailure() {
        assertTrue(prepare().publish())
        val stale = prepare()
        assertTrue(repository.begin(SelectModelIntent(fence, "change", b)))
        admit(SessionReadSnapshot(session, models = catalog.copy(currentModel = b)))
        assertEquals(a, repository.state.models.currentModel)
        assertEquals(ApplyResult.APPLIED, repository.apply(ModelSelectionFailed(fence, "change", problem)))
        assertFalse(stale.publish())
        val same = prepare()
        assertTrue(repository.begin(SelectModelIntent(fence, "select", a)))
        assertEquals(ApplyResult.APPLIED, repository.apply(ModelSelectionSucceeded(fence, "select", a)))
        assertFalse(same.publish())
        val unsupported = prepare()
        assertTrue(repository.begin(SetThinkingLengthIntent(fence, "think", ThinkingLength.SHORT)))
        assertEquals(ApplyResult.UNSUPPORTED, repository.apply(ThinkingLengthFailed(fence, "think",
            problem.copy(code = HermesErrorCode.UNSUPPORTED))))
        assertFalse(unsupported.publish())
        assertEquals(catalog, repository.state.models)
    }

    @Test fun acceptedSendFencesEvenAfterSettlementButRejectedBeginDoesNot() {
        val plain = SendMessageIntent(fence, "send", "text")
        val first = prepare()
        assertFalse(repository.begin(plain.copy(fence = fence.copy(generation = 6L))))
        assertTrue(first.publish())
        val stale = prepare()
        assertTrue(repository.begin(plain))
        assertNull(port.prepareInventory(read, a))
        assertFalse(stale.publish())
        assertEquals(ApplyResult.APPLIED, repository.apply(SendSucceeded(fence, "send", message)))
        assertFalse(stale.publish())
        val next = prepare()
        val binding = AttachmentOperationBinding(fence.sessionId, "file-send", "id")
        assertTrue(repository.begin(SendMessageIntent(fence, "file-send", "text", binding)))
        assertEquals(ApplyResult.APPLIED, repository.apply(SendFailed(fence, "file-send", problem)))
        assertFalse(next.publish())
        assertEquals(binding, repository.state.composer.attachmentOperation)
        val before = repository.state
        assertTrue(prepare().publish(catalog.copy(currentModel = b)))
        assertEquals(before.copy(models = catalog.copy(currentModel = b)), repository.state)
    }

    @Test fun replacementAndCandidateAdoptionResetGenerationOwnership() {
        assertTrue(prepare().publish())
        val preview = checkNotNull(repository.prepareCandidate(fence, "next", "candidate"))
        val target = preview.intent.fence
        val replacement = catalog.copy(currentModel = b)
        val reply = SessionReadSucceeded(target, "candidate",
            SessionReadSnapshot(session.copy(fence = target), models = replacement))
        val stillValid = prepare()
        assertFalse(preview.commit(reply.copy(operationToken = "bad")))
        assertTrue(stillValid.publish())
        val stale = prepare()
        assertTrue(preview.commit(reply))
        assertFalse(stale.publish())
        assertEquals(replacement, repository.state.models)
        val old = checkNotNull(port.prepareInventory(read.copy(fence = target), b))
        val sameId = repository.replaceSession(target.sessionId)
        assertFalse(old.commit(target, read.operationToken, catalog))
        assertNotEquals(target, sameId)
        assertEquals(ModelInventoryState(), repository.state.models)
        val current = read.copy(fence = sameId)
        assertNull(port.prepareInventory(current, null)) // still loading
        assertTrue(repository.begin(current))
        assertEquals(ApplyResult.APPLIED, repository.apply(SessionReadSucceeded(sameId, read.operationToken,
            SessionReadSnapshot(session.copy(fence = sameId)))))
        assertTrue(checkNotNull(port.prepareInventory(current, null)).commit(sameId, read.operationToken, catalog))
    }

    @Test fun unboundHistoryAndReplacementKeepLegacyBehavior() {
        admit(SessionReadSnapshot(session, models = catalog))
        assertNull(port.prepareInventory(read, b))
        admit(SessionReadSnapshot(session))
        assertEquals(ModelInventoryState(), repository.state.models)
        admit(SessionReadSnapshot(session, models = catalog))
        repository.replaceSession(fence.sessionId)
        assertEquals(catalog, repository.state.models)
    }

    @Test fun readOnlyDelegateCannotChangePublishedChoices() {
        val backing = mutableSetOf(ThinkingLength.SHORT, ThinkingLength.LONG)
        val view = object : Set<ThinkingLength> by backing {}
        val option = ModelOption(a, supportedThinkingLengths = view)
        assertTrue(prepare().publish(catalog.copy(availableModels = listOf(option))))
        backing.clear()
        assertTrue(view.isEmpty())
        assertEquals(setOf(ThinkingLength.SHORT, ThinkingLength.LONG),
            repository.state.models.availableModels.single().supportedThinkingLengths)
    }

    @Test fun selectionChangeDropsOnlyPublishedProjection() {
        val status = mapOf("supports_reasoning_effort" to true, "supported_efforts" to listOf("low"),
            "reasoning_effort" to "low")
        // Equal values, different origins: only a's choices came from this projection.
        val independent = ModelOption(b, supportedThinkingLengths = setOf(ThinkingLength.SHORT))
        val base = catalog.copy(availableModels = listOf(ModelOption(a), independent))
        val projected = NativeReasoningOptions.project(base, a, status)
        assertTrue(prepare().publish(projected.inventory))
        assertEquals(setOf(ThinkingLength.SHORT), repository.state.models.availableModels.first().supportedThinkingLengths)
        assertTrue(repository.begin(SelectModelIntent(fence, "switch", b)))
        assertEquals(ApplyResult.APPLIED, repository.apply(ModelSelectionSucceeded(fence, "switch", b)))
        val late = NativeReasoningOptions.project(repository.state.models, a, status)
        assertEquals(b, late.inventory.currentModel)
        assertTrue(late.inventory.availableModels.first().supportedThinkingLengths.isEmpty())
        assertEquals(independent, late.inventory.availableModels.last())
    }

    @Test fun publishedCollectionsAreDetachedFromMutableInputs() {
        val choices = mutableSetOf(ThinkingLength.SHORT)
        val options = mutableListOf(ModelOption(a, supportedThinkingLengths = choices))
        val handle = prepare()
        assertFalse(handle.publish(catalog.copy(availableModels = options + options)))
        assertTrue(handle.publish(catalog.copy(availableModels = options)))
        choices.clear()
        options.clear()
        assertEquals(setOf(ThinkingLength.SHORT), repository.state.models.availableModels.single().supportedThinkingLengths)
    }
}
