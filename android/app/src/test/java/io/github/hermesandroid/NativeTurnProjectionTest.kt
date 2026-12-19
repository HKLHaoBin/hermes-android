package io.github.hermesandroid

import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.AttachmentOperationBinding
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageStatus
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.NativeTurnEvent
import io.github.hermesandroid.ui.NativeTurnOwner
import io.github.hermesandroid.ui.NativeTurnRepository
import io.github.hermesandroid.ui.NativeTurnState
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.StopFailed
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.StopSucceeded
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

class NativeTurnProjectionTest {
    private val fence = SessionFence("session", 0L)
    private val send = SendMessageIntent(fence, "send-1", "prompt")

    private fun repository(composer: ComposerState = ComposerState(draftText = "prompt")) =
        InMemoryHermesUiRepository(
            HermesUiState(
                session = SessionState(fence, status = SessionStatus.READY),
                composer = composer,
            ),
        )

    private fun event(name: String, fields: String = "") = "event: $name\ndata: {$fields}\n\n"
    private fun token(text: String) = event("token", "\"text\":\"$text\"")
    private val done = event("done")
    private val end = event("stream_end", "\"session_id\":\"session\"")

    private class OwnerLane {
        private val tasks = LinkedBlockingQueue<() -> Unit>()
        val accepted = AtomicInteger()

        fun offer(task: () -> Unit): Boolean {
            accepted.incrementAndGet()
            tasks.add(task)
            return true
        }

        fun take(): () -> Unit = checkNotNull(tasks.poll(5, TimeUnit.SECONDS)) { "owner task timed out" }
        fun runNext() = take().invoke()
    }

    private inner class Harness(
        stream: String,
        val repo: InMemoryHermesUiRepository,
    ) {
        val lane = OwnerLane()
        private val csrf = UUID.randomUUID().toString()
        private val streamId = "stream-1"
        private val admitted = HermesRuntime.Snapshot(
            phase = HermesRuntime.Phase.RUNNING, port = 8123, pid = 43, startedAt = 1L,
            payloadId = "revision", runtimeJobId = "runtime", token = UUID.randomUUID().toString(),
            webCookie = "hermes_session=${UUID.randomUUID()}; Path=/",
        )
        private val streamBody = stream.encodeToByteArray()
        val streamRequests = AtomicInteger()
        val streamThread = AtomicReference<Thread?>()
        val disconnected = CountDownLatch(1)
        val cancelCalls = AtomicInteger()
        val exchange = NativeTurnExchange(
            ownsSend = { f, token ->
                val state = repo.state
                state.sessionFence == f && state.composer.isSending &&
                    state.composer.activeOperationToken == token
            },
            ownsStop = { stop -> stop.fence == fence },
            admitted = admitted,
            runtime = { admitted },
            timeoutMillis = 20_000L,
            onWorker = { true },
            cancelSocket = {
                cancelCalls.incrementAndGet()
                error("projection must never cancel remotely")
            },
            open = { address -> Connection(address) },
        )
        val binding = requireNotNull(NativeTurnProjection.bind(repo, exchange, lane::offer))

        private inner class Connection(address: URL) : HttpURLConnection(address) {
            private val path = address.path

            override fun connect() = error("No real connection")
            override fun usingProxy() = false

            override fun disconnect() {
                if (path == "/api/chat/stream") disconnected.countDown()
            }

            override fun getContentType(): String = when (path) {
                "/" -> "text/html"
                "/api/chat/start" -> "application/json; charset=utf-8"
                "/api/chat/stream" -> "text/event-stream; charset=utf-8"
                else -> error("unexpected path $path")
            }

            override fun getResponseCode(): Int = 200
            override fun getOutputStream(): OutputStream = ByteArrayOutputStream()

            override fun getInputStream(): InputStream = when (path) {
                "/" -> "csrfToken: '$csrf'".byteInputStream()
                "/api/chat/start" ->
                    """{"session_id":"${fence.sessionId}","stream_id":"$streamId"}""".byteInputStream()
                "/api/chat/stream" -> {
                    check(url.host == "127.0.0.1" && url.port == admitted.port)
                    streamRequests.incrementAndGet()
                    streamThread.set(Thread.currentThread())
                    ByteArrayInputStream(streamBody)
                }
                else -> error("unexpected path $path")
            }
        }

        fun admit(): NativeTurnExchange.Admission {
            assertTrue(repo.begin(send))
            val receipt = exchange.start(send)
            return receipt.outcome as NativeTurnExchange.Admission
        }

        fun retryAdmission(): NativeTurnExchange.Admission {
            val admission = NativeTurnExchange.Admission(
                NativeTurnOwner(fence, send.operationToken, "retry-stream-owner"),
                "stream-2",
            )
            NativeTurnExchange::class.java.getDeclaredField("issued").apply {
                isAccessible = true
                set(exchange, admission)
            }
            return admission
        }
    }

    @Test
    fun admittedReplyProjectsOnceAndSucceedsOnlyAtCompleted() {
        val h = Harness(token("Hel") + token("lo") + done + end, repository())
        val admission = h.admit()
        assertTrue(h.binding.attach(send, admission))

        val initial = h.repo.state
        assertEquals(2, initial.messages.size)
        assertEquals(listOf(MessageRole.USER, MessageRole.ASSISTANT), initial.messages.map { it.role })
        assertEquals("prompt", initial.messages.first().text)
        assertEquals(MessageStatus.COMPLETE, initial.messages.first().status)
        assertEquals("", initial.messages.last().text)
        assertEquals(MessageStatus.PENDING, initial.messages.last().status)
        assertEquals(SessionStatus.RUNNING, initial.session?.status)
        assertTrue(initial.session?.running ?: false)
        assertTrue(initial.composer.isSending)
        assertEquals(send.operationToken, initial.composer.activeOperationToken)
        assertEquals("prompt", initial.composer.draftText)

        h.lane.runNext()
        assertEquals("Hel", h.repo.state.messages.last().text)
        assertEquals(MessageStatus.STREAMING, h.repo.state.messages.last().status)
        h.lane.runNext()
        assertEquals("Hello", h.repo.state.messages.last().text)
        h.lane.runNext() // Done is still a running snapshot, never success.
        val afterDone = h.repo.state
        assertEquals(MessageStatus.STREAMING, afterDone.messages.last().status)
        assertEquals("Hello", afterDone.messages.last().text)
        assertEquals(2, afterDone.messages.size)
        assertTrue(afterDone.composer.isSending)
        assertEquals(send.operationToken, afterDone.composer.activeOperationToken)
        assertEquals("prompt", afterDone.composer.draftText)

        h.lane.runNext() // Only Completed settles and clears the draft once.
        val completed = h.repo.state
        assertEquals(MessageStatus.COMPLETE, completed.messages.last().status)
        assertEquals("Hello", completed.messages.last().text)
        assertEquals(2, completed.messages.size)
        assertEquals(1, completed.messages.count { it.role == MessageRole.USER })
        assertEquals(1, completed.messages.count { it.role == MessageRole.ASSISTANT })
        assertFalse(completed.composer.isSending)
        assertNull(completed.composer.activeOperationToken)
        assertEquals("", completed.composer.draftText)
        assertEquals(SessionStatus.READY, completed.session?.status)
        assertFalse(completed.session?.running ?: true)
        assertTrue(h.disconnected.await(3, TimeUnit.SECONDS))
        assertNotSame(Thread.currentThread(), h.streamThread.get())
        assertEquals(1, h.streamRequests.get())
        assertEquals(0, h.cancelCalls.get())
        h.binding.close()
    }

    @Test
    fun secondAdmissionForActiveOperationCannotReplaceOriginalProjection() {
        val h = Harness(token("original") + done + end, repository())
        val first = h.admit()
        assertTrue(h.binding.attach(send, first))

        val second = NativeTurnExchange.Admission(
            NativeTurnOwner(fence, send.operationToken, "different-stream-owner"),
            "stream-2",
        )
        val beforeRejected = h.repo.state
        assertFalse(h.binding.attach(send, second))
        assertEquals(beforeRejected, h.repo.state)
        assertEquals(2, h.repo.state.messages.size)
        assertEquals(send.operationToken, h.repo.state.composer.activeOperationToken)

        h.lane.runNext()
        h.lane.runNext()
        h.lane.runNext()
        val completed = h.repo.state
        assertEquals(2, completed.messages.size)
        assertEquals(1, completed.messages.count { it.role == MessageRole.USER })
        assertEquals(1, completed.messages.count { it.role == MessageRole.ASSISTANT })
        assertEquals("original", completed.messages.last().text)
        assertEquals(MessageStatus.COMPLETE, completed.messages.last().status)
        assertFalse(completed.composer.isSending)
        assertEquals("", completed.composer.draftText)
        h.binding.close()
    }

