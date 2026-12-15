package io.github.hermesandroid

import io.github.hermesandroid.NativeModelExchange.Operation
import io.github.hermesandroid.NativeModelExchange.Result as Wire
import io.github.hermesandroid.NativeModelPreferences.Access
import io.github.hermesandroid.NativeModelPreferences.Problem
import io.github.hermesandroid.NativeModelPreferences.Ticket
import io.github.hermesandroid.NativeModelPreferences.Write
import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.DefaultModelSucceeded
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ModelSelectionSucceeded
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.ThinkingLength
import io.github.hermesandroid.ui.ThinkingLengthSucceeded
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeModelPreferencesTest {
    private val a = ModelRef("shared", "a")
    private val b = ModelRef("shared", "b")
    private val fence = SessionFence("session", 2)
    private val owner = Any()
    private val calls = mutableListOf<String>()
    private val operations = mutableSetOf<Operation>()
    private var catalog = ModelInventoryState(listOf(ModelOption(a), ModelOption(b)), a, b)
    private var state = HermesUiState(
        connection = ConnectionState(ConnectionStatus.CONNECTED),
        session = SessionState(fence, status = SessionStatus.READY),
        models = catalog.copy(thinkingLength = ThinkingLength.LONG),
    )
    private var effort = "high"
    private var omitEffort = false
    private var levels = listOf("low", "high")
    private var effortFailed = false
    private var sequence = 0L
    private var configured = true
    private var current = true
    private var worker = true
    private var readFailure = false
    private var wrongToken = false
    private var onPost: () -> Unit = {}
    private var postResult: Wire? = null
    private val defaultIntent = SetDefaultModelIntent(fence, "default", a)

    private fun ticket() = Ticket(++sequence, state.models.currentModel) { Access(state, !configured) }

    private fun post(operation: Operation, route: String): Wire {
        assertTrue(operations.add(operation))
        calls.add(route)
        onPost()
        return postResult ?: Wire.Decoded(owner, operation, emptyMap<String, Any>())
    }

    private val adapter = NativeModelPreferences(
        readModels = { request ->
            calls.add("models")
            assertEquals(state.sessionFence, request.fence)
            if (readFailure) NativeModelReadResult.Failed(request.fence, request.operationToken,
                HermesFeatureError(HermesErrorCode.FAILED, "Unavailable"))
            else NativeModelReadResult.Loaded(request.fence, if (wrongToken) "other" else request.operationToken, catalog)
        },
        updateSession = { op, id, target ->
            assertEquals(fence.sessionId, id)
            assertEquals(b, target)
            post(op, "session")
        },
        updateDefault = { op, target ->
            assertEquals(a, target)
            post(op, "default")
        },
        readEffort = { op, target ->
            assertTrue(operations.add(op))
            assertEquals(catalog.currentModel, target)
            calls.add("effort")
            val status = mutableMapOf<String, Any>("supports_reasoning_effort" to true, "supported_efforts" to levels)
            if (!omitEffort) status["reasoning_effort"] = effort
            if (effortFailed) Wire.ReadFailed else Wire.Decoded(owner, op, status)
        },
        writeEffort = { op, target, value ->
            assertEquals(a, target)
            post(op, "set:$value")
        },
        owns = { reply, op -> reply.owner === owner && reply.operation === op },
        runtimeCurrent = { current },
        onWorker = { worker },
    )

    @Test
    fun verifiedDefaultAllowsSelectionRecoveryDespiteMissingCurrent() {
        postResult = Wire.Uncertain
        assertEquals(Write.UNCERTAIN, adapter.setDefaultModel(defaultIntent, ticket()).write)
        postResult = null
        catalog = catalog.copy(currentModel = null, defaultModel = a)
        val read = adapter.refresh(ReadSessionIntent(fence, "default-read"), ticket())
        assertEquals(Problem.UNAVAILABLE, read.problem)
        assertEquals(Write.NONE, read.write)
        val models = (read.result as NativeModelReadResult.Loaded).models
        assertNull(models.currentModel)
        assertEquals(a, models.defaultModel)
        state = state.copy(models = models)
        assertEquals(Problem.STALE_SESSION, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        onPost = { catalog = catalog.copy(currentModel = b) }
        val recovery = adapter.selectModel(SelectModelIntent(fence, "recover", b), ticket())
        assertEquals(ModelSelectionSucceeded(fence, "recover", b), recovery.result)
        assertEquals(listOf("models", "default", "models", "models", "session", "models"), calls)
    }

    @Test
    fun verifiedDefaultDoesNotHideFailedEffortRead() {
        postResult = Wire.Uncertain
        assertEquals(Write.UNCERTAIN, adapter.setDefaultModel(defaultIntent, ticket()).write)
        postResult = null
        effortFailed = true
        val read = adapter.refresh(ReadSessionIntent(fence, "reconcile"), ticket())
        assertEquals(Problem.UNKNOWN, read.problem)
        assertNull(read.projection)
        assertEquals(b, (read.result as NativeModelReadResult.Loaded).models.defaultModel)
        onPost = { catalog = catalog.copy(currentModel = b) }
        val recovery = adapter.selectModel(SelectModelIntent(fence, "recover", b), ticket())
        assertEquals(Write.CONFIRMED, recovery.write)
        assertEquals(listOf("models", "default", "models", "effort", "models", "session", "models"), calls)
    }

    @Test
    fun absentUnlistedOrStaleDefaultCannotUnlockSelection() {
        postResult = Wire.Uncertain
        assertEquals(Write.UNCERTAIN, adapter.setDefaultModel(defaultIntent, ticket()).write)
        val pick = SelectModelIntent(fence, "recover", b)
        catalog = catalog.copy(currentModel = null, defaultModel = null)
        adapter.refresh(ReadSessionIntent(fence, "absent"), ticket())
        assertEquals(Problem.REFRESH_REQUIRED, adapter.selectModel(pick, ticket()).problem)
        catalog = catalog.copy(defaultModel = ModelRef(a.modelId, "unlisted"))
        adapter.refresh(ReadSessionIntent(fence, "unlisted"), ticket())
        assertEquals(Problem.REFRESH_REQUIRED, adapter.selectModel(pick, ticket()).problem)
        catalog = catalog.copy(defaultModel = a)
        wrongToken = true
        assertEquals(Problem.STALE_SESSION, adapter.refresh(ReadSessionIntent(fence, "stale"), ticket()).problem)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.selectModel(pick, ticket()).problem)
        assertEquals(listOf("models", "default", "models", "models", "models"), calls)
    }

    @Test
    fun sessionSelectionRecoversMissingCurrentWithoutWritingDefault() {
        catalog = catalog.copy(currentModel = null, defaultModel = a)
        state = state.copy(models = catalog)
        val read = adapter.refresh(ReadSessionIntent(fence, "read"), ticket())
        assertEquals(Problem.UNAVAILABLE, read.problem)
        assertNull((read.result as NativeModelReadResult.Loaded).models.currentModel)
        assertEquals(Problem.UNAVAILABLE, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        onPost = { catalog = catalog.copy(currentModel = b) }
        val choice = adapter.selectModel(SelectModelIntent(fence, "pick", b), ticket())
        assertEquals(ModelSelectionSucceeded(fence, "pick", b), choice.result)
        assertEquals(listOf("models", "models", "session", "models"), calls)
    }

    @Test
    fun missingSessionSelectionIsUnknown() {
        onPost = { catalog = catalog.copy(currentModel = null) }
        val outcome = adapter.selectModel(SelectModelIntent(fence, "pick", b), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        assertEquals(listOf("models", "session", "models"), calls)
    }

    @Test
    fun requestedIdWithoutProviderIsUnknown() {
        onPost = { catalog = catalog.copy(currentModel = ModelRef(b.modelId)) }
        val outcome = adapter.selectModel(SelectModelIntent(fence, "pick", b), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
    }

    @Test
    fun requestedPairDroppedFromCatalogCannotConfirmSelection() {
        onPost = { catalog = catalog.copy(currentModel = b, availableModels = listOf(ModelOption(a)), defaultModel = a) }
        val outcome = adapter.selectModel(SelectModelIntent(fence, "pick", b), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
    }

    @Test
    fun knownOtherSessionProviderIsMismatch() {
        val outcome = adapter.selectModel(SelectModelIntent(fence, "pick", b), ticket())
        assertEquals(Problem.MISMATCH, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(listOf("models", "session", "models"), calls)
    }

    @Test
    fun missingDefaultCannotBeInferredFromCurrent() {
        onPost = { catalog = catalog.copy(defaultModel = null) }
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.selectModel(SelectModelIntent(fence, "blocked", b), ticket()).problem)
        assertEquals(listOf("models", "default", "models"), calls)
    }

    @Test
    fun foreignReadPrecedesMissingDefault() {
        onPost = { wrongToken = true; catalog = catalog.copy(defaultModel = null) }
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(Problem.STALE_SESSION, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
    }

    @Test
    fun changedSelectionCannotDisproveOriginalEffort() {
        onPost = { catalog = catalog.copy(currentModel = b) }
        val outcome = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "short", ThinkingLength.SHORT), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        assertEquals(listOf("models", "effort", "set:low", "models"), calls)
    }

    @Test
    fun missingSelectionCannotDisproveOriginalEffort() {
        onPost = { catalog = catalog.copy(currentModel = null) }
        val outcome = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "clear", ThinkingLength.AUTO), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(listOf("models", "effort", "set:", "models"), calls)
    }

    @Test
    fun installedDefaultRequiresIndependentExactPair() {
        onPost = { catalog = catalog.copy(defaultModel = a) }
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(DefaultModelSucceeded(fence, "default", a, a), outcome.result)
        assertEquals(Write.CONFIRMED, outcome.write)
        assertEquals(listOf("models", "default", "models"), calls)
    }

    @Test
    fun sessionMatchAndSameModelIdDoNotProveDefault() {
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(Problem.MISMATCH, outcome.problem)
        assertEquals(HermesErrorCode.FAILED, outcome.result.error?.code)
    }

    @Test
    fun onlyAdvertisedChoicesAndExplicitClearWithFreshConfirmation() {
        val read = adapter.refresh(ReadSessionIntent(fence, "refresh"), ticket())
        val projection = requireNotNull(read.projection)
        assertTrue(projection.canClear)
        assertEquals(setOf(ThinkingLength.SHORT, ThinkingLength.LONG), projection.choices)
        val repository = InMemoryHermesUiRepository(state)
        val unsupported = SetThinkingLengthIntent(fence, "medium", ThinkingLength.MEDIUM)
        assertTrue(repository.begin(unsupported))
        val denied = adapter.setThinkingLength(unsupported, ticket())
        assertEquals(Write.NONE, denied.write)
        assertEquals(HermesErrorCode.UNSUPPORTED, denied.result.error?.code)
        assertEquals(ApplyResult.UNSUPPORTED, repository.apply(denied.result))
        assertEquals(ThinkingLength.LONG, repository.state.models.thinkingLength)
        assertEquals(0, calls.count { it.startsWith("set:") })
        onPost = { effort = "low" }
        val short = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "short", ThinkingLength.SHORT), ticket())
        assertEquals(ThinkingLengthSucceeded(fence, "short", ThinkingLength.SHORT), short.result)
        assertEquals(listOf("models", "effort", "set:low", "models", "effort"), calls.takeLast(5))
        onPost = { effort = "" }
        val clear = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "clear", ThinkingLength.AUTO), ticket())
        assertEquals(ThinkingLengthSucceeded(fence, "clear", ThinkingLength.AUTO), clear.result)
        assertEquals(listOf("models", "effort", "set:", "models", "effort"), calls.takeLast(5))
    }

    @Test
    fun retainedThinkingValueIsNotReadback() {
        onPost = { effort = "unknown" }
        val outcome = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "high", ThinkingLength.LONG), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertNull(outcome.projection)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
    }

    @Test
    fun missingEffortCannotConfirmClear() {
        onPost = { omitEffort = true }
        val outcome = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "clear", ThinkingLength.AUTO), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(listOf("models", "effort", "set:", "models", "effort"), calls)
    }

    @Test
    fun unusableCapabilitiesCannotProveMismatch() {
        onPost = { levels = emptyList() }
        val outcome = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "low", ThinkingLength.SHORT), ticket())
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
    }

    @Test
    fun knownDifferentEffortIsMismatch() {
        onPost = { effort = "low" }
        val outcome = adapter.setThinkingLength(SetThinkingLengthIntent(fence, "high", ThinkingLength.LONG), ticket())
        assertEquals(Problem.MISMATCH, outcome.problem)
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
    }

    @Test
    fun rejectsLoadingSendingStaleAndKnownConfigurationBeforeIo() {
        val original = state
        fun change() = adapter.setDefaultModel(defaultIntent, ticket())
        state = original.copy(models = catalog.copy(isLoading = true))
        assertEquals(Problem.LOADING, change().problem)
        state = original.copy(composer = ComposerState(isSending = true))
        assertEquals(Problem.SENDING, change().problem)
        state = original.copy(session = SessionState(fence.copy(generation = 3), status = SessionStatus.READY))
        assertEquals(Problem.STALE_SESSION, change().problem)
        state = original
        configured = false
        assertEquals(HermesErrorCode.PROVIDER_UNAVAILABLE, change().result.error?.code)
        configured = true
        worker = false
        assertEquals(Problem.NOT_DISPATCHED, change().problem)
        worker = true
        current = false
        assertEquals(Problem.STALE_RUNTIME, change().problem)
        assertTrue(calls.isEmpty())
    }

    @Test
    fun supersededSelectionAndForeignReadNeverWrite() {
        val captured = ticket()
        state = state.copy(models = catalog.copy(currentModel = b))
        val change = SetThinkingLengthIntent(fence, "old", ThinkingLength.SHORT)
        assertEquals(Problem.STALE_SESSION, adapter.setThinkingLength(change, captured).problem)
        state = state.copy(models = catalog)
        wrongToken = true
        assertEquals(Problem.STALE_SESSION, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        assertEquals(listOf("models"), calls)
    }

    @Test
    fun uncertainDispatchRequiresRefreshAndNeverReplaysTicket() {
        postResult = Wire.Uncertain
        val original = ticket()
        val outcome = adapter.setDefaultModel(defaultIntent, original)
        assertEquals(Write.UNCERTAIN, outcome.write)
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        adapter.refresh(ReadSessionIntent(fence, "reconcile"), ticket())
        assertEquals(Problem.STALE_SESSION, adapter.setDefaultModel(defaultIntent, original).problem)
        assertEquals(Problem.STALE_SESSION, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        assertEquals(listOf("models", "default", "models", "effort"), calls)
    }

    @Test
    fun effortRequiresKnownReadOfOriginalPairAndOldWriteCannotFollowNewWrite() {
        val first = SetThinkingLengthIntent(fence, "first", ThinkingLength.SHORT)
        postResult = Wire.Uncertain
        assertEquals(Write.UNCERTAIN, adapter.setThinkingLength(first, ticket()).write)
        postResult = null
        fun stillBlocked(selected: ModelRef?) {
            catalog = catalog.copy(currentModel = selected)
            state = state.copy(models = catalog)
            adapter.refresh(ReadSessionIntent(fence, "refresh-$sequence"), ticket())
            assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        }
        stillBlocked(b) // same model ID, different provider
        stillBlocked(null)
        effortFailed = true
        stillBlocked(a)
        effortFailed = false
        effort = "unknown"
        stillBlocked(a)
        effort = "low"
        adapter.refresh(ReadSessionIntent(fence, "reconcile"), ticket())
        onPost = { effort = "high" }
        val second = SetThinkingLengthIntent(fence, "second", ThinkingLength.LONG)
        assertEquals(Write.CONFIRMED, adapter.setThinkingLength(second, ticket()).write)
        assertEquals(Problem.STALE_SESSION, adapter.setThinkingLength(first, ticket()).problem)
        assertEquals(listOf("set:low", "set:high"), calls.filter { it.startsWith("set:") })
    }

    @Test
    fun selectionNeedsOriginalSessionAndDefaultNeedsInstalledPair() {
        postResult = Wire.Uncertain
        val pick = SelectModelIntent(fence, "select", b)
        assertEquals(Write.UNCERTAIN, adapter.selectModel(pick, ticket()).write)
        val original = state
        val other = SessionFence("other", 3)
        state = state.copy(session = SessionState(other, status = SessionStatus.READY))
        adapter.refresh(ReadSessionIntent(other, "wrong"), ticket())
        val change = defaultIntent.copy(fence = other)
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(change, ticket()).problem)
        state = original
        adapter.refresh(ReadSessionIntent(fence, "session-read"), ticket())
        assertEquals(Write.UNCERTAIN, adapter.setDefaultModel(defaultIntent, ticket()).write)
        catalog = catalog.copy(defaultModel = null)
        adapter.refresh(ReadSessionIntent(fence, "no-default"), ticket())
        val next = defaultIntent.copy(operationToken = "next")
        assertEquals(Problem.REFRESH_REQUIRED, adapter.setDefaultModel(next, ticket()).problem)
        catalog = catalog.copy(defaultModel = a)
        adapter.refresh(ReadSessionIntent(fence, "default-read"), ticket())
        postResult = null
        assertEquals(Write.CONFIRMED, adapter.setDefaultModel(next, ticket()).write)
        assertEquals(Problem.STALE_SESSION, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        assertEquals(2, calls.count { it == "default" })
    }

    @Test
    fun fullReplayLedgerRefusesNewWritesWithoutEviction() {
        catalog = catalog.copy(defaultModel = a)
        repeat(1024) { index ->
            val intent = defaultIntent.copy(operationToken = "write-$index")
            assertEquals(Write.CONFIRMED, adapter.setDefaultModel(intent, ticket()).write)
        }
        assertEquals(Problem.NOT_DISPATCHED, adapter.setDefaultModel(defaultIntent, ticket()).problem)
        val oldest = defaultIntent.copy(operationToken = "write-0")
        assertEquals(Problem.STALE_SESSION, adapter.setDefaultModel(oldest, ticket()).problem)
        assertEquals(1024, calls.count { it == "default" })
    }

    @Test
    fun foreignWriteAcknowledgementCannotAuthorizeReadback() {
        postResult = Wire.Decoded(owner, Operation(), emptyMap<String, Any>())
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(Write.UNCERTAIN, outcome.write)
        assertEquals(Problem.STALE_RUNTIME, outcome.problem)
        assertEquals(listOf("models", "default"), calls)
    }

    @Test
    fun failedReadbackIsNotConfigurationOrNoDispatch() {
        onPost = { readFailure = true }
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(Write.UNCONFIRMED, outcome.write)
        assertEquals(Problem.UNKNOWN, outcome.problem)
        assertEquals(listOf("models", "default", "models"), calls)
    }

    @Test
    fun runtimeReplacementAfterPostCannotSucceed() {
        onPost = { current = false }
        val outcome = adapter.setDefaultModel(defaultIntent, ticket())
        assertEquals(Problem.STALE_RUNTIME, outcome.problem)
        assertEquals(Write.UNCERTAIN, outcome.write)
        assertEquals(listOf("models", "default"), calls)
    }
}
