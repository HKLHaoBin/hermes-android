package io.github.hermesandroid

import android.os.Looper
import androidx.annotation.WorkerThread
import io.github.hermesandroid.NativeModelExchange.Operation
import io.github.hermesandroid.NativeModelExchange.Result as Wire
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.DefaultModelFailed
import io.github.hermesandroid.ui.DefaultModelResult
import io.github.hermesandroid.ui.DefaultModelSucceeded
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ModelSelectionFailed
import io.github.hermesandroid.ui.ModelSelectionResult
import io.github.hermesandroid.ui.ModelSelectionSucceeded
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.ThinkingLengthFailed
import io.github.hermesandroid.ui.ThinkingLengthResult
import io.github.hermesandroid.ui.ThinkingLengthSucceeded
import java.util.concurrent.atomic.AtomicBoolean

/**
 * One binding per admitted runtime. The async dispatcher serializes model changes with send,
 * owns repository begin/apply and rechecks ownership at publication. Never hold its lock over I/O.
 * Refresh after a change; publish the loaded inventory separately, never as a history snapshot.
 */
internal class NativeModelPreferences(
    private val readModels: (ReadSessionIntent) -> NativeModelReadResult,
    private val updateSession: (Operation, String, ModelRef) -> Wire,
    private val updateDefault: (Operation, ModelRef) -> Wire,
    private val readEffort: (Operation, ModelRef) -> Wire,
    private val writeEffort: (Operation, ModelRef, String) -> Wire,
    private val owns: (Wire.Decoded, Operation) -> Boolean,
    private val runtimeCurrent: () -> Boolean,
    private val onWorker: () -> Boolean,
) {
    /** Capture selection at intent creation, including for thinking intents which carry no model.
     * Assign a strictly increasing sequence once per intent. Never reissue a mutation on restore.
     * live returns null on stop, supersession or deselection, otherwise a synchronized snapshot
     * for this request. providerRejected requires positive configuration evidence for its target. */
    class Ticket(val sequence: Long, val selected: ModelRef?, val live: () -> Access?)
    class Access(val state: HermesUiState, val providerRejected: Boolean = false)

    enum class Write { NONE, UNCERTAIN, UNCONFIRMED, CONFIRMED }
    enum class Problem(val code: HermesErrorCode, val message: String) {
        LOADING(HermesErrorCode.CONFLICT, "Model state is loading"),
        BUSY(HermesErrorCode.CONFLICT, "Model operation in progress"),
        SENDING(HermesErrorCode.CONFLICT, "Session is sending"),
        STALE_SESSION(HermesErrorCode.STALE_RESULT, "Selection or request changed"),
        STALE_RUNTIME(HermesErrorCode.STALE_RESULT, "Runtime changed"),
        CONFIGURATION(HermesErrorCode.PROVIDER_UNAVAILABLE, "Provider configuration rejected"),
        UNAVAILABLE(HermesErrorCode.NOT_FOUND, "Model unavailable"),
        UNSUPPORTED(HermesErrorCode.UNSUPPORTED, "Thinking length not advertised"),
        NOT_DISPATCHED(HermesErrorCode.FAILED, "Model request not dispatched"),
        UNKNOWN(HermesErrorCode.FAILED, "Model request could not be verified"),
        MISMATCH(HermesErrorCode.FAILED, "Model readback did not match"),
        REFRESH_REQUIRED(HermesErrorCode.CONFLICT, "Refresh model state before another change"),
    }

    /** A loaded catalog can still lack a usable selection or reasoning status. Only projection.current
     * is evidence of a thinking value; canClear is independent of the advertised length buttons. */
    class Outcome<T>(
        val result: T,
        val write: Write,
        val problem: Problem? = null,
        val projection: NativeReasoningOptions.Projection? = null,
    )

    private val active = AtomicBoolean()
    private var lastSequence = -1L
    // Both fences live for the admitted runtime, serialized by active. A fresh ticket
    // changes scheduling order, not the original fence/token identity of a write.
    private val posted = HashSet<Pair<SessionFence, String>>()
    private sealed interface Pending {
        class Session(val sessionId: String) : Pending
        object Default : Pending
        class Effort(val target: ModelRef) : Pending
    }
    private var needsRefresh: Pending? = null

    @WorkerThread
    fun refresh(intent: ReadSessionIntent, ticket: Ticket): Outcome<NativeModelReadResult> =
        run<NativeModelReadResult>(intent, ticket, { NativeModelReadResult.Failed(intent.fence, intent.operationToken, it) }) {
            val inventory = load()
            val current = inventory.currentModel
            val projection = if (current != null && inventory.contains(current)) effort(inventory, current) else null
            val problem = when {
                current == null || !inventory.contains(current) -> Problem.UNAVAILABLE
                projection == null -> Problem.UNKNOWN
                else -> null
            }
            guard()
            // Reconcile the resource actually read, not the attempted value. A different
            // installed value settles uncertainty without retroactively claiming success.
            val reconciled = when (val pending = needsRefresh) {
                is Pending.Session -> problem == null && intent.sessionId == pending.sessionId
                // The catalog proves the installed default independently of session and effort diagnostics.
                Pending.Default -> inventory.defaultModel?.let { inventory.contains(it) } == true
                is Pending.Effort -> problem == null && current == pending.target &&
                    projection?.current is NativeReasoningOptions.Current.Known
                null -> false
            }
            if (reconciled) needsRefresh = null
            Outcome(NativeModelReadResult.Loaded(intent.fence, intent.operationToken, projection?.inventory ?: inventory),
                Write.NONE, problem, projection)
        }

    @WorkerThread
    fun selectModel(intent: SelectModelIntent, ticket: Ticket): Outcome<ModelSelectionResult> =
        run<ModelSelectionResult>(intent, ticket, { ModelSelectionFailed(intent.fence, intent.operationToken, it) }) {
            requireTarget(intent.model, currentOnly = false)
            post { updateSession(it, intent.sessionId, intent.model) }
            val installed = load()
            val selected = installed.currentModel ?: reject(Problem.UNKNOWN)
            // A different ID disproves the selection; the same ID alone cannot identify its provider.
            if (selected.modelId == intent.model.modelId && selected.providerId == null) reject(Problem.UNKNOWN)
            if (selected != intent.model) reject(Problem.MISMATCH)
            if (!installed.contains(intent.model)) reject(Problem.UNKNOWN)
            confirmed(ModelSelectionSucceeded(intent.fence, intent.operationToken, intent.model))
        }

    @WorkerThread
    fun setDefaultModel(intent: SetDefaultModelIntent, ticket: Ticket): Outcome<DefaultModelResult> =
        run<DefaultModelResult>(intent, ticket, { DefaultModelFailed(intent.fence, intent.operationToken, it) }) {
            requireTarget(intent.model, currentOnly = true)
            post { updateDefault(it, intent.model) }
            val inventory = load()
            val installed = inventory.defaultModel ?: reject(Problem.UNKNOWN)
            if (!inventory.contains(installed)) reject(Problem.UNKNOWN)
            if (installed != intent.model) reject(Problem.MISMATCH)
            confirmed(DefaultModelSucceeded(intent.fence, intent.operationToken, intent.model, installed))
        }

    @WorkerThread
    fun setThinkingLength(intent: SetThinkingLengthIntent, ticket: Ticket): Outcome<ThinkingLengthResult> =
        run<ThinkingLengthResult>(intent, ticket, { ThinkingLengthFailed(intent.fence, intent.operationToken, it) }) {
            val target = ticket.selected ?: reject(Problem.UNAVAILABLE)
            val inventory = requireTarget(target, currentOnly = true)
            val before = effort(inventory, target) ?: reject(Problem.UNKNOWN)
            val request = NativeReasoningOptions.resolve(target, before, intent.thinkingLength)
                ?: reject(Problem.UNSUPPORTED)
            post { writeEffort(it, target, request.effort) }
            val installed = load()
            if (installed.currentModel != target || !installed.contains(target)) reject(Problem.UNKNOWN)
            val after = effort(installed, target) ?: reject(Problem.UNKNOWN)
            if (after.current !is NativeReasoningOptions.Current.Known) reject(Problem.UNKNOWN)
            if (NativeReasoningOptions.confirm(request, after) != NativeReasoningOptions.Confirmation.MATCH) {
                reject(Problem.MISMATCH)
            }
            confirmed(ThinkingLengthSucceeded(intent.fence, intent.operationToken, request.length))
        }

    private class Rejected(val problem: Problem) : Exception()
    private fun reject(problem: Problem): Nothing = throw Rejected(problem)

    private fun <T> run(
        intent: HermesFeatureIntent, ticket: Ticket, failed: (HermesFeatureError) -> T,
        action: Attempt.() -> Outcome<T>,
    ): Outcome<T> {
        val attempt = Attempt(intent, ticket)
        fun failure(problem: Problem) = Outcome(failed(HermesFeatureError(problem.code, problem.message)),
            attempt.write, problem)
        if (!onWorker()) return failure(Problem.NOT_DISPATCHED)
        if (!active.compareAndSet(false, true)) return failure(Problem.BUSY)
        return try {
            if (ticket.sequence <= lastSequence) reject(Problem.STALE_SESSION)
            lastSequence = ticket.sequence
            attempt.guard()
            if (intent !is ReadSessionIntent) {
                if (needsRefresh != null) reject(Problem.REFRESH_REQUIRED)
                if (intent.sessionId.length > 1024 || intent.operationToken.length > 1024) reject(Problem.NOT_DISPATCHED)
                if ((intent.fence to intent.operationToken) in posted) reject(Problem.STALE_SESSION)
                // No expiry proof exists within a binding: refuse rather than evict.
                if (posted.size >= 1024) reject(Problem.NOT_DISPATCHED)
            }
            attempt.action()
        } catch (rejected: Rejected) {
            failure(rejected.problem)
        } finally {
            active.set(false)
        }
    }

    private fun ModelInventoryState.contains(target: ModelRef): Boolean =
        target.providerId != null && availableModels.count { it.ref == target } == 1

    private inner class Attempt(val request: HermesFeatureIntent, val admission: Ticket) {
        var write = Write.NONE

        fun guard(): ModelInventoryState {
            if (!runtimeCurrent()) reject(Problem.STALE_RUNTIME)
            val access = admission.live() ?: reject(Problem.STALE_SESSION)
            val state = access.state
            val session = state.session ?: reject(Problem.STALE_SESSION)
            if (session.fence != request.fence || state.models.currentModel != admission.selected) reject(Problem.STALE_SESSION)
            if (session.running || session.status == SessionStatus.RUNNING || session.status == SessionStatus.STOPPING ||
                state.composer.isSending || state.composer.activeOperationToken != null) reject(Problem.SENDING)
            if (access.providerRejected) reject(Problem.CONFIGURATION)
            if (session.status == SessionStatus.LOADING || state.connection.status == ConnectionStatus.CONNECTING ||
                (request !is ReadSessionIntent && state.models.isLoading)) reject(Problem.LOADING)
            if (session.status != SessionStatus.READY || state.connection.status != ConnectionStatus.CONNECTED ||
                (request !is ReadSessionIntent && state.models.error != null)) reject(Problem.UNKNOWN)
            return state.models
        }

        fun load(): ModelInventoryState {
            guard()
            val reply = readModels(ReadSessionIntent(request.fence, request.operationToken))
            val prior = guard()
            if (reply.fence != request.fence || reply.operationToken != request.operationToken) reject(Problem.STALE_SESSION)
            if (reply is NativeModelReadResult.Failed) {
                reject(when (reply.error.code) {
                    HermesErrorCode.STALE_RESULT -> Problem.STALE_SESSION
                    HermesErrorCode.PROVIDER_UNAVAILABLE -> Problem.CONFIGURATION
                    else -> Problem.UNKNOWN
                })
            }
            val models = (reply as NativeModelReadResult.Loaded).models
            if (models.isLoading) reject(Problem.LOADING)
            if (models.error != null) reject(Problem.UNKNOWN)
            return if (models.currentModel != null && models.currentModel == prior.currentModel) {
                models.copy(thinkingLength = prior.thinkingLength)
            } else models
        }

        fun requireTarget(target: ModelRef, currentOnly: Boolean): ModelInventoryState {
            if (currentOnly && admission.selected != target) reject(Problem.UNAVAILABLE)
            if (!guard().contains(target)) reject(Problem.UNAVAILABLE)
            val fresh = load()
            if (fresh.currentModel != admission.selected) reject(Problem.STALE_SESSION)
            if (!fresh.contains(target)) reject(Problem.UNAVAILABLE)
            return fresh
        }

        fun effort(inventory: ModelInventoryState, target: ModelRef): NativeReasoningOptions.Projection? {
            guard()
            val operation = Operation()
            val reply = readEffort(operation, target)
            guard()
            if (reply !is Wire.Decoded) return null
            if (!owns(reply, operation)) reject(Problem.STALE_RUNTIME)
            return NativeReasoningOptions.project(inventory, target, reply.document)
        }

        fun post(send: (Operation) -> Wire) {
            val operation = Operation()
            guard()
            val pending = when (request) {
                is SelectModelIntent -> Pending.Session(request.sessionId)
                is SetDefaultModelIntent -> Pending.Default
                is SetThinkingLengthIntent -> Pending.Effort(admission.selected ?: reject(Problem.UNAVAILABLE))
                else -> reject(Problem.NOT_DISPATCHED)
            }
            posted.add(request.fence to request.operationToken)
            write = Write.UNCERTAIN
            needsRefresh = pending
            val reply = send(operation)
            if (reply === Wire.NotDispatched) {
                write = Write.NONE
                needsRefresh = null
            }
            guard()
            when (reply) {
                Wire.NotDispatched -> reject(Problem.NOT_DISPATCHED)
                Wire.Uncertain, Wire.ReadFailed -> reject(Problem.UNKNOWN)
                is Wire.Decoded -> {
                    if (!owns(reply, operation)) reject(Problem.STALE_RUNTIME)
                    write = Write.UNCONFIRMED
                }
            }
        }

        fun <T> confirmed(result: T): Outcome<T> {
            guard()
            needsRefresh = null
            return Outcome(result, Write.CONFIRMED)
        }
    }

    companion object {
        fun bind(admitted: HermesRuntime.Snapshot): NativeModelPreferences {
            val reader = NativeModelReader(NativeSessionReader(admitted))
            val exchange = NativeModelExchange(admitted)
            return NativeModelPreferences(reader::readModels, exchange::updateSessionModel, exchange::updateDefaultModel,
                exchange::readEffort, exchange::writeEffort, exchange::isCurrent, {
                    val live = HermesRuntime.snapshot
                    live.phase == HermesRuntime.Phase.RUNNING && live.phase == admitted.phase &&
                        live.startedAt == admitted.startedAt && live.runtimeJobId == admitted.runtimeJobId &&
                        live.payloadId == admitted.payloadId && live.port == admitted.port && live.pid == admitted.pid &&
                        live.token == admitted.token && live.webCookie == admitted.webCookie
                }, { Thread.currentThread() !== Looper.getMainLooper().thread })
        }
    }
}
