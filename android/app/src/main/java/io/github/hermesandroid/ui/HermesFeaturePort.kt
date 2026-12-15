package io.github.hermesandroid.ui

import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDeliveryState
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentIdentityKey
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.AttachmentSendRequest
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

sealed interface StopResult : HermesFeatureResult {
    /** The exact STOP request that produced this result, when the adapter can retain it. */
    val stopIntent: StopIntent?
}

data class StopSucceeded(
    override val fence: SessionFence,
    override val operationToken: String,
    val stopped: Boolean,
    /** The exact STOP request that produced this result, when the adapter can retain it. */
    override val stopIntent: StopIntent? = null,
) : StopResult {
    override val error: HermesFeatureError? = null

    init {
        stopIntent?.let { request ->
            require(request.fence == fence && request.operationToken == operationToken) {
                "stop result request does not match the result operation"
            }
        }
    }
}

data class StopFailed(
    override val fence: SessionFence,
    override val operationToken: String,
    override val error: HermesFeatureError,
    /** The exact STOP request that produced this result, when the adapter can retain it. */
    override val stopIntent: StopIntent? = null,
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

/** Opaque, live-session custody. Never copied into a UI snapshot. */
class ComposerAttachmentOwner {
    internal val coordinator = HermesComposerAttachmentCoordinator()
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

    interface CandidateRead {
        val intent: ReadSessionIntent
        fun isCurrent(): Boolean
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

/** In-memory repository for contract tests and for adapters during integration. */
class InMemoryHermesUiRepository(
    initialState: HermesUiState = HermesUiState(),
) : ConditionalSessionRepository, ModelInventoryRepository {
    private enum class OperationKind { READ, MODEL, DEFAULT, THINKING, SEND, STOP }
    private data class OperationOwner(
        val token: String,
        val sequence: Long,
        val request: HermesFeatureIntent?,
        // Local detach ends observation, not the claim on this particular SEND.
        val projectionClaimed: Boolean = false,
        // A token reused while an earlier STOP is unresolved needs exact request identity.
        val requiresExactStopIntent: Boolean = false,
    )

    internal class TurnSlot(
        val intent: SendMessageIntent,
        val owner: NativeTurnOwner,
        val userId: String,
        val assistantId: String,
        val enqueueClose: () -> Unit,
    )

    private var projected: TurnSlot? = null

    private var nextGeneration = initialState.session?.generation ?: -1L
    private var currentState = initialState
    private var nextOperationSequence = 0L
    private var lastAttachmentDispositionSequence = 0L
    private var lastPlainClearanceSequence = 0L
    private var activeOperations = emptyMap<OperationKind, OperationOwner>()
    private var lastOperationSequence = emptyMap<OperationKind, Long>()
    private var stopTargetOperationToken: String? = null
    private var refresh: ModelInventoryRepository.Refresh? = null
    // Null means legacy history semantics. Completion order is independent of operation begins:
    // neither a refresh nor a confirmation may take READ ownership or reorder unrelated errors.
    private var inventorySequence: Long? = null
    private val confirmedAt = mutableMapOf<OperationKind, Long>()

    // Removing a STOP owner does not recall its in-flight result. Keep unresolved tokens
    // until generic settlement or a new session fence. Share capacity across all tokens;
    // only reuse of an unresolved token requires the exact projected request.
    private val unresolvedStops = mutableSetOf<String>()
    private var genericStopAllowed = false

    private companion object {
        const val MAX_UNRESOLVED_STOPS = 8192
    }

    @get:Synchronized
    override val state: HermesUiState
        get() = currentState

    @get:Synchronized
    override var attachmentOwner = ComposerAttachmentOwner()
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
                val custody = ComposerAttachmentOwner()
                custody.coordinator.rememberDisposition(ready.composer)
                nextGeneration = target.generation
                rotateSession(custody)
                currentState = ready
                true
            }
        }.takeIf { it.isCurrent() }
    }

    private fun rotateSession(custody: ComposerAttachmentOwner) {
        refresh = null
        inventorySequence = null
        confirmedAt.clear()
        projected?.enqueueClose?.invoke()
        projected = null
        attachmentOwner.coordinator.release()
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
        rotateSession(ComposerAttachmentOwner())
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
        var requiresExactStopIntent = false
        if (intent is StopIntent) {
            val currentSend = currentState.composer.activeOperationToken
            if (intent.targetOperationToken != null && intent.targetOperationToken != currentSend) return false
            // Session rotation clears the sequence map. Reset lazily on the first admitted STOP.
            if (OperationKind.STOP !in lastOperationSequence) unresolvedStops.clear()
            // Do not displace the current owner or forget an outstanding request to make room.
            if (unresolvedStops.size >= MAX_UNRESOLVED_STOPS && intent.operationToken !in unresolvedStops) {
                return false
            }
            requiresExactStopIntent = intent.operationToken in unresolvedStops
            genericStopAllowed = unresolvedStops.add(intent.operationToken)
            stopTargetOperationToken = intent.targetOperationToken ?: currentSend
        }
        // No earlier STOP can belong to this newly admitted send, even when a failed
        // send already released its owner and the retry reuses its token.
        if (intent is SendMessageIntent) {
            activeOperations -= OperationKind.STOP
            stopTargetOperationToken = null
        }
        // Keep exact request identity only for plain sends and stops, never prepared files.
        val request = when {
            intent is StopIntent -> intent
            intent is SendMessageIntent && intent.attachmentOperation == null && intent.attachmentSendRequest == null -> intent
            else -> null
        }
        val owner = OperationOwner(
            token = intent.operationToken,
            sequence = ++nextOperationSequence,
            request = request,
            requiresExactStopIntent = requiresExactStopIntent,
        )
        activeOperations += kind to owner
        lastOperationSequence += kind to owner.sequence
        if (conflictsWithInventory(kind)) refresh = null
        if (intent is SendMessageIntent) {
            projected?.let { previous ->
                previous.enqueueClose()
                projected = null
            }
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
        // Generic results carry reusable tokens, not the exact requests owned by the projection.
        if (projected != null && (result is SendResult || result is StopResult)) {
            return ApplyResult.REJECTED
        }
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
                    messages = currentState.messages + result.message,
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
                    if (message.status == MessageStatus.STREAMING) {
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
        }
        activeOperations -= resultKind(result)
        if (result is StopResult) {
            unresolvedStops.remove(result.operationToken)
            stopTargetOperationToken = null
        }
        val providerUnsupportedResult = result is ThinkingLengthFailed &&
            result.error.code == HermesErrorCode.UNSUPPORTED
        return if (providerUnsupportedResult) ApplyResult.UNSUPPORTED else ApplyResult.APPLIED
    }

    /** Called on the shared repository monitor. One claim per begin, even after local detach. */
    internal fun projectTurn(
        slot: TurnSlot,
        turn: NativeTurn,
        ownsDraft: Boolean,
        stop: StopIntent? = null,
        claim: Boolean = false,
    ): Boolean {
        val send = activeOperations[OperationKind.SEND] ?: return false
        val intent = slot.intent
        val session = currentState.session ?: return false
        val composer = currentState.composer
        if (turn.owner != slot.owner || turn.owner.fence != session.fence || intent.fence != session.fence ||
            turn.owner.operationToken != send.token || intent.operationToken != send.token ||
            !composer.isSending || !matchesActiveSend(send.token) || hasAttachmentCustody() ||
            composer.attachments.isNotEmpty() || turn.assistant.id != slot.assistantId
        ) return false
        if (stop != null && (activeOperations[OperationKind.STOP]?.request !== stop ||
                stopTargetOperationToken != send.token ||
                (stop.targetOperationToken != null && stop.targetOperationToken != send.token))) return false

        val history = currentState.messages
        val first = projected == null
        if (first != claim) return false
        val messages = if (first) {
            if (send.request !== intent || !turn.running || stop != null ||
                attachmentOwner.coordinator.operation != null ||
                history.any { it.id == slot.userId || it.id == slot.assistantId }
            ) return false
            activeOperations += OperationKind.SEND to send.copy(request = null, projectionClaimed = true)
            projected = slot
            history + MessageState(slot.userId, MessageRole.USER, intent.text) + turn.assistant
        } else {
            if (projected !== slot || history.lastOrNull()?.id != slot.assistantId) return false
            history.dropLast(1) + turn.assistant
        }
        val complete = turn.assistant.status == MessageStatus.COMPLETE
        val failed = turn.assistant.status == MessageStatus.FAILED
        val draft = when {
            !ownsDraft || attachmentOwner.coordinator.operation != null -> composer.draftText
            first -> intent.text
            complete && composer.draftText == intent.text -> ""
            else -> composer.draftText
        }
        currentState = currentState.copy(
            messages = messages,
            session = session.copy(status = turn.sessionStatus, running = turn.running),
            composer = composer.copy(
                draftText = draft,
                isSending = turn.running,
                activeOperationToken = send.token.takeIf { turn.running },
                error = if (failed) "Reply stream failed." else composer.error,
            ),
        )
        if (!turn.running) {
            detachTurn(slot)
            activeOperations -= OperationKind.SEND
        }
        return true
    }

    internal fun detachTurn(slot: TurnSlot) {
        if (projected !== slot) return
        projected = null
        if (stopTargetOperationToken == slot.owner.operationToken) {
            activeOperations -= OperationKind.STOP
            stopTargetOperationToken = null
        }
        // Fence overlapping reads on both local close and terminal delivery. Only a
        // terminal turn retires SEND; a later explicit read can reconcile local close.
        val boundary = ++nextOperationSequence
        lastOperationSequence += OperationKind.SEND to boundary
    }

    private fun owns(result: HermesFeatureResult): Boolean {
        val owner = activeOperations[resultKind(result)] ?: return false
        if (owner.token != result.operationToken) return false
        if (result is StopResult && !genericStopAllowed && result.stopIntent == null) return false
        // A fresh STOP can still target a claimed SEND after its reader detaches.
        if (result is StopResult) {
            val send = activeOperations[OperationKind.SEND]
            if (send?.projectionClaimed == true &&
                (send.token == stopTargetOperationToken ||
                    (stopTargetOperationToken == null && currentState.session?.running == true))
            ) return false
            val request = owner.request as? StopIntent
            if (owner.requiresExactStopIntent && result.stopIntent !== request) return false
            if (result.stopIntent != null && result.stopIntent !== request) return false
        }
        if (result is SendResult && (owner.projectionClaimed || !matchesActiveSend(result.operationToken))) return false
        return result !is StopResult || stopTargetOperationToken == currentState.composer.activeOperationToken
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
        val newerConversation = projected != null || newer(OperationKind.SEND) || newer(OperationKind.STOP)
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
            } else {
                reconcileDetachedSend(snapshot, readSequence)
                incoming
            },
            lastError = if (newerConversation || newer(OperationKind.MODEL) || newer(OperationKind.DEFAULT) || newer(OperationKind.THINKING)) currentState.lastError else null,
        )
    }

    // Only reached when a fresh history read replaces the composer, not on a protected fallback.
    private fun reconcileDetachedSend(snapshot: SessionReadSnapshot, readSequence: Long) {
        val send = activeOperations[OperationKind.SEND] ?: return
        if (!send.projectionClaimed || send.sequence >= readSequence) return
        val target = snapshot.composer.activeOperationToken
        if (target == send.token) return
        // Native history can report a running turn without identifying its operation.
        if (target == null && (snapshot.composer.isSending || snapshot.session.running ||
                snapshot.session.status == SessionStatus.RUNNING || snapshot.session.status == SessionStatus.STOPPING)
        ) return
        activeOperations -= OperationKind.SEND
        if (stopTargetOperationToken == send.token) {
            activeOperations -= OperationKind.STOP
            stopTargetOperationToken = null
        }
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