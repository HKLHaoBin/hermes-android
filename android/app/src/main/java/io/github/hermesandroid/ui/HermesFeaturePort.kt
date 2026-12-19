package io.github.hermesandroid.ui

import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDeliveryState
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentIdentityKey
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.AttachmentSendRequest
import io.github.hermesandroid.ComposerDraftCustody
import io.github.hermesandroid.ComposerDraftSession
import io.github.hermesandroid.NativeReasoningOptions
import io.github.hermesandroid.ui.chat.HermesComposerAttachmentCoordinator
import java.util.Collections

/** Stable, typed error information exposed to the presentation layer. */
enum class HermesErrorCode {
    INVALID_REQUEST,
    NOT_FOUND,
    CONFLICT,
    STALE_RESULT,
    UNSUPPORTED,
    PROVIDER_UNAVAILABLE,
    FAILED,
    PROVIDER_AUTHENTICATION,
}

data class HermesFeatureError(
    val code: HermesErrorCode,
    val message: String,
)

/** Every feature operation is tied to the session generation that admitted it. */
sealed interface HermesFeatureIntent {
    val fence: SessionFence
    val operationToken: String

    val sessionId: String get() = fence.sessionId

    fun requireOperationToken() {
        require(operationToken.isNotBlank()) { "operationToken must not be blank" }
    }
}

data class ReadSessionIntent(
    override val fence: SessionFence,
    override val operationToken: String,
) : HermesFeatureIntent {
    init {
        requireOperationToken()
    }
}

data class SelectModelIntent(
    override val fence: SessionFence,
    override val operationToken: String,
    val model: ModelRef,
) : HermesFeatureIntent {
    init {
        requireOperationToken()
    }
}

data class SetDefaultModelIntent(
    override val fence: SessionFence,
    override val operationToken: String,
    val model: ModelRef,
) : HermesFeatureIntent {
    init {
        requireOperationToken()
    }
}

data class SetThinkingLengthIntent(
    override val fence: SessionFence,
    override val operationToken: String,
    val thinkingLength: ThinkingLength,
) : HermesFeatureIntent {
    init {
        requireOperationToken()
    }
}

data class SendMessageIntent(
    override val fence: SessionFence,
    override val operationToken: String,
    val text: String,
    val attachmentOperation: AttachmentOperationBinding? = null,
    /** Prepared bytes are retained until this send-boundary call. */
    val attachmentSendRequest: AttachmentSendRequest? = null,
) : HermesFeatureIntent {
    init {
        requireOperationToken()
        require(text.isNotBlank()) { "message text must not be blank" }
        attachmentOperation?.let { binding ->
            require(binding.sessionId == fence.sessionId) {
                "attachment session binding does not match the intent session"
            }
            require(binding.operationToken == operationToken) {
                "attachment operation binding does not match the intent token"
            }
        }
        attachmentSendRequest?.let { request ->
            require(request.draft.operation == AttachmentOperation(fence.sessionId, operationToken)) {
                "attachment send request operation does not match the intent"
            }
            require(request.draft.text == text) {
                "attachment send request text does not match the intent"
            }
        }
    }
}

data class StopIntent(
    override val fence: SessionFence,
    override val operationToken: String,
    val targetOperationToken: String? = null,
) : HermesFeatureIntent {
    init {
        requireOperationToken()
        require(targetOperationToken == null || targetOperationToken.isNotBlank()) {
            "targetOperationToken must not be blank when present"
        }
    }
}

data class SessionReadSnapshot(
    val session: SessionState,
    val messages: List<MessageState> = emptyList(),
    val models: ModelInventoryState = ModelInventoryState(),
    val contextUsage: ContextUsageState = ContextUsageState(),
    val workspace: WorkspaceState = WorkspaceState(),
    val terminal: TerminalState = TerminalState(),
    val composer: ComposerState = ComposerState(),
) {
    init {
        messages.forEach { message ->
            message.attachmentBindings.forEach { binding ->
                require(binding.sessionId == session.sessionId) {
                    "message attachment session binding does not match the snapshot session"
                }
            }
        }
        composer.attachmentOperation?.let { binding ->
            require(binding.sessionId == session.sessionId) {
                "composer attachment session binding does not match the snapshot session"
            }
        }
        composer.attachmentOperations.forEach { binding ->
            require(binding.sessionId == session.sessionId) {
                "composer attachment session binding does not match the snapshot session"
            }
        }
    }
}

sealed interface HermesFeatureResult {
    val fence: SessionFence
    val operationToken: String
    val error: HermesFeatureError?
}

sealed interface SessionReadResult : HermesFeatureResult

data class SessionReadSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val snapshot: SessionReadSnapshot,
) : SessionReadResult {
    override val error: HermesFeatureError? = null

    init {
        require(snapshot.session.fence == fence) {
            "session read snapshot fence must match the result fence"
        }
    }
}

data class SessionReadFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
) : SessionReadResult

sealed interface ModelSelectionResult : HermesFeatureResult

data class ModelSelectionSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val model: ModelRef,
) : ModelSelectionResult {
    override val error: HermesFeatureError? = null
}

data class ModelSelectionFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
) : ModelSelectionResult

sealed interface DefaultModelResult : HermesFeatureResult

data class DefaultModelSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val model: ModelRef,
    val readBackModel: ModelRef,
) : DefaultModelResult {
    init {
        require(readBackModel == model) { "default model result must match its read-back value" }
    }

    /** A successful result is only valid after the provider persisted and read back [model]. */
    override val error: HermesFeatureError? = null
}

data class DefaultModelFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
) : DefaultModelResult

sealed interface ThinkingLengthResult : HermesFeatureResult

data class ThinkingLengthSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val thinkingLength: ThinkingLength,
) : ThinkingLengthResult {
    override val error: HermesFeatureError? = null
}

data class ThinkingLengthFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
) : ThinkingLengthResult

sealed interface SendResult : HermesFeatureResult

