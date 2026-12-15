package io.github.hermesandroid

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import io.github.hermesandroid.NativeModelActions.Refused
import io.github.hermesandroid.NativeModelActions.State
import io.github.hermesandroid.NativeModelActions.Ticket
import io.github.hermesandroid.NativeModelPreferences.Outcome
import io.github.hermesandroid.NativeModelPreferences.Problem
import io.github.hermesandroid.NativeModelPreferences.Write
import io.github.hermesandroid.ui.*
import io.github.hermesandroid.ui.chat.HermesModelControlPort
import io.github.hermesandroid.ui.chat.ModelChange
import io.github.hermesandroid.ui.chat.ModelControlStatus
import io.github.hermesandroid.ui.chat.modelReady
import java.util.UUID

/**
 * One per admitted runtime, on the serial repository owner. The supplier synchronizes after
 * external state changes, invalidates before replacing selection and closes before detach.
 * Recomposition observes diagnostics; it neither owns the runtime nor restores commands.
 */
internal class NativeModelControlBinding(
    override val repository: ModelInventoryRepository,
    create: (ModelInventoryRepository, () -> HermesUiState?) -> NativeModelActions,
) : HermesModelControlPort, AutoCloseable {
    @Volatile private var live: HermesUiState? = repository.state
    private val actions = create(repository) { live }
    override var status by mutableStateOf(ModelControlStatus(live?.sessionFence))
        private set
    private var initialized: SessionFence? = null
    private var pending: Request? = null
    private var closed = false

    private class Request(
        val intent: HermesFeatureIntent,
        val selected: ModelRef?,
        val handle: ModelInventoryRepository.Refresh? = null,
    ) {
        var ticket: Ticket? = null
        var completion: ModelControlStatus? = null
        var after = selected
        var invalid = false
    }

    override fun nextToken() = "model-${UUID.randomUUID()}"

    override fun busy(): Boolean {
        settle()
        return pending != null || actions.busy()
    }

    override fun synchronize() {
        if (closed) return
        val state = repository.state
        val request = pending
        if (request == null && live?.models?.currentModel != state.models.currentModel) {
            initialized = null
            status = ModelControlStatus(state.sessionFence)
        }
        if (request != null && (request.intent.fence != state.sessionFence ||
                request.after != state.models.currentModel || !state.modelReady())) invalidate()
        live = state
        settle()
        if (pending != null) return
        val latest = repository.state
        val fence = latest.sessionFence
        if (status.fence != fence) status = ModelControlStatus(fence)
        if (fence != null && latest.modelReady() && initialized != fence) {
            refresh(fence, latest.models.currentModel)
        }
    }

    override fun submit(intent: HermesFeatureIntent, selected: ModelRef?) {
        if (closed || busy()) return
        val state = repository.state
        if (intent.fence != state.sessionFence) return
        val models = state.models
        if (models.currentModel != selected) return refuse(intent.fence, Problem.STALE_SESSION)
        if (!state.modelReady()) {
            val sending = state.composer.isSending || state.composer.activeOperationToken != null ||
                state.session?.running == true || state.session?.status in setOf(SessionStatus.RUNNING, SessionStatus.STOPPING)
            return refuse(intent.fence, if (sending) Problem.SENDING else Problem.NOT_DISPATCHED)
        }
        if (models.isLoading || models.error != null) return refuse(intent.fence, Problem.LOADING)
        val target = (intent as? SelectModelIntent)?.model ?: selected
        if (target?.providerId == null) return refuse(intent.fence, Problem.UNAVAILABLE)
        val option = models.availableModels.singleOrNull { it.ref == target }
            ?: return refuse(intent.fence, Problem.UNAVAILABLE)
        val request = Request(intent, selected)
        when (intent) {
            is SelectModelIntent -> {
                if (target == selected) return refuse(intent.fence, Problem.STALE_SESSION)
                start(request) { actions.selectModel(intent, selected) { ticket, result -> changed(request, ticket, result) } }
            }
            is SetDefaultModelIntent -> {
                if (intent.model != selected || models.defaultModel == selected) return refuse(intent.fence, Problem.STALE_SESSION)
                start(request) { actions.setDefaultModel(intent) { ticket, result -> changed(request, ticket, result) } }
            }
            is SetThinkingLengthIntent -> {
                if (selected == null || intent.thinkingLength !in option.supportedThinkingLengths) {
                    return refuse(intent.fence, Problem.UNSUPPORTED)
                }
                start(request) { actions.setThinkingLength(intent, selected) { ticket, result -> changed(request, ticket, result) } }
            }
            else -> refuse(intent.fence, Problem.NOT_DISPATCHED)
        }
    }

    private fun refuse(fence: SessionFence, problem: Problem) {
        status = ModelControlStatus(fence, ModelChange.REFUSED, "Model change refused: ${problem.message}.",
            effortKnown = status.effortKnown)
    }

    override fun refresh(fence: SessionFence, selected: ModelRef?) {
        if (closed || busy()) return
        val state = repository.state
        if (state.sessionFence != fence || state.models.currentModel != selected || !state.modelReady()) return
        initialized = fence
        if (status.fence != fence) status = ModelControlStatus(fence)
        val intent = ReadSessionIntent(fence, nextToken())
        val handle = repository.prepareInventory(intent, selected)
        if (handle == null) {
            status = status.copy(refreshError = "Model refresh refused. If a prior change was interrupted, reopen the session.")
            return
        }
        val request = Request(intent, selected, handle)
        start(request) { actions.refresh(intent, selected) { ticket, outcome -> loaded(request, ticket, outcome) } }
    }

    private fun start(request: Request, submit: () -> NativeModelActions.Admission) {
        val fence = request.intent.fence
        live = repository.state
        pending = request // A worker rejection or even delivery can be inline.
        status = if (request.handle != null) status.copy(refreshing = true, refreshError = null)
            else ModelControlStatus(fence, ModelChange.PENDING, effortKnown = status.effortKnown)
        val admission = submit()
        if (pending !== request) return
        when (admission) {
            is Refused -> {
                request.handle?.invalidate()
                pending = null
                val notice = "Model request refused: ${admission.reason.name.lowercase()}."
                status = if (request.handle != null) status.copy(refreshing = false, refreshError = notice)
                    else status.copy(change = ModelChange.REFUSED, message = notice)
            }
            is Ticket -> {
                request.ticket = admission
                if (request.invalid) actions.invalidate(admission)
                settle()
            }
        }
    }

    private fun owns(request: Request, ticket: Ticket): Boolean = !closed && pending === request &&
        !request.invalid && ticket.valid && (request.ticket == null || request.ticket === ticket) &&
        ticket.intent === request.intent && ticket.selected == request.selected &&
        repository.state.sessionFence == request.intent.fence

    private fun changed(request: Request, ticket: Ticket, outcome: Outcome<out HermesFeatureResult>) {
        if (!owns(request, ticket)) return
        val result = outcome.result
        // NativeModelActions has already checked the request and applied this exact result.
        val models = repository.state.models
        val installed = when (result) {
            is ModelSelectionSucceeded -> result.model == models.currentModel
            is DefaultModelSucceeded -> result.readBackModel == models.defaultModel
            is ThinkingLengthSucceeded -> result.thinkingLength == models.thinkingLength
            else -> false
        }
        val confirmed = outcome.write == Write.CONFIRMED && installed && result.error == null
        request.after = (result as? ModelSelectionSucceeded)?.model ?: request.selected
        request.completion = if (confirmed) ModelControlStatus(result.fence, ModelChange.CONFIRMED,
            effortKnown = result is ThinkingLengthSucceeded || (result is DefaultModelSucceeded && status.effortKnown))
        else ModelControlStatus(result.fence, ModelChange.ERROR, (outcome.problem ?: Problem.UNKNOWN).message,
            effortKnown = status.effortKnown)
        live = repository.state
        status = status.copy(delivered = true)
    }

    private fun loaded(request: Request, ticket: Ticket, outcome: Outcome<NativeModelReadResult>) {
        if (!owns(request, ticket)) return
        val result = outcome.result
        val handle = checkNotNull(request.handle)
        if (result is NativeModelReadResult.Loaded) {
            if (!handle.commit(result.fence, result.operationToken, result.models)) {
                // Do not let a refused recovery release the action owner's uncertain-write fence.
                actions.invalidate(ticket)
                handle.invalidate()
                return
            }
            request.after = result.models.currentModel
            live = repository.state
        } else handle.invalidate()
        val previous = if (request.after != request.selected && status.change == ModelChange.CONFIRMED)
            ModelControlStatus(result.fence) else status
        request.completion = previous.copy(refreshing = false, refreshError = outcome.problem?.message,
            effortKnown = outcome.projection?.current is NativeReasoningOptions.Current.Known)
        status = status.copy(delivered = true)
    }

    /** Called after delivery unwinds. Never submit a read inside the action owner's callback. */
    private fun settle() {
        val request = pending ?: return
        val ticket = request.ticket ?: return
        actions.settle()
        if (ticket.state == State.PENDING) return
        pending = null
        val snapshot = repository.state
        live = snapshot
        val completion = request.completion
        if (ticket.state != State.COMPLETED || completion == null || request.invalid ||
            snapshot.sessionFence != request.intent.fence || snapshot.models.currentModel != request.after) {
            request.handle?.invalidate()
            val lostMutation = ticket.state == State.LOST && request.handle == null && ticket.write != Write.NONE
            val released = releaseLostMutation(request, ticket)
            status = if (snapshot.sessionFence != request.intent.fence) ModelControlStatus(snapshot.sessionFence)
                else ModelControlStatus(snapshot.sessionFence, ModelChange.ERROR, "Model result unavailable. Refresh models.")
            if (lostMutation && released && snapshot.sessionFence == request.intent.fence) {
                status = ModelControlStatus(snapshot.sessionFence, ModelChange.ERROR,
                    "Model change uncertain; verifying installed model.")
                refresh(request.intent.fence, snapshot.models.currentModel)
            }
            return
        }
        status = completion
        if (request.handle == null && (ticket.write != Write.NONE || ticket.problem == Problem.REFRESH_REQUIRED)) {
            refresh(request.intent.fence, snapshot.models.currentModel)
        }
    }

    /** Release only the exact repository reservation; NativeModelActions keeps its lost fence. */
    private fun releaseLostMutation(request: Request, ticket: Ticket): Boolean {
        if (request.handle != null || ticket.state != State.LOST || ticket.write == Write.NONE ||
            ticket.intent !== request.intent || ticket.selected != request.selected ||
            repository.state.sessionFence != request.intent.fence) return false
        val problem = ticket.problem ?: Problem.UNKNOWN
        val error = HermesFeatureError(problem.code, problem.message)
        val failure = when (val intent = request.intent) {
            is SelectModelIntent -> ModelSelectionFailed(intent.fence, intent.operationToken, error)
            is SetDefaultModelIntent -> DefaultModelFailed(intent.fence, intent.operationToken, error)
            is SetThinkingLengthIntent -> ThinkingLengthFailed(intent.fence, intent.operationToken, error)
            else -> return false
        }
        return when (repository.apply(failure)) {
            ApplyResult.APPLIED, ApplyResult.UNSUPPORTED -> true
            ApplyResult.STALE_SESSION, ApplyResult.REJECTED -> false
        }
    }

    fun invalidate() {
        initialized = null
        live = null
        val request = pending ?: return
        request.invalid = true
        request.handle?.invalidate()
        request.ticket?.let(actions::invalidate)
    }

    override fun close() {
        if (closed) return
        closed = true
        invalidate()
        pending = null
        actions.close()
        status = ModelControlStatus(repository.state.sessionFence, ModelChange.CLOSED, "Model controls disconnected.")
    }

    companion object {
        fun bind(admitted: HermesRuntime.Snapshot, repository: ModelInventoryRepository, providerRejected: (ModelRef) -> Boolean) =
            NativeModelControlBinding(repository) { owner, snapshot ->
                NativeModelActions.bind(admitted, owner, snapshot, providerRejected)
            }
    }
}