    @Test
    fun staleProjectionAllowsSameTokenRetryWithoutLettingLateFirstCallbackSettleIt() {
        val h = Harness(token("first") + end, repository())
        val first = h.admit()
        assertTrue(h.binding.attach(send, first))
        h.lane.runNext()
        val staleFirstCallback = h.lane.take()
        assertEquals(MessageStatus.STREAMING, h.repo.state.messages.last().status)

        assertTrue(h.repo.begin(StopIntent(fence, "stop-2", send.operationToken)))
        assertEquals(ApplyResult.APPLIED, h.repo.apply(StopSucceeded(fence, "stop-2", stopped = true)))
        assertEquals(MessageStatus.STOPPED, h.repo.state.messages.last().status)
        assertFalse(h.repo.state.composer.isSending)

        val retry = SendMessageIntent(fence, send.operationToken, "prompt")
        assertTrue(h.repo.begin(retry))
        val second = h.retryAdmission()
        assertNotEquals(first.owner.streamOwner, second.owner.streamOwner)
        assertTrue(h.binding.attach(retry, second))
        val afterRetry = h.repo.state
        val retryUserId = "turn-user-${second.owner.streamOwner}"
        val retryAssistantId = "turn-assistant-${second.owner.streamOwner}"
        assertEquals(1, afterRetry.messages.count { it.id == retryUserId })
        assertEquals(1, afterRetry.messages.count { it.id == retryAssistantId })
        assertEquals(MessageStatus.PENDING, afterRetry.messages.last().status)

        staleFirstCallback()
        assertEquals(afterRetry, h.repo.state)

        h.lane.runNext()
        h.lane.runNext()
        val completed = h.repo.state
        assertEquals(1, completed.messages.count { it.id == retryUserId })
        assertEquals(1, completed.messages.count { it.id == retryAssistantId })
        assertEquals(MessageStatus.COMPLETE, completed.messages.last().status)
        assertEquals("first", completed.messages.last().text)
        assertEquals(MessageStatus.STOPPED, completed.messages[1].status)
        assertFalse(completed.composer.isSending)
        h.binding.close()
    }

    @Test
    fun failedAndInterruptedRepliesStayFailuresAndPreserveDraft() {
        for ((terminal, expected) in listOf("error" to MessageStatus.FAILED, "cancel" to MessageStatus.STOPPED)) {
            val h = Harness(token("partial") + event(terminal), repository())
            val admission = h.admit()
            assertTrue(h.binding.attach(send, admission))
            h.lane.runNext()
            assertEquals("partial", h.repo.state.messages.last().text)
            h.lane.runNext()
            val state = h.repo.state
            assertEquals(expected, state.messages.last().status)
            assertEquals("partial", state.messages.last().text)
            assertEquals(2, state.messages.size)
            assertEquals("prompt", state.messages.first().text)
            assertEquals(MessageStatus.COMPLETE, state.messages.first().status)
            assertFalse(state.composer.isSending)
            assertNull(state.composer.activeOperationToken)
            assertEquals("prompt", state.composer.draftText)
            assertEquals(if (terminal == "cancel") "Reply interrupted" else "Reply failed", state.composer.error)
            assertEquals(
                if (expected == MessageStatus.FAILED) SessionStatus.ERROR else SessionStatus.READY,
                state.session?.status,
            )
            assertFalse(state.session?.running ?: true)
            assertNull(state.composer.attachmentOperation)
            assertTrue(state.composer.attachmentOperations.isEmpty())
            h.binding.close()
        }
    }

    @Test
    fun onlyTypedProviderAuthSettlesWithSafeGuidance() {
        val auth = "\"type\":\"auth_mismatch\""
        val details = "\"message\":\"synthetic message\",\"hint\":\"synthetic hint\",\"details\":\"synthetic details\""
        val session = """"session":{"session_id":"session","messages":[{"role":"assistant","content":"synthetic error"}]}"""
        val classified = HermesFeatureError(
            HermesErrorCode.PROVIDER_AUTHENTICATION,
            "Provider authentication failed. Check your provider settings and selected model.",
        )
        val generic = HermesFeatureError(HermesErrorCode.FAILED, "Reply failed")
        for ((terminal, expected) in listOf(
            event("apperror", "$auth,$details,$session,\"session_id\":\"session\"") to classified,
            event("apperror", "\"type\":\"unknown\",\"message\":\"AuthenticationError HTTP 401 auth_mismatch\"") to generic,
            event("apperror", "\"http_status\":401,\"error\":{\"type\":\"auth_mismatch\"}") to generic,
            event("apperror", "$auth,\"recovery_control\":true") to generic,
            event("apperror", "$auth,\"stream_id\":\"other\"") to generic,
            event("error", auth) to generic,
        )) {
            val h = Harness(terminal + end, repository())
            assertTrue(h.binding.attach(send, h.admit()))
            h.lane.runNext()
            val state = h.repo.state
            assertEquals(expected, state.lastError)
            assertEquals(expected.message, state.composer.error)
            assertEquals("", state.messages.last().text)
            assertEquals(MessageStatus.FAILED, state.messages.last().status)
            assertEquals(SessionStatus.ERROR, state.session?.status)
            assertFalse(state.session?.running ?: true)
            assertFalse(state.composer.isSending)
            assertNull(state.composer.activeOperationToken)
            assertEquals("prompt", state.composer.draftText)
            assertTrue(h.disconnected.await(3, TimeUnit.SECONDS))
            assertEquals(1, h.lane.accepted.get())
            assertEquals(1, h.streamRequests.get())
            assertEquals(0, h.cancelCalls.get())
            h.binding.close()
        }
    }

    @Test
    fun uncertainStopNeverSettlesOrClearsTheDraft() {
        val h = Harness(token("part") + done + end, repository())
        val admission = h.admit()
        assertTrue(h.binding.attach(send, admission))
        h.lane.runNext()
        assertTrue(h.binding.stopUncertain(StopIntent(fence, "stop-2", send.operationToken)))
        var state = h.repo.state
        assertEquals(SessionStatus.STOPPING, state.session?.status)
        assertTrue(state.session?.running ?: false)
        assertEquals(MessageStatus.STREAMING, state.messages.last().status)
        assertEquals("part", state.messages.last().text)
        assertEquals(2, state.messages.size)
        assertTrue(state.composer.isSending)
        assertEquals("prompt", state.composer.draftText)

        val beforeRejected = h.repo.state
        assertFalse(h.binding.stopUncertain(StopIntent(fence, "stop-3")))
        assertFalse(h.binding.stopUncertain(StopIntent(fence, "stop-4", "other-send")))
        assertFalse(h.binding.stopUncertain(StopIntent(fence.copy(generation = 7L), "stop-5", send.operationToken)))
        assertEquals(beforeRejected, h.repo.state)

        h.lane.runNext() // Done keeps the partial reply running and unsettled.
        state = h.repo.state
        assertEquals(MessageStatus.STREAMING, state.messages.last().status)
        assertTrue(state.composer.isSending)
        assertEquals("prompt", state.composer.draftText)
        assertEquals(SessionStatus.STOPPING, state.session?.status)

        h.lane.runNext() // Definitive completion settles once.
        state = h.repo.state
        assertEquals(MessageStatus.COMPLETE, state.messages.last().status)
        assertEquals("part", state.messages.last().text)
        assertEquals(2, state.messages.size)
        assertFalse(state.composer.isSending)
        assertEquals("", state.composer.draftText)
        h.binding.close()
    }

    @Test
    fun failedSendStopCannotFollowRetry() {
        val h = Harness(token("part") + event("error"), repository())
        val admission = h.admit()
        assertTrue(h.repo.begin(StopIntent(fence, "stop-2", send.operationToken)))
        assertTrue(h.binding.attach(send, admission))
        h.lane.runNext()
        h.lane.runNext()
        val failed = h.repo.state
        assertEquals(MessageStatus.FAILED, failed.messages.last().status)
        assertEquals("part", failed.messages.last().text)
        assertEquals("prompt", failed.composer.draftText)
        assertFalse(failed.composer.isSending)

        val retry = SendMessageIntent(fence, send.operationToken, "prompt")
        assertTrue(h.repo.begin(retry))
        val retryState = h.repo.state
        assertTrue(retryState.composer.isSending)
        assertEquals(send.operationToken, retryState.composer.activeOperationToken)
        assertEquals("prompt", retryState.composer.draftText)
        assertEquals(ApplyResult.REJECTED, h.repo.apply(StopSucceeded(fence, "stop-2", stopped = true)))
        assertEquals(retryState, h.repo.state)
        assertEquals(MessageStatus.FAILED, h.repo.state.messages.last().status)
        assertEquals(2, h.repo.state.messages.size)
        h.binding.close()
    }