data class SendSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val message: MessageState,
    val attachmentDelivery: AttachmentDeliveryResult? = null,
) : SendResult {
    override val error: HermesFeatureError? = null

    init {
        require(message.attachmentBindings.all { it.sessionId == fence.sessionId }) {
            "sent message attachment session binding does not match the result session"
        }
        require(message.attachmentBindings.all { it.operationToken == operationToken }) {
            "sent message attachment operation binding does not match the result operation"
        }
    }
}

data class SendFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
    val attachmentDelivery: AttachmentDeliveryResult? = null,
) : SendResult {
    init {
        attachmentDelivery?.let { delivery ->
            require(delivery.operation == AttachmentOperation(fence.sessionId, operationToken)) {
                "failed attachment delivery operation does not match the result"
            }
            require(delivery.state != AttachmentDeliveryState.CONFIRMED) {
                "failed send cannot carry confirmed attachment delivery"
            }
        }
    }
}

sealed interface StopResult : HermesFeatureResult

data class StopSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val stopped: Boolean,
) : StopResult {
    override val error: HermesFeatureError? = null
}

data class StopFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
) : StopResult

/** Runtime adapter boundary. It contains no Android, WebView, credential, or transport API. */
interface HermesFeaturePort {
    fun readSession(intent: ReadSessionIntent): SessionReadResult
    fun selectModel(intent: SelectModelIntent): ModelSelectionResult
    fun setDefaultModel(intent: SetDefaultModelIntent): DefaultModelResult
    fun setThinkingLength(intent: SetThinkingLengthIntent): ThinkingLengthResult
    fun send(intent: SendMessageIntent): SendResult
    fun stop(intent: StopIntent): StopResult
}

enum class ApplyResult {
    APPLIED,
    UNSUPPORTED,
    STALE_SESSION,
    REJECTED,
}

/** Transport-free snapshot of one admitted native text turn crossing the repository seam. */
data class NativeTurnState(
    val fence: SessionFence,
    val operationToken: String,
    val streamOwner: String,
    val assistant: MessageState,
    val running: Boolean,
    val sessionStatus: SessionStatus,
    val failureCode: HermesErrorCode? = null,
) {
    init {
        require(operationToken.isNotBlank()) { "turn operationToken must not be blank" }
        require(streamOwner.isNotBlank()) { "turn streamOwner must not be blank" }
        require(assistant.role == MessageRole.ASSISTANT) { "turn assistant message must be assistant" }
        require(assistant.attachmentBindings.isEmpty()) { "text turn assistant cannot carry attachments" }
        require(running == (assistant.status == MessageStatus.PENDING || assistant.status == MessageStatus.STREAMING)) {
            "turn running must match the assistant status"
        }
        if (running) {
            require(sessionStatus == SessionStatus.RUNNING || sessionStatus == SessionStatus.STOPPING) {
                "running turn session status must be RUNNING or STOPPING"
            }
        } else {
            require(sessionStatus == SessionStatus.READY || sessionStatus == SessionStatus.ERROR) {
                "settled turn session status must be READY or ERROR"
            }
        }
    }
}

/** Opaque, live-session custody. Never copied into a UI snapshot. */
class ComposerAttachmentOwner(drafts: ComposerDraftSession? = ComposerDraftCustody.current()) {
    internal val coordinator = HermesComposerAttachmentCoordinator(drafts)
}

/** State holder boundary for a ViewModel or another presentation owner. */
interface HermesUiRepository {
    val state: HermesUiState
    /** Stable for this repository and generation only. */
    val attachmentOwner: ComposerAttachmentOwner

    /** Replaces the session and returns a new generation fence. */
    fun replaceSession(
        sessionId: String,
        title: String = "",
        profileId: String? = null,
    ): SessionFence

    /** Records an operation before its result arrives. */
    fun begin(intent: HermesFeatureIntent): Boolean

    /** Applies only a result belonging to the current session generation. */
    fun apply(result: HermesFeatureResult): ApplyResult
}

/** Optional, repository-bound preview. Call under the same monitor as all repository writers. */
interface ConditionalSessionRepository : HermesUiRepository {
    fun prepareCandidate(original: SessionFence, candidateId: String, token: String): CandidateRead?

    /**
     * Captures the exact repository state before a New/create dispatch. Unlike
     * [prepareCandidate], [original] may be null for a genuinely absent session.
     * The returned handle is the only authority allowed to adopt the first read.
     */
    fun prepareInitialAdmission(
        original: SessionFence?,
        candidateId: String,
        token: String,
    ): InitialAdmission?

    interface CandidateRead {
        val intent: ReadSessionIntent
        fun isCurrent(): Boolean
        fun commit(result: SessionReadSucceeded): Boolean
    }

    interface InitialAdmission {
        val intent: ReadSessionIntent
        fun isCurrent(): Boolean
        fun invalidate()
        fun commit(result: SessionReadSucceeded): Boolean
    }
}

/** Optional model-only lane. Capture the handle before dispatch, even for inline delivery.
 * A successful prepare opts this generation into history omission handling. On loss, expiry
 * of the caller's binding or a failed load, invalidate that exact handle, never a token.
 */
interface ModelInventoryRepository : HermesUiRepository {
    fun prepareInventory(intent: ReadSessionIntent, expected: ModelRef?): Refresh?

    interface Refresh {
        /** Pass only a loaded inventory. The returned selection may differ from the expected one. */
        fun commit(fence: SessionFence, operationToken: String, models: ModelInventoryState): Boolean
        fun invalidate()
    }
}

/**
 * Optional lane for projecting one admitted plain-text reply stream into the native chat
 * repository. A [Turn] handle is single-use, exact-send and stream-owner bound, and every
 * write rechecks ownership under the repository monitor. Detach and close are local only.
 */
interface NativeTurnRepository : HermesUiRepository {
    /** Reserves projection for the active plain-text send, or null when not admissible. */
    fun prepareTurn(intent: SendMessageIntent, streamOwner: String): Turn?

    interface Turn {
        val userMessageId: String
        val assistantMessageId: String

        fun isCurrent(): Boolean

        /** Projects a running snapshot without settling the send or clearing composer state. */
        fun project(snapshot: NativeTurnState): Boolean

