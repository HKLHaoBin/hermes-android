package io.github.hermesandroid

import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.NativeTurnEvent
import io.github.hermesandroid.ui.NativeTurnOwner
import io.github.hermesandroid.ui.NativeTurnRepository
import io.github.hermesandroid.ui.NativeTurnState
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.StopIntent

/**
 * Projects one admitted plain-text reply stream into the native chat repository.
 *
 * The host calls [attach], [stopUncertain] and [close] on its serial owner lane. Reader
 * callbacks only enqueue through [ownerLane]; repository writes and settlement happen only
 * from an executed owner-lane task. Closing or session replacement retires observation
 * locally: it never cancels, resends, or otherwise replays the remote turn.
 */
internal class NativeTurnProjection(
    private val repository: NativeTurnRepository,
    private val exchange: NativeTurnExchange,
    private val ownerLane: (() -> Unit) -> Boolean,
) : NativeTurnBinding {
    private class Active(
        val intent: SendMessageIntent,
        val owner: NativeTurnOwner,
        val handle: NativeTurnRepository.Turn,
        val stream: NativeTurnStream,
        var turn: NativeTurn,
    ) {
        var uncertain = false
    }

    private val lock = Any()
    @Volatile private var closed = false
    @Volatile private var active: Active? = null

    override fun attach(intent: SendMessageIntent, admission: NativeTurnExchange.Admission): Boolean {
        if (closed) return false
        if (intent.attachmentOperation != null || intent.attachmentSendRequest != null) return false
        val owner = admission.owner
        if (owner.fence != intent.fence || owner.operationToken != intent.operationToken) return false
        if (owner.streamOwner.isBlank() || admission.streamId.isBlank()) return false
        val observed = synchronized(lock) { active }
        var expectedActive = observed
        if (observed != null &&
            observed.owner.fence == owner.fence &&
            observed.owner.operationToken == owner.operationToken
        ) {
            if (observed.handle.isCurrent()) return false
            val stale = synchronized(lock) {
                if (active !== observed) {
                    null
                } else {
                    active = null
                    observed
                }
            }
            if (stale == null) return false
            expectedActive = null
            retire(stale)
        }
        val stream = exchange.stream(admission) ?: return false
        val claimed = synchronized(lock) {
            if (active !== expectedActive) {
                false
            } else {
                active = null
                true
            }
        }
        if (!claimed) {
            stream.close()
            return false
        }
        expectedActive?.let(::retire)
        val handle = repository.prepareTurn(intent, owner.streamOwner)
        if (handle == null) {
            stream.close()
            return false
        }
        val initial = NativeTurn.pending(owner, handle.assistantMessageId)
        if (!handle.project(state(initial))) {
            handle.detach()
            stream.close()
            return false
        }
        val projection = Active(intent, owner, handle, stream, initial)
        val accepted = synchronized(lock) {
            if (closed) {
                false
            } else {
                active = projection
                true
            }
        }
        if (!accepted) {
            handle.detach()
            stream.close()
            return false
        }
        try {
            stream.subscribe(initial) { snapshot -> onTurn(projection, snapshot) }
        } catch (_: Exception) {
            detach(projection)
            return false
        }
        return true
    }

    override fun stopUncertain(intent: StopIntent): Boolean {
        if (closed) return false
        val current = active ?: return false
        if (intent.fence != current.owner.fence) return false
        if (intent.targetOperationToken == null ||
            intent.targetOperationToken != current.owner.operationToken
        ) return false
        if (intent.operationToken == current.owner.operationToken) return false
        if (!current.handle.isCurrent()) {
            detach(current)
            return false
        }
        current.uncertain = true
        val reduced = current.turn.reduce(current.owner, NativeTurnEvent.StopUncertain)
        return if (current.handle.project(state(reduced))) {
            current.turn = reduced
            true
        } else {
            detach(current)
            false
        }
    }

    override fun close() {
        var current: Active? = null
        synchronized(lock) {
            if (!closed) {
                closed = true
                current = active
                active = null
            }
        }
        current?.let(::retire)
    }

    private fun onTurn(projection: Active, snapshot: NativeTurn) {
        if (closed || active !== projection) return
        val posted = try {
            ownerLane { deliver(projection, snapshot) }
        } catch (_: Exception) {
            false
        }
        if (!posted) detach(projection)
    }

    private fun deliver(projection: Active, snapshot: NativeTurn) {
        if (closed || active !== projection) return
        if (snapshot.owner != projection.owner) return
        val handle = projection.handle
        if (!handle.isCurrent()) {
            detach(projection)
            return
        }
        val adjusted = if (projection.uncertain && snapshot.running) {
            snapshot.reduce(projection.owner, NativeTurnEvent.StopUncertain)
        } else snapshot
        val snapshotState = state(adjusted)
        if (adjusted.running) {
            if (handle.project(snapshotState)) {
                projection.turn = adjusted
            } else {
                detach(projection)
            }
            return
        }
        val result = handle.settle(snapshotState)
        if (result == ApplyResult.APPLIED) {
            projection.turn = adjusted
        }
        detach(projection)
    }

    private fun detach(projection: Active) {
        val removed = synchronized(lock) {
            if (active !== projection) {
                false
            } else {
                active = null
                true
            }
        }
        if (removed) retire(projection)
    }

    private fun retire(projection: Active) {
        try {
            projection.stream.close()
        } catch (_: Exception) {
            // Local observation is already retired.
        }
        try {
            projection.handle.detach()
        } catch (_: Exception) {
            // Repository ownership was already invalidated.
        }
    }

    private fun state(turn: NativeTurn) = NativeTurnState(
        fence = turn.owner.fence,
        operationToken = turn.owner.operationToken,
        streamOwner = turn.owner.streamOwner,
        assistant = turn.assistant,
        running = turn.running,
        sessionStatus = turn.sessionStatus,
        failureCode = turn.failureCode,
    )

    companion object {
        /** Narrow typed binding for the later host; null when the repository has no turn lane. */
        fun bind(
            repository: HermesUiRepository,
            exchange: NativeTurnExchange,
            ownerLane: (() -> Unit) -> Boolean,
        ): NativeTurnBinding? {
            val turns = repository as? NativeTurnRepository ?: return null
            return NativeTurnProjection(turns, exchange, ownerLane)
        }
    }
}

/** Host-facing seam for one repository-bound native text reply stream. */
internal interface NativeTurnBinding : AutoCloseable {
    fun attach(intent: SendMessageIntent, admission: NativeTurnExchange.Admission): Boolean
    fun stopUncertain(intent: StopIntent): Boolean
    override fun close()
}
