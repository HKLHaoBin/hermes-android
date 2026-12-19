package io.github.hermesandroid

import android.os.Handler
import android.os.Looper
import io.github.hermesandroid.ui.DefaultModelResult
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesFeatureResult
import io.github.hermesandroid.ui.ModelSelectionResult
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SendResult
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadResult
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.StopResult
import io.github.hermesandroid.ui.ThinkingLengthResult
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.Semaphore
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

/**
 * One binding per live chat host/runtime. Submit, invalidate, close and change session on the
 * serial owner (main for bind). Close before detaching; create a fresh binding after restart.
 * currentFence is a nonblocking, thread-safe snapshot, null when unavailable. Both executors
 * must enqueue or throw. Only the explicit task runs on the worker, never repository callbacks.
 *
 * Keep each returned ticket until settlement. Reconcile a lost post on the owner before reuse:
 * a started mutation may have taken effect. Neither admission nor invalidation confirms a write.
 */
internal class NativeActionQueue(
    private val worker: Executor,
    private val owner: Executor,
    private val onOwner: () -> Boolean,
    currentFence: () -> SessionFence?,
) : AutoCloseable {
    sealed interface Admission
    enum class Refusal : Admission { CLOSED, UNAVAILABLE, STALE, DUPLICATE, BUSY, DENIED, INVALID }
    enum class Status { PENDING, DELIVERED, STALE, INVALIDATED, CLOSED, POST_REJECTED, BEGIN_FAILED, CALLBACK_FAILED }

    class Ticket internal constructor(
        internal val kind: Class<out HermesFeatureIntent>,
        val fence: SessionFence,
        val operationToken: String,
    ) : Admission {
        @Volatile var status = Status.PENDING
            internal set
        @Volatile var started = false
            internal set
        @Volatile var workerRejected = false
            internal set
    }

    sealed interface Outcome<out R> {
        class Returned<R>(val value: R) : Outcome<R>
        object WorkerRejected : Outcome<Nothing>
        object TaskFailed : Outcome<Nothing>
        object Mismatched : Outcome<Nothing>
    }

    // Queued runnables capture a slot, not its task, result or UI callback. Retirement detaches all three.
    private class Slot<R>(val ticket: Ticket, var task: (() -> Outcome<R>)?, var callback: ((Outcome<R>) -> Unit)?) {
        var result: Outcome<R>? = null
        var postRejected: (() -> Unit)? = null
        fun detach() {
            task = null
            result = null
            callback = null
            postRejected = null
        }
    }

    // At most one live slot per sealed intent kind, including while posted. Never hold this
    // monitor over an executor, host callback, snapshot read or blocking task.
    private val active = mutableMapOf<Class<out HermesFeatureIntent>, Slot<*>>()
    @Volatile private var snapshot: (() -> SessionFence?)? = currentFence

    fun <I : HermesFeatureIntent, R : HermesFeatureResult> submit(
        intent: I, begin: (I) -> Boolean, work: (I) -> R, onComplete: (Outcome<R>) -> Unit,
    ): Admission = schedule(intent, begin, {
        val result = work(intent)
        if (matches(intent, result) && result.fence == intent.fence && result.operationToken == intent.operationToken) {
            Outcome.Returned(result)
        } else Outcome.Mismatched
    }, onComplete)

    private fun matches(intent: HermesFeatureIntent, result: HermesFeatureResult): Boolean = when (intent) {
        is ReadSessionIntent -> result is SessionReadResult
        is SelectModelIntent -> result is ModelSelectionResult
        is SetDefaultModelIntent -> result is DefaultModelResult
        is SetThinkingLengthIntent -> result is ThinkingLengthResult
        is SendMessageIntent -> result is SendResult
        is StopIntent -> result is StopResult
    }

    /** Opt-in model lane. ReadSessionIntent here identifies inventory, never session history. */
    fun <I : HermesFeatureIntent, R> submitModel(
        intent: I, begin: (I) -> Boolean, work: (I) -> NativeModelPreferences.Outcome<R>,
        onComplete: (Outcome<NativeModelPreferences.Outcome<R>>) -> Unit,
    ): Admission {
        if (intent !is ReadSessionIntent && intent !is SelectModelIntent &&
            intent !is SetDefaultModelIntent && intent !is SetThinkingLengthIntent
        ) return Refusal.INVALID
        return schedule(intent, begin, {
            val outcome = work(intent)
            val valid = when (val result = outcome.result) {
                is NativeModelReadResult -> intent is ReadSessionIntent &&
                    result.fence == intent.fence && result.operationToken == intent.operationToken &&
                    outcome.write == NativeModelPreferences.Write.NONE
                is HermesFeatureResult -> intent !is ReadSessionIntent && matches(intent, result) &&
                    result.fence == intent.fence && result.operationToken == intent.operationToken &&
                    (result.error == null) == (outcome.write == NativeModelPreferences.Write.CONFIRMED)
                else -> false
            }
            if (valid) Outcome.Returned(outcome) else Outcome.Mismatched
        }, onComplete)
    }

    /** A receipt is for the separate turn owner, not a final send or stop result. */
    fun <I : HermesFeatureIntent> submitTurn(
        intent: I, begin: (I) -> Boolean, work: (I) -> NativeTurnExchange.Receipt,
        onComplete: (Outcome<NativeTurnExchange.Receipt>) -> Unit,
    ): Admission {
        if (intent !is SendMessageIntent && intent !is StopIntent) return Refusal.INVALID
        return schedule(intent, begin, {
            val receipt = work(intent)
            val matches = when (val outcome = receipt.outcome) {
                NativeTurnExchange.NotDispatched, NativeTurnExchange.Uncertain -> true
                NativeTurnExchange.StopDeclined, NativeTurnExchange.StopAcknowledged -> intent is StopIntent
                is NativeTurnExchange.Admission -> intent is SendMessageIntent &&
                    outcome.owner.fence == intent.fence && outcome.owner.operationToken == intent.operationToken
            }
            if (matches && receipt.fence == intent.fence && receipt.operationToken == intent.operationToken) {
                Outcome.Returned(receipt)
            } else Outcome.Mismatched
        }, onComplete)
    }

    private fun <I : HermesFeatureIntent, R> schedule(
        intent: I, begin: (I) -> Boolean, task: () -> Outcome<R>, callback: (Outcome<R>) -> Unit,
    ): Admission {
        check(onOwner())
        if (snapshot == null) return Refusal.CLOSED
        val fence = current() ?: return Refusal.UNAVAILABLE
        if (intent.fence != fence) return Refusal.STALE
        val ticket = Ticket(intent.javaClass, fence, intent.operationToken)
        val slot = Slot(ticket, task, callback)
        synchronized(active) {
            val previous = active[ticket.kind]?.ticket
            if (previous != null) {
                if (previous.fence != fence) retire(previous, Status.STALE)
                else if (previous.operationToken == ticket.operationToken) return Refusal.DUPLICATE
                else return Refusal.BUSY
            }
            active[ticket.kind] = slot
        }
        // Reserve before begin, including against reentrant admission. From a successful begin
        // onward even synchronous worker refusal has an observable ticket and an owned outcome.
        val accepted = try { begin(intent) } catch (_: Exception) {
            retire(ticket, Status.BEGIN_FAILED)
            return ticket
        }
        if (!accepted) {
            retire(ticket, Status.INVALIDATED)
            return Refusal.DENIED
        }
        if (ticket.status != Status.PENDING) return ticket
        try {
            worker.execute { runTask(slot) }
        } catch (_: Exception) {
            refused(slot)
        }
        return ticket
    }

    private fun <R> runTask(slot: Slot<R>) {
        if (onOwner()) return refused(slot)
        val ticket = slot.ticket
        val fence = current()
        val task = synchronized(active) {
            if (!owns(ticket, fence)) return
            val claimed = slot.task ?: return
            slot.task = null
            ticket.started = true
            claimed
        }
        val result = try { task() } catch (failure: Throwable) {
            if (failure is VirtualMachineError || failure is ThreadDeath) throw failure
            Outcome.TaskFailed
        }
        post(slot, result)
    }

    private fun <R> refused(slot: Slot<R>) {
        synchronized(active) {
            if (slot.task == null) return
            slot.task = null
            slot.ticket.workerRejected = true
        }
        post(slot, Outcome.WorkerRejected)
    }

    private fun <R> post(slot: Slot<R>, result: Outcome<R>) {
        synchronized(active) {
            if (active[slot.ticket.kind] !== slot) return
            slot.result = result
        }
        try {
            owner.execute { deliver(slot) }
        } catch (_: Exception) {
            retire(slot.ticket, Status.POST_REJECTED)
        }
    }

    private fun <R> deliver(slot: Slot<R>) {
        val ticket = slot.ticket
        if (!onOwner()) return retire(ticket, Status.POST_REJECTED)
        val fence = current()
        val (callback, result) = synchronized(active) {
            if (!owns(ticket, fence)) return
            val pair = checkNotNull(slot.callback) to checkNotNull(slot.result)
            active.remove(ticket.kind)
            slot.detach()
            pair
        }
        ticket.status = try {
            callback(result)
            Status.DELIVERED
        } catch (_: Exception) {
            Status.CALLBACK_FAILED
        }
    }

    private fun current(): SessionFence? = try { snapshot?.invoke() } catch (_: Exception) { null }

    private fun owns(ticket: Ticket, fence: SessionFence?): Boolean {
        if (active[ticket.kind]?.ticket !== ticket) return false
        if (ticket.fence == fence) return true
        retire(ticket, Status.STALE)
        return false
    }

    /** Retire the exact ticket before replacing an operation, even if its token will be reused. */
    fun invalidate(ticket: Ticket) {
        check(onOwner())
        retire(ticket, Status.INVALIDATED)
    }

    // May race with worker completion or follow a synchronous executor refusal.
    // This signal can run on a worker: it must only schedule owner-lane recovery.
    fun observePostRejection(ticket: Ticket, signal: () -> Unit) {
        check(onOwner())
        val rejected = synchronized(active) {
            val slot = active[ticket.kind]
            if (slot != null && slot.ticket === ticket) slot.postRejected = signal
            ticket.status == Status.POST_REJECTED
        }
        if (rejected) signal()
    }

    private fun retire(ticket: Ticket, status: Status) {
        val signal = synchronized(active) {
            val slot = active[ticket.kind]
            if (slot == null || slot.ticket !== ticket) return
            val rejected = if (status == Status.POST_REJECTED) slot.postRejected else null
            active.remove(ticket.kind)
            slot.detach()
            ticket.status = status
            rejected
        }
        signal?.invoke()
    }

    override fun close() {
        check(onOwner())
        synchronized(active) {
            snapshot = null
            active.values.toList().forEach { retire(it.ticket, Status.CLOSED) }
        }
    }

    companion object {
        private val workers = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(8),
            ThreadFactory { task -> Thread(task, "native-action").apply { isDaemon = true } },
            ThreadPoolExecutor.AbortPolicy(),
        ).apply { allowCoreThreadTimeOut(true) }
        private val posts = Semaphore(16)

        fun bind(currentFence: () -> SessionFence?): NativeActionQueue {
            val main = Looper.getMainLooper()
            val handler = Handler(main)
            val delivery = Executor { command ->
                if (!posts.tryAcquire()) throw RejectedExecutionException()
                var posted = false
                try {
                    posted = handler.post {
                        try { command.run() } finally { posts.release() }
                    }
                    if (!posted) throw RejectedExecutionException()
                } finally {
                    if (!posted) posts.release()
                }
            }
            return NativeActionQueue(workers, delivery, { Looper.myLooper() === main }, currentFence)
        }
    }
}