        /** Settles this exact turn once from its terminal snapshot. */
        fun settle(snapshot: NativeTurnState): ApplyResult

        /** Detaches locally without changing repository state. */
        fun detach()
    }
}

/** In-memory repository for contract tests and for adapters during integration. */
class InMemoryHermesUiRepository(
    initialState: HermesUiState = HermesUiState(),
    private val drafts: ComposerDraftSession? = ComposerDraftCustody.current(),
) : ConditionalSessionRepository, ModelInventoryRepository, NativeTurnRepository {
    private enum class OperationKind { READ, MODEL, DEFAULT, THINKING, SEND, STOP }
    private data class OperationOwner(val token: String, val sequence: Long, val draftRevision: Long? = null)

    private var nextGeneration = initialState.session?.generation ?: -1L
    private var currentState = initialState
    private var nextOperationSequence = 0L
    private var lastAttachmentDispositionSequence = 0L
    private var lastPlainClearanceSequence = 0L
    private var activeOperations = emptyMap<OperationKind, OperationOwner>()
    private var lastOperationSequence = emptyMap<OperationKind, Long>()
    private var stopTargetOperationToken: String? = null
    private var refresh: ModelInventoryRepository.Refresh? = null
    private var initialAdmission: ConditionalSessionRepository.InitialAdmission? = null
    private var activeTurn: TurnHandle? = null
    // Null means legacy history semantics. Completion order is independent of operation begins:
    // neither a refresh nor a confirmation may take READ ownership or reorder unrelated errors.
    private var inventorySequence: Long? = null
    private val confirmedAt = mutableMapOf<OperationKind, Long>()

    @get:Synchronized
    override val state: HermesUiState
        get() = currentState

    @get:Synchronized
    override var attachmentOwner = ComposerAttachmentOwner(drafts)
        private set

    init {
        attachmentOwner.coordinator.rememberDisposition(initialState.composer)
    }

    private fun conflictsWithInventory(kind: OperationKind) = kind == OperationKind.SEND ||
        kind == OperationKind.MODEL || kind == OperationKind.DEFAULT || kind == OperationKind.THINKING

    private fun idleForInventory(): Boolean {
        val session = currentState.session ?: return false
        return currentState.connection.status == ConnectionStatus.CONNECTED &&
            session.status == SessionStatus.READY && !session.running &&
            !currentState.composer.isSending && currentState.composer.activeOperationToken == null &&
            activeOperations.keys.none(::conflictsWithInventory)
    }

    @Synchronized
    override fun prepareInventory(intent: ReadSessionIntent, expected: ModelRef?): ModelInventoryRepository.Refresh? {
        if (!isCurrent(intent.fence) || currentState.models.currentModel != expected || !idleForInventory()) return null
        if (inventorySequence == null) inventorySequence = 0L
        return object : ModelInventoryRepository.Refresh {
            override fun invalidate(): Unit = synchronized(this@InMemoryHermesUiRepository) {
                if (refresh === this) refresh = null
            }

            override fun commit(fence: SessionFence, operationToken: String, models: ModelInventoryState): Boolean {
                if (fence != intent.fence || operationToken != intent.operationToken ||
                    models.isLoading || models.error != null) return false
                // Snapshot caller collections outside the writer, then recheck exact ownership.
                val inventory = snapshotInventory(models) ?: return false
                return synchronized(this@InMemoryHermesUiRepository) {
                    if (refresh !== this || !isCurrent(fence) || currentState.models.currentModel != expected ||
                        !idleForInventory()) return false
                    refresh = null
                    inventorySequence = ++nextOperationSequence
                    currentState = currentState.copy(models = inventory)
                    true
                }
            }
        }.also { refresh = it }
    }

    private fun snapshotInventory(models: ModelInventoryState): ModelInventoryState? {
        // Match catalog bounds without assuming the selection must be an available option.
        fun bounded(ref: ModelRef) = ref.modelId.length <= 512 && (ref.providerId?.length ?: 0) <= 256
        if (models.availableModels.size > 4096 || models.currentModel?.let(::bounded) == false ||
            models.defaultModel?.let(::bounded) == false) return null
        val seen = HashSet<ModelRef>()
        val options = models.availableModels.map { option ->
            if (!bounded(option.ref) || option.displayName.length > 512 || !seen.add(option.ref)) return null
            option.copy(supportedThinkingLengths = NativeReasoningOptions.snapshotChoices(option.supportedThinkingLengths))
        }
        return models.copy(availableModels = Collections.unmodifiableList(options))
    }

    @Synchronized
    override fun prepareCandidate(
        original: SessionFence,
        candidateId: String,
        token: String,
    ): ConditionalSessionRepository.CandidateRead? {
        if (candidateId.length !in 1..1024 || candidateId.isBlank() || candidateId == original.sessionId ||
            token.isBlank() || nextGeneration == Long.MAX_VALUE) return null

        // History keys already contain this generation. Preview it without consuming it.
        val target = SessionFence(candidateId, nextGeneration + 1)
        val sendSequence = lastOperationSequence[OperationKind.SEND]
        return object : ConditionalSessionRepository.CandidateRead {
            override val intent = ReadSessionIntent(target, token)

            override fun isCurrent() = synchronized(this@InMemoryHermesUiRepository) {
                currentState.sessionFence == original && nextGeneration == target.generation - 1 &&
                    lastOperationSequence[OperationKind.SEND] == sendSequence &&
                    OperationKind.SEND !in activeOperations && !currentState.composer.isSending &&
                    currentState.composer.activeOperationToken == null
            }

            override fun commit(result: SessionReadSucceeded): Boolean = synchronized(this@InMemoryHermesUiRepository) {
                if (!isCurrent() || result.fence != target || result.operationToken != token ||
                    result.snapshot.session.fence != target) return@synchronized false
                val history = result.snapshot
                val ready = HermesUiState(
                    connection = currentState.connection,
                    session = history.session,
                    messages = history.messages,
                    models = history.models,
                    contextUsage = history.contextUsage,
                    workspace = history.workspace,
                    terminal = history.terminal,
                    composer = history.composer,
                )
                val custody = ComposerAttachmentOwner(drafts)
                custody.coordinator.rememberDisposition(ready.composer)
                nextGeneration = target.generation
                rotateSession(custody, clearDraft = true)
                currentState = ready
                true
            }
        }.takeIf { it.isCurrent() }
    }

    @Synchronized
    override fun prepareInitialAdmission(
        original: SessionFence?,
        candidateId: String,
        token: String,
    ): ConditionalSessionRepository.InitialAdmission? {
        if (candidateId.length !in 1..1024 || candidateId.isBlank() ||
            candidateId == original?.sessionId || token.isBlank() || nextGeneration == Long.MAX_VALUE ||
            currentState.sessionFence != original ||
            OperationKind.SEND in activeOperations || currentState.composer.isSending ||
            currentState.composer.activeOperationToken != null
        ) return null

        val originalGeneration = nextGeneration
        val sendSequence = lastOperationSequence[OperationKind.SEND]
        val owner = attachmentOwner
        val custodyRevision = owner.coordinator.custodyRevision
        val pendingDraft = if (original == null) drafts?.snapshot() else null
        val target = SessionFence(candidateId, originalGeneration + 1L)
        val handle = object : ConditionalSessionRepository.InitialAdmission {
            private var consumed = false

            override val intent = ReadSessionIntent(target, token)

            private fun proofIsCurrent(): Boolean =
                !consumed && initialAdmission === this && currentState.sessionFence == original &&
                    nextGeneration == originalGeneration &&
                    lastOperationSequence[OperationKind.SEND] == sendSequence &&
                    OperationKind.SEND !in activeOperations && !currentState.composer.isSending &&
                    currentState.composer.activeOperationToken == null &&
                    attachmentOwner === owner && owner.coordinator.custodyRevision == custodyRevision

            override fun isCurrent(): Boolean = synchronized(this@InMemoryHermesUiRepository) {
                proofIsCurrent()
            }

            override fun invalidate(): Unit = synchronized(this@InMemoryHermesUiRepository) {
                if (initialAdmission === this) initialAdmission = null
            }

            override fun commit(result: SessionReadSucceeded): Boolean = synchronized(this@InMemoryHermesUiRepository) {
                if (!proofIsCurrent() || result.fence != intent.fence ||
                    result.operationToken != intent.operationToken ||
                    result.snapshot.session.fence != intent.fence
                ) return@synchronized false
                val history = result.snapshot
                val ready = HermesUiState(
                    connection = currentState.connection,
                    session = history.session,
                    messages = history.messages,
                    models = history.models,
                    contextUsage = history.contextUsage,
                    workspace = history.workspace,
                    terminal = history.terminal,
                    composer = history.composer,
                )
                val custody = ComposerAttachmentOwner(drafts)
                // The list has no profile. Validate it against the exact history before
                // rotating either owner. New may inherit unbound text, not another chat's.
                if (pendingDraft != null && drafts?.snapshot() !== pendingDraft) return@synchronized false
                val origin = pendingDraft?.origin
                if (origin != null && origin.sessionId == candidateId &&
                    (origin.profileId != history.session.profileId || history.composer != ComposerState())
                ) return@synchronized false
                custody.coordinator.restoreDraft(pendingDraft?.takeIf { origin == null || origin.sessionId == candidateId })
                custody.coordinator.rememberDisposition(ready.composer)
                consumed = true
                if (initialAdmission === this) initialAdmission = null
                nextGeneration = intent.fence.generation
                rotateSession(custody, clearDraft = false)
                currentState = ready
                true
            }
        }
        // Replacing a checkpoint is itself serialized with all repository writers.
        initialAdmission?.invalidate()
        initialAdmission = handle
        return handle.takeIf { it.isCurrent() }
    }

    private fun rotateSession(custody: ComposerAttachmentOwner, clearDraft: Boolean) {
        initialAdmission = null
        activeTurn = null
        refresh = null
        inventorySequence = null
        confirmedAt.clear()
        attachmentOwner.coordinator.release(clearPersistedDraft = clearDraft)
        if (clearDraft) custody.coordinator.restoreDraft(null)
        attachmentOwner = custody
        nextOperationSequence = 0L
        lastAttachmentDispositionSequence = 0L
        lastPlainClearanceSequence = 0L
        activeOperations = emptyMap()
        lastOperationSequence = emptyMap()
        stopTargetOperationToken = null
    }

    @Synchronized
    override fun replaceSession(sessionId: String, title: String, profileId: String?): SessionFence {
        require(sessionId.isNotBlank()) { "sessionId must not be blank" }
        val fence = SessionFence(sessionId, ++nextGeneration)
        val models = if (inventorySequence == null) currentState.models else ModelInventoryState()
        rotateSession(ComposerAttachmentOwner(drafts), clearDraft = true)
        currentState = currentState.copy(
            models = models,
            session = SessionState(
                fence = fence,
                title = title,
                profileId = profileId,
                status = SessionStatus.LOADING,
            ),
            messages = emptyList(),
            contextUsage = ContextUsageState(),
            workspace = WorkspaceState(),
            terminal = TerminalState(),
            composer = ComposerState(),
            lastError = null,
        )
        return fence
    }

    @Synchronized
    override fun begin(intent: HermesFeatureIntent): Boolean {
        if (!isCurrent(intent.fence)) return false
        val kind = when (intent) {
            is ReadSessionIntent -> OperationKind.READ
            is SelectModelIntent -> OperationKind.MODEL
            is SetDefaultModelIntent -> OperationKind.DEFAULT
            is SetThinkingLengthIntent -> OperationKind.THINKING
            is SendMessageIntent -> OperationKind.SEND
            is StopIntent -> OperationKind.STOP
        }
        if (activeOperations[kind]?.token == intent.operationToken) return false
        if (intent is SendMessageIntent && attachmentOwner.coordinator.blocksReplay(currentState.composer,
                AttachmentOperation(intent.fence.sessionId, intent.operationToken))
        ) return false
        // A conflicting local pick masks retryOperation, but cannot release repository custody.
        if (intent is SendMessageIntent && intent.attachmentOperation == null && intent.attachmentSendRequest == null &&
            (attachmentOwner.coordinator.retryOperation(currentState.composer, intent.fence) != null ||
                (hasAttachmentCustody() && attachmentOwner.coordinator.operation != null))
        ) return false
        if (intent is StopIntent) {
            val currentSend = currentState.composer.activeOperationToken
            if (intent.targetOperationToken != null && intent.targetOperationToken != currentSend) return false
            stopTargetOperationToken = intent.targetOperationToken ?: currentSend
        }
        // Capture at begin, not stream attachment: edits can occur during the start request too.
        val draftRevision = if (intent is SendMessageIntent) {
            attachmentOwner.coordinator.markSendAdmission()
            attachmentOwner.coordinator.custodyRevision
        } else null
        val owner = OperationOwner(intent.operationToken, ++nextOperationSequence, draftRevision)
        activeOperations += kind to owner
        lastOperationSequence += kind to owner.sequence
        if (conflictsWithInventory(kind)) refresh = null
        if (intent is SendMessageIntent) {
            initialAdmission = null
            activeTurn = null
            val replacesAttachmentState = intent.attachmentOperation != null ||
                intent.attachmentSendRequest != null
            currentState = currentState.copy(
                composer = currentState.composer.withAttachmentDraft(intent.attachmentSendRequest?.draft).copy(
                    isSending = true,
                    activeOperationToken = intent.operationToken,
                    attachmentOperation = if (replacesAttachmentState) {
                        intent.attachmentOperation
                    } else {
                        currentState.composer.attachmentOperation
                    },
                    attachmentOperations = if (replacesAttachmentState) {
                        intent.attachmentSendRequest?.prepared?.map { prepared ->
                            AttachmentOperationBinding(
                                sessionId = intent.fence.sessionId,
                                operationToken = intent.operationToken,
                                attachmentId = prepared.envelope.identity.attachmentId,
                            )
                        } ?: emptyList()
                    } else {
                        currentState.composer.attachmentOperations
                    },
                    error = null,
                ),
                lastError = null,
            )
        }
        return true
    }

    @Synchronized
    override fun apply(result: HermesFeatureResult): ApplyResult {
        if (!isCurrent(result.fence)) return ApplyResult.STALE_SESSION
        if (!owns(result)) {
            return ApplyResult.REJECTED
        }
        if (result is SendSucceeded &&
            (!isSafeAttachmentSendSuccess(result) ||
                (result.message.attachmentBindings.isEmpty() && hasAttachmentCustody()))
        ) {
            return ApplyResult.REJECTED
        }

        // A read admitted during SEND can outlive its owner. Fence only the composer,
        // using completion order because released retries reuse the operation token.
        if (result is SendResult && hasAttachmentCustody()) {
            lastAttachmentDispositionSequence = ++nextOperationSequence
        } else if (result is SendSucceeded && result.message.attachmentBindings.isEmpty()) {
            // Only a read admitted after plain clearance can supply the next draft.
            lastPlainClearanceSequence = ++nextOperationSequence
        }
        currentState = when (result) {
            is SessionReadSucceeded -> mergeSessionRead(result.snapshot, activeOperations[OperationKind.READ]!!.sequence)
            is SessionReadFailed -> if (hasNewerOperation(activeOperations[OperationKind.READ]!!.sequence)) {
                currentState
            } else {
                currentState.copy(lastError = result.error)
            }
            is ModelSelectionSucceeded -> currentState.copy(
                models = currentState.models.copy(currentModel = result.model),
                lastError = null,
            )
            is ModelSelectionFailed -> currentState.copy(lastError = result.error)
            is DefaultModelSucceeded -> currentState.copy(
                models = currentState.models.copy(defaultModel = result.readBackModel),
                lastError = null,
            )
            is DefaultModelFailed -> currentState.copy(lastError = result.error)
            is ThinkingLengthSucceeded -> currentState.copy(
                models = currentState.models.copy(thinkingLength = result.thinkingLength),
                lastError = null,
            )
            is ThinkingLengthFailed -> currentState.copy(lastError = result.error)
            is SendSucceeded -> {
                val clearPreparedAttachments = result.message.attachmentBindings.isEmpty() ||
                    (result.attachmentDelivery?.draftRetention == AttachmentDraftRetention.CLEARED &&
                        confirmedAttachmentDeliveryMatches(
                        result.message,
                        result.attachmentDelivery,
                        result.fence,
                        result.operationToken,
                        ))
                val retainUnconfirmedAttachmentState = result.message.attachmentBindings.isEmpty() &&
                    (currentState.composer.attachmentOperation != null ||
                        currentState.composer.attachmentOperations.isNotEmpty())
                val retainMismatchedAttachmentState = result.message.attachmentBindings.isNotEmpty() &&
                    (currentState.composer.attachmentOperation != null ||
                        currentState.composer.attachmentOperations.isNotEmpty()) &&
                    !confirmedAttachmentDeliveryMatchesRetainedAttachmentState(
                        currentState.composer,
                        result.message,
                    )
                val shouldClearPreparedAttachments = clearPreparedAttachments &&
                    !retainUnconfirmedAttachmentState &&
                    !retainMismatchedAttachmentState
                val delivered = currentState.composer.afterAttachmentSend(result, shouldClearPreparedAttachments)
                if (shouldClearPreparedAttachments && currentState.composer.attachments.isNotEmpty() &&
                    delivered.attachments.isEmpty()
                ) attachmentOwner.coordinator.recordClearance(result)
                currentState.copy(
                    messages = upsertMessage(currentState.messages, result.message),
                    session = currentState.session?.copy(
                        status = SessionStatus.READY,
                        running = false,
                    ),
                    composer = delivered.copy(
                        draftText = if (result.message.attachmentBindings.isEmpty()) "" else delivered.draftText,
                        isSending = false,
                        activeOperationToken = null,
                        attachmentOperation = if (shouldClearPreparedAttachments) {
                            null
                        } else {
                            currentState.composer.attachmentOperation
                        },
                        attachmentOperations = if (shouldClearPreparedAttachments) {
                            emptyList()
                        } else {
                            currentState.composer.attachmentOperations
                        },
                        error = null,
                    ),
                    lastError = null,
                )
            }
            is SendFailed -> currentState.copy(
                composer = currentState.composer.afterAttachmentSend(result).copy(
                    isSending = false,
                    activeOperationToken = null,
                    attachmentOperation = currentState.composer.attachmentOperation,
                    attachmentOperations = currentState.composer.attachmentOperations,
                    error = result.error.message,
                ),
                lastError = result.error,
            )
            is StopSucceeded -> currentState.copy(
                session = currentState.session?.let { session ->
                    session.copy(
                        status = if (result.stopped) SessionStatus.READY else session.status,
                        running = if (result.stopped) false else session.running,
                    )
                },
                composer = currentState.composer.copy(
                    isSending = if (result.stopped) false else currentState.composer.isSending,
                    activeOperationToken = if (result.stopped) null else currentState.composer.activeOperationToken,
                    attachmentOperation = if (result.stopped) null else currentState.composer.attachmentOperation,
                    attachmentOperations = currentState.composer.attachmentOperations,
                ),
                messages = if (result.stopped) currentState.messages.map { message ->
                    if (message.status == MessageStatus.PENDING ||
                        message.status == MessageStatus.STREAMING
                    ) {
                        message.copy(status = MessageStatus.STOPPED)
                    } else {
                        message
                    }
                } else currentState.messages,
                lastError = if (result.stopped) null else currentState.lastError,
            )
            is StopFailed -> currentState.copy(lastError = result.error)
        }
        if (result is ModelSelectionSucceeded || result is DefaultModelSucceeded || result is ThinkingLengthSucceeded) {
            confirmedAt[resultKind(result)] = ++nextOperationSequence
        }
        if (result is SessionReadSucceeded && !idleForInventory()) refresh = null
        if (result is SessionReadSucceeded || result is SendResult) {
            attachmentOwner.coordinator.rememberDisposition(currentState.composer)
        }
        if (result is StopSucceeded && result.stopped) {
            stopTargetOperationToken?.let { target ->
                if (activeOperations[OperationKind.SEND]?.token == target) {
                    activeOperations -= OperationKind.SEND
                }
            }
            activeTurn = null
        }
        activeOperations -= resultKind(result)
        if (result is StopResult) stopTargetOperationToken = null
        if (result is SendResult) {
            if (stopTargetOperationToken == result.operationToken) {
                // Retire an unresolved STOP aimed at this settled send; a later same-token
                // retry must not inherit its result.
                stopTargetOperationToken = null
                activeOperations -= OperationKind.STOP
            }
            activeTurn = null
        }
        val providerUnsupportedResult = result is ThinkingLengthFailed &&
            result.error.code == HermesErrorCode.UNSUPPORTED
        return if (providerUnsupportedResult) ApplyResult.UNSUPPORTED else ApplyResult.APPLIED
    }

    private fun owns(result: HermesFeatureResult): Boolean {
        if (activeOperations[resultKind(result)]?.token != result.operationToken) return false
        if (result is SendResult && !matchesActiveSend(result.operationToken)) return false
        return result !is StopResult || (
            stopTargetOperationToken != null &&
                stopTargetOperationToken == currentState.composer.activeOperationToken
            )
    }

    private fun resultKind(result: HermesFeatureResult): OperationKind = when (result) {
        is SessionReadResult -> OperationKind.READ
        is ModelSelectionResult -> OperationKind.MODEL
        is DefaultModelResult -> OperationKind.DEFAULT
        is ThinkingLengthResult -> OperationKind.THINKING
        is SendResult -> OperationKind.SEND
        is StopResult -> OperationKind.STOP
    }

    private fun historyModels(incoming: ModelInventoryState, readSequence: Long): ModelInventoryState {
        val installed = currentState.models
        val published = inventorySequence
        // History has no presence bit. In a bound generation only the refresh lane can
        // explicitly clear to the all-default value; ordinary message reads omit models.
        if (published != null && (published > readSequence || incoming == ModelInventoryState())) return installed
        fun retain(kind: OperationKind) = (lastOperationSequence[kind] ?: -1L) > readSequence ||
            (published != null && (kind in activeOperations || (confirmedAt[kind] ?: -1L) > readSequence))
        val merged = incoming.copy(
            currentModel = if (retain(OperationKind.MODEL)) installed.currentModel else incoming.currentModel,
            defaultModel = if (retain(OperationKind.DEFAULT)) installed.defaultModel else incoming.defaultModel,
            thinkingLength = if (retain(OperationKind.THINKING)) installed.thinkingLength else incoming.thinkingLength,
        )
        // Retire on the transition itself: an A -> B -> A history sequence must not revive A.
        if (refresh != null && merged != installed) refresh = null
        return merged
    }

    private fun mergeSessionRead(snapshot: SessionReadSnapshot, readSequence: Long): HermesUiState {
        fun newer(kind: OperationKind) = (lastOperationSequence[kind] ?: -1L) > readSequence
        val newerConversation = newer(OperationKind.SEND) || newer(OperationKind.STOP)
        // A read can start after admission but before the send records its disposition.
        val activeAttachmentSend = activeOperations[OperationKind.SEND]?.let { send ->
            matchesActiveSend(send.token) && hasAttachmentCustody()
        } == true
        val currentSession = currentState.session
        // A text-only read may echo any earlier edit. It cannot clear an owned batch.
        val current = currentState.composer
        val incoming = snapshot.composer
        val omittedAttachmentDraft = hasAttachmentCustody() && current.attachments.isNotEmpty() &&
            incoming.attachments.isEmpty() && incoming.attachmentOperations.isEmpty() && incoming.attachmentOperation == null
        return currentState.copy(
            connection = currentState.connection,
            session = snapshot.session.copy(
                status = if (newerConversation) currentSession?.status ?: snapshot.session.status else snapshot.session.status,
                running = if (newerConversation) currentSession?.running ?: snapshot.session.running else snapshot.session.running,
            ),
            messages = if (newerConversation) currentState.messages else snapshot.messages,
            models = historyModels(snapshot.models, readSequence),
            contextUsage = snapshot.contextUsage,
            workspace = snapshot.workspace,
            terminal = snapshot.terminal,
            // A stale failed batch cannot replace a later draft, including an in-flight plain send.
            composer = if (activeAttachmentSend || newerConversation || attachmentOwner.coordinator.isClearedFailure(snapshot.composer) ||
                attachmentOwner.coordinator.rejectsRestoration(incoming) ||
                lastAttachmentDispositionSequence > readSequence || lastPlainClearanceSequence > readSequence
            ) {
                current
            } else if (omittedAttachmentDraft) {
                // Refresh send availability without replacing the submitted text or ordered bindings.
                current.copy(isSending = incoming.isSending, activeOperationToken = incoming.activeOperationToken)
            } else incoming,
            lastError = if (newerConversation || newer(OperationKind.MODEL) || newer(OperationKind.DEFAULT) || newer(OperationKind.THINKING)) currentState.lastError else null,
        )
    }

    private fun hasNewerOperation(readSequence: Long): Boolean =
        lastOperationSequence.any { (kind, sequence) -> kind != OperationKind.READ && sequence > readSequence }

    private fun isCurrent(fence: SessionFence): Boolean = currentState.session?.fence == fence

    private fun matchesActiveSend(operationToken: String): Boolean {
        val active = currentState.composer.activeOperationToken
        return active != null && active == operationToken
    }

    private fun hasAttachmentCustody(): Boolean =
        currentState.composer.attachmentOperation != null ||
            currentState.composer.attachmentOperations.isNotEmpty()

    private fun upsertMessage(messages: List<MessageState>, message: MessageState): List<MessageState> =
        if (messages.any { it.id == message.id }) {
            messages.map { existing -> if (existing.id == message.id) message else existing }
        } else messages + message

    @Synchronized
    override fun prepareTurn(intent: SendMessageIntent, streamOwner: String): NativeTurnRepository.Turn? {
        if (activeTurn != null || !isCurrent(intent.fence)) return null
        if (intent.attachmentOperation != null || intent.attachmentSendRequest != null) return null
        if (streamOwner.length !in 1..1024 || streamOwner != streamOwner.trim() ||
            streamOwner.any { it.isISOControl() }
        ) return null
        if (activeOperations[OperationKind.SEND]?.token != intent.operationToken) return null
        if (!matchesActiveSend(intent.operationToken)) return null
        if (hasAttachmentCustody() || currentState.composer.attachments.isNotEmpty()) return null
        val userMessageId = "turn-user-$streamOwner"
        val assistantMessageId = "turn-assistant-$streamOwner"
        if (currentState.messages.any { it.id == userMessageId || it.id == assistantMessageId }) return null
        return TurnHandle(intent, streamOwner, userMessageId, assistantMessageId).also { activeTurn = it }
    }

    private fun turnSendCurrent(handle: TurnHandle): Boolean =
        activeTurn === handle &&
            isCurrent(handle.intent.fence) &&
            activeOperations[OperationKind.SEND]?.token == handle.intent.operationToken &&
            matchesActiveSend(handle.intent.operationToken) &&
            !hasAttachmentCustody() &&
            currentState.composer.attachments.isEmpty()

    private fun turnMatches(handle: TurnHandle, snapshot: NativeTurnState): Boolean =
        snapshot.fence == handle.intent.fence &&
            snapshot.operationToken == handle.intent.operationToken &&
            snapshot.streamOwner == handle.streamOwner &&
            snapshot.assistant.id == handle.assistantMessageId

    private fun projectTurn(handle: TurnHandle, snapshot: NativeTurnState): Boolean {
        if (!turnSendCurrent(handle)) {
            if (activeTurn === handle) activeTurn = null
            return false
        }
        if (!turnMatches(handle, snapshot) || !snapshot.running) {
            if (activeTurn === handle) activeTurn = null
            return false
        }
        val current = currentState
        val session = current.session
        if (session == null || session.fence != handle.intent.fence) {
            activeTurn = null
            return false
        }
        val messages = current.messages
        if (!handle.projected) {
            if (messages.any { it.id == handle.userMessageId || it.id == handle.assistantMessageId }) {
                activeTurn = null
                return false
            }
            val user = MessageState(handle.userMessageId, MessageRole.USER, handle.intent.text, MessageStatus.COMPLETE)
            currentState = current.copy(
                messages = messages + user + snapshot.assistant,
                session = session.copy(status = snapshot.sessionStatus, running = snapshot.running),
            )
            handle.projected = true
            return true
        }
        if (messages.count { it.id == handle.userMessageId } != 1 ||
            messages.count { it.id == handle.assistantMessageId } != 1
        ) {
            activeTurn = null
            return false
        }
        val user = messages.first { it.id == handle.userMessageId }
        val assistant = messages.first { it.id == handle.assistantMessageId }
        if (user.role != MessageRole.USER || assistant.role != MessageRole.ASSISTANT ||
            user.text != handle.intent.text
        ) {
            activeTurn = null
            return false
        }
        currentState = current.copy(
            messages = messages.map { if (it.id == handle.assistantMessageId) snapshot.assistant else it },
            session = session.copy(status = snapshot.sessionStatus, running = snapshot.running),
        )
        return true
    }

    private fun settleTurn(handle: TurnHandle, snapshot: NativeTurnState): ApplyResult {
        if (activeTurn !== handle) return ApplyResult.REJECTED
        if (!turnSendCurrent(handle) || !turnMatches(handle, snapshot)) {
            if (activeTurn === handle) activeTurn = null
            return ApplyResult.REJECTED
        }
        if (snapshot.running || !handle.projected) {
            if (activeTurn === handle) activeTurn = null
            return ApplyResult.REJECTED
        }
        val messages = currentState.messages
        if (messages.count { it.id == handle.userMessageId } != 1 ||
            messages.count { it.id == handle.assistantMessageId } != 1
        ) {
            activeTurn = null
            return ApplyResult.REJECTED
        }
        return when (snapshot.assistant.status) {
            MessageStatus.COMPLETE -> {
                val success = SendSucceeded(handle.intent.fence, handle.intent.operationToken, snapshot.assistant)
                val revision = activeOperations[OperationKind.SEND]?.draftRevision
                val result = apply(success)
                val coordinator = attachmentOwner.coordinator
                if (result == ApplyResult.APPLIED && revision == coordinator.custodyRevision &&
                    coordinator.editedText == handle.intent.text &&
                    coordinator.operation == null
                ) coordinator.finish(success, true)
                if (result != ApplyResult.APPLIED) activeTurn = null
                result
            }
            MessageStatus.FAILED, MessageStatus.STOPPED -> {
                val error = when {
                    snapshot.assistant.status == MessageStatus.STOPPED ->
                        HermesFeatureError(HermesErrorCode.FAILED, "Reply interrupted")
                    snapshot.failureCode == HermesErrorCode.PROVIDER_AUTHENTICATION -> HermesFeatureError(
                        HermesErrorCode.PROVIDER_AUTHENTICATION,
                        "Provider authentication failed. Check your provider settings and selected model.",
                    )
                    else -> HermesFeatureError(HermesErrorCode.FAILED, "Reply failed")
                }
                val result = apply(
                    SendFailed(handle.intent.fence, handle.intent.operationToken, error),
                )
                if (result != ApplyResult.APPLIED) {
                    activeTurn = null
                    return result
                }
                val updated = currentState
                val stillProjected = updated.messages.count { it.id == handle.assistantMessageId } == 1
                currentState = updated.copy(
                    messages = if (stillProjected) updated.messages.map {
                        if (it.id == handle.assistantMessageId) snapshot.assistant else it
                    } else updated.messages,
                    session = updated.session?.let { session ->
                        if (session.fence == handle.intent.fence) {
                            session.copy(status = snapshot.sessionStatus, running = false)
                        } else session
                    },
                )
                ApplyResult.APPLIED
            }
            else -> {
                activeTurn = null
                ApplyResult.REJECTED
            }
        }
    }

    private inner class TurnHandle(
        val intent: SendMessageIntent,
        val streamOwner: String,
        override val userMessageId: String,
        override val assistantMessageId: String,
    ) : NativeTurnRepository.Turn {
        var projected = false

        override fun isCurrent(): Boolean = synchronized(this@InMemoryHermesUiRepository) {
            turnSendCurrent(this)
        }

        override fun project(snapshot: NativeTurnState): Boolean =
            synchronized(this@InMemoryHermesUiRepository) { projectTurn(this, snapshot) }

        override fun settle(snapshot: NativeTurnState): ApplyResult =
            synchronized(this@InMemoryHermesUiRepository) { settleTurn(this, snapshot) }

        override fun detach() {
            synchronized(this@InMemoryHermesUiRepository) {
                if (activeTurn === this) activeTurn = null
            }
        }
    }

}

