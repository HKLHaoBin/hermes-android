package io.github.hermesandroid

import io.github.hermesandroid.NativeTurnExchange.Admission
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.InMemoryHermesUiRepository.TurnSlot
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.NativeTurnEvent
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.StopIntent
import java.util.UUID
import java.util.concurrent.atomic.AtomicReference

/**
 * One observation of an already started plain send. The live host passes the original begin
 * intent and issuing exchange, and serializes bind, stopUncertain and close on its owner lane.
 * post must reliably enqueue there without blocking or running inline (even during subscribe).
 * current checks the captured dispatch and runtime generation; ownsDraft checks the submitted
 * edit generation. Both are nonblocking predicates, not calls back into the reader.
 *
 * Read the initial state on successful bind. changed invalidates the host's view after commits;
 * read the current repository under its monitor, never apply a second send/stop result. The host
 * owns local editor clearance and reconciliation on lost observation, null bind or lifecycle exit.
 */
internal class NativeTurnProjection private constructor(
    private val repository: InMemoryHermesUiRepository,
    intent: SendMessageIntent,
    admission: Admission,
    private val reader: Reader,
    private val current: () -> Boolean,
    private val ownsDraft: () -> Boolean,
    private val post: (() -> Unit) -> Unit,
    private val changed: () -> Unit,
) : AutoCloseable {
    internal class Reader(
        val subscribe: (NativeTurn, (NativeTurn) -> Unit) -> Unit,
        val close: () -> Unit,
    )

    private val id = UUID.randomUUID().toString()
    private val slot = TurnSlot(intent, admission.owner, "user:$id", "assistant:$id") { post { close() } }
    private var turn = NativeTurn.pending(slot.owner, slot.assistantId).reduce(slot.owner, NativeTurnEvent.Accepted)
    private val pending = AtomicReference<NativeTurn?>()
    @Volatile private var closed = false

    companion object {
        fun bind(
            repository: InMemoryHermesUiRepository,
            intent: SendMessageIntent,
            exchange: NativeTurnExchange,
            admission: Admission,
            current: () -> Boolean,
            ownsDraft: () -> Boolean,
            post: (() -> Unit) -> Unit,
            changed: () -> Unit,
        ): NativeTurnProjection? {
            val stream = exchange.stream(admission) ?: return null
            return bind(repository, intent, admission, Reader(stream::subscribe, stream::close),
                current, ownsDraft, post, changed)
        }

        internal fun bind(
            repository: InMemoryHermesUiRepository,
            intent: SendMessageIntent,
            admission: Admission,
            reader: Reader,
            current: () -> Boolean,
            ownsDraft: () -> Boolean,
            post: (() -> Unit) -> Unit,
            changed: () -> Unit,
        ): NativeTurnProjection? {
            val binding = NativeTurnProjection(repository, intent, admission, reader, current, ownsDraft, post, changed)
            val claimed = synchronized(repository) {
                intent.attachmentOperation == null && intent.attachmentSendRequest == null && current() &&
                    repository.projectTurn(binding.slot, binding.turn, ownsDraft(), claim = true)
            }
            if (!claimed) {
                binding.close()
                return null
            }
            reader.subscribe(binding.turn, binding::offer)
            return binding
        }
    }

    // The reader calls this under its own monitor. Never enter the repository here. Snapshots
    // are cumulative, so a slow owner needs only the latest one, not every prefix of the answer.
    private fun offer(snapshot: NativeTurn) {
        if (closed || snapshot.owner != slot.owner || snapshot.assistant.id != slot.assistantId) return
        while (true) {
            val previous = pending.get()
            if (previous != null && !previous.running) return
            if (pending.compareAndSet(previous, snapshot)) {
                if (previous == null) post { pending.getAndSet(null)?.let { deliver(it) } }
                return
            }
        }
    }

    fun stopUncertain(stop: StopIntent) {
        deliver(turn.reduce(slot.owner, NativeTurnEvent.StopUncertain), stop)
    }

    private fun deliver(snapshot: NativeTurn, stop: StopIntent? = null) {
        val next = synchronized(repository) {
            if (closed || !turn.running) return
            if (!current()) return@synchronized null
            val update = if (turn.sessionStatus == SessionStatus.STOPPING && snapshot.running) {
                snapshot.reduce(slot.owner, NativeTurnEvent.StopUncertain)
            } else snapshot
            if (!repository.projectTurn(slot, update, ownsDraft(), stop)) return
            turn = update
            update
        } ?: return close()
        if (!next.running) close()
        changed()
    }

    override fun close() {
        synchronized(repository) {
            if (closed) return
            closed = true
            pending.set(null)
            repository.detachTurn(slot)
        }
        reader.close()
    }
}