    @Test
    fun tokenOnlyStopResultIsRejected() {
        val custody = AttachmentOperationBinding(fence.sessionId, "custody", "attachment-id")
        val h = Harness(
            stream = end,
            repo = repository(
                ComposerState(
                    draftText = "prompt",
                    attachmentOperation = custody,
                    attachmentOperations = listOf(custody),
                ),
            ),
        )
        val before = h.repo.state
        assertTrue(h.repo.begin(StopIntent(fence, "stop-only")))
        val during = h.repo.state
        assertEquals(before.messages, during.messages)
        assertEquals(ApplyResult.REJECTED, h.repo.apply(StopSucceeded(fence, "stop-only", stopped = true)))
        assertEquals(during, h.repo.state)
        val error = HermesFeatureError(HermesErrorCode.FAILED, "unexpected")
        assertEquals(ApplyResult.REJECTED, h.repo.apply(StopFailed(fence, "stop-only", error)))
        assertEquals(during, h.repo.state)
        assertEquals(custody, h.repo.state.composer.attachmentOperation)
        assertEquals(listOf(custody), h.repo.state.composer.attachmentOperations)
        assertEquals("prompt", h.repo.state.composer.draftText)
        assertTrue(h.repo.state.messages.isEmpty())
        h.binding.close()
    }

    @Test
    fun attachmentCustodyBlocksProjectionWithoutClearing() {
        val custody = AttachmentOperationBinding(fence.sessionId, "custody", "attachment-id")
        val h = Harness(
            stream = token("late") + end,
            repo = repository(
                ComposerState(
                    draftText = "prompt",
                    attachmentOperation = custody,
                    attachmentOperations = listOf(custody),
                ),
            ),
        )
        val admission = h.admit()
        assertFalse(h.binding.attach(send, admission))
        val state = h.repo.state
        assertTrue(state.messages.isEmpty())
        assertTrue(state.composer.isSending)
        assertEquals("prompt", state.composer.draftText)
        assertEquals(custody, state.composer.attachmentOperation)
        assertEquals(listOf(custody), state.composer.attachmentOperations)
        assertEquals(0, h.streamRequests.get())
        h.binding.close()
    }

    @Test
    fun acknowledgedStopRetiresLateTerminalWithoutDuplicate() {
        val h = Harness(token("part") + event("cancel"), repository())
        val admission = h.admit()
        assertTrue(h.binding.attach(send, admission))
        h.lane.runNext()
        assertEquals("part", h.repo.state.messages.last().text)
        assertTrue(h.repo.begin(StopIntent(fence, "stop-2", send.operationToken)))
        assertEquals(ApplyResult.APPLIED, h.repo.apply(StopSucceeded(fence, "stop-2", stopped = true)))
        val stopped = h.repo.state
        assertEquals(MessageStatus.STOPPED, stopped.messages.last().status)
        assertEquals("part", stopped.messages.last().text)
        assertFalse(stopped.composer.isSending)
        h.lane.runNext() // The late cancel callback is fenced by the retired handle.
        assertEquals(stopped, h.repo.state)
        assertEquals(2, h.repo.state.messages.size)
        assertEquals(0, h.cancelCalls.get())
        h.binding.close()
    }