private fun confirmedAttachmentDeliveryMatches(
    message: MessageState,
    delivery: AttachmentDeliveryResult?,
    fence: SessionFence,
    operationToken: String,
): Boolean {
    if (message.attachmentBindings.isEmpty() || delivery == null) return false
    if (delivery.state != AttachmentDeliveryState.CONFIRMED) return false
    if (delivery.operation != AttachmentOperation(fence.sessionId, operationToken)) return false
    if (delivery.identities.size != message.attachmentBindings.size ||
        delivery.uploadReceipts.size != delivery.identities.size
    ) return false
    if (delivery.identities.map { it.key }.distinct().size != delivery.identities.size ||
        delivery.uploadReceipts.map { it.identity.key }.distinct().size != delivery.uploadReceipts.size
    ) return false
    if (message.attachmentBindings.any { binding ->
            binding.attachmentId.isNullOrBlank() || binding.remoteReference.isNullOrBlank()
        }
    ) return false
    if (message.attachmentBindings.map { it.attachmentId }.distinct().size != message.attachmentBindings.size) {
        return false
    }
    val receiptByIdentity = delivery.uploadReceipts.associateBy { it.identity.key }
    return message.attachmentBindings.all { binding ->
        val identity = delivery.identities.firstOrNull {
            it.operation == delivery.operation && it.attachmentId == binding.attachmentId
        }
        val receipt = identity?.let { receiptByIdentity[it.key] }
        identity != null && receipt != null && receipt.identity == identity &&
            receipt.remoteReference == binding.remoteReference
    }
}

private fun confirmedAttachmentDeliveryMatchesRetainedAttachmentState(
    composer: ComposerState,
    message: MessageState,
): Boolean {
    val retainedBindings = composer.attachmentOperations.ifEmpty {
        composer.attachmentOperation?.let(::listOf).orEmpty()
    }
    if (retainedBindings.isEmpty() || message.attachmentBindings.isEmpty()) return false

    val retainedKeys = retainedBindings.mapNotNull { binding ->
        binding.attachmentId?.takeIf { it.isNotBlank() }?.let { attachmentId ->
            AttachmentIdentityKey(binding.sessionId, binding.operationToken, attachmentId)
        }
    }
    val messageKeys = message.attachmentBindings.mapNotNull { binding ->
        binding.attachmentId?.takeIf { it.isNotBlank() }?.let { attachmentId ->
            AttachmentIdentityKey(binding.sessionId, binding.operationToken, attachmentId)
        }
    }
    return retainedKeys.size == retainedBindings.size &&
        messageKeys.size == message.attachmentBindings.size &&
        retainedKeys.distinct().size == retainedKeys.size &&
        messageKeys.distinct().size == messageKeys.size &&
        retainedKeys.toSet() == messageKeys.toSet()
}

private fun isSafeAttachmentSendSuccess(result: SendSucceeded): Boolean =
    if (result.message.attachmentBindings.isEmpty()) {
        result.attachmentDelivery == null
    } else {
        confirmedAttachmentDeliveryMatches(
            result.message,
            result.attachmentDelivery,
            result.fence,
            result.operationToken,
        )
    }