    @Test
    fun lateCallbacksAfterCloseOrReplacementAreFencedLocally() {
        val closed = Harness(token("one") + token("two") + end, repository())
        val closeAdmission = closed.admit()
        assertTrue(closed.binding.attach(send, closeAdmission))
        val queuedAfterClose = closed.lane.take()
        closed.binding.close()
        closed.binding.close()
        queuedAfterClose()
        val closedState = closed.repo.state
        assertEquals(2, closedState.messages.size)
        assertEquals("", closedState.messages.last().text)
        assertEquals(MessageStatus.PENDING, closedState.messages.last().status)
        assertTrue(closedState.composer.isSending)
        assertEquals("prompt", closedState.composer.draftText)
        assertEquals(send.operationToken, closedState.composer.activeOperationToken)
        assertEquals(0, closed.cancelCalls.get())
        assertEquals(1, closed.streamRequests.get())
        assertTrue(closed.disconnected.await(3, TimeUnit.SECONDS))

        val replaced = Harness(token("old") + token("late") + end, repository())
        val replaceAdmission = replaced.admit()
        assertTrue(replaced.binding.attach(send, replaceAdmission))
        val queuedAfterReplace = replaced.lane.take()
        val newFence = replaced.repo.replaceSession("replacement")
        assertTrue(replaced.repo.begin(SendMessageIntent(newFence, send.operationToken, "new prompt")))
        val before = replaced.repo.state
        queuedAfterReplace()
        assertEquals(before, replaced.repo.state)
        assertTrue(before.messages.isEmpty())
        assertTrue(before.composer.isSending)
        assertEquals(send.operationToken, before.composer.activeOperationToken)
        assertEquals("", before.composer.draftText)
        assertEquals(0, replaced.cancelCalls.get())
        replaced.binding.close()
    }

    @Test
    fun terminalClearanceRequiresTheOriginalEditEvenForEqualText() {
        for (editAt in listOf("none", "starting", "streaming")) {
            val repo = repository()
            val coordinator = repo.attachmentOwner.coordinator
            coordinator.editedText = send.text
            assertTrue(repo.begin(send))
            fun retype() {
                coordinator.editedText = ""
                coordinator.editedText = send.text
            }
            if (editAt == "starting") retype()
            val owner = NativeTurnOwner(fence, send.operationToken, "stream-owner")
            val handle = requireNotNull(repo.prepareTurn(send, owner.streamOwner))
            fun state(turn: NativeTurn) = NativeTurnState(
                fence = fence, operationToken = send.operationToken, streamOwner = owner.streamOwner,
                assistant = turn.assistant, running = turn.running, sessionStatus = turn.sessionStatus,
            )
            val pending = NativeTurn.pending(owner, handle.assistantMessageId)
            assertTrue(handle.project(state(pending)))
            if (editAt == "streaming") retype()
            val completed = pending.reduce(owner, NativeTurnEvent.Completed("final"))
            assertEquals(ApplyResult.APPLIED, handle.settle(state(completed)))
            assertEquals(if (editAt == "none") "" else send.text, coordinator.draftText(repo.state.composer))
        }
    }

    @Test
    fun duplicateTerminalAndLateHandleCannotSettleRetry() {
        val repo = repository()
        assertTrue(repo.begin(send))
        val turns = repo as NativeTurnRepository
        val owner = NativeTurnOwner(fence, send.operationToken, "stream-owner")
        val handle = requireNotNull(turns.prepareTurn(send, owner.streamOwner))
        fun state(turn: NativeTurn) = NativeTurnState(
            fence = turn.owner.fence,
            operationToken = turn.owner.operationToken,
            streamOwner = turn.owner.streamOwner,
            assistant = turn.assistant,
            running = turn.running,
            sessionStatus = turn.sessionStatus,
        )
        val pending = NativeTurn.pending(owner, handle.assistantMessageId)
        assertTrue(handle.project(state(pending)))
        val completed = pending.reduce(owner, NativeTurnEvent.Completed("final"))
        assertEquals(ApplyResult.APPLIED, handle.settle(state(completed)))
        val snapshot = repo.state
        assertEquals(2, snapshot.messages.size)
        assertEquals(1, snapshot.messages.count { it.role == MessageRole.ASSISTANT })
        assertEquals("final", snapshot.messages.last().text)
        assertEquals(MessageStatus.COMPLETE, snapshot.messages.last().status)
        assertFalse(snapshot.composer.isSending)
        assertEquals("", snapshot.composer.draftText)

        assertEquals(ApplyResult.REJECTED, handle.settle(state(completed)))
        assertEquals(snapshot, repo.state)

        val retry = SendMessageIntent(fence, send.operationToken, "prompt")
        assertTrue(repo.begin(retry))
        val retryState = repo.state
        assertEquals(ApplyResult.REJECTED, handle.settle(state(completed)))
        val failed = pending.reduce(owner, NativeTurnEvent.Failed)
        assertEquals(ApplyResult.REJECTED, handle.settle(state(failed)))
        assertEquals(retryState, repo.state)
        assertTrue(retryState.composer.isSending)
        assertEquals(send.operationToken, retryState.composer.activeOperationToken)
        assertEquals(2, retryState.messages.size)
    }
}
