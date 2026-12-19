package io.github.hermesandroid

import io.github.hermesandroid.NativeTurnExchange.Admission
import io.github.hermesandroid.NativeTurnExchange.NotDispatched
import io.github.hermesandroid.NativeTurnExchange.StopAcknowledged
import io.github.hermesandroid.NativeTurnExchange.StopDeclined
import io.github.hermesandroid.NativeTurnExchange.Uncertain
import io.github.hermesandroid.ui.AttachmentOperationBinding
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.StopIntent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketAddress
import java.net.SocketTimeoutException
import java.net.URL
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger

class NativeTurnExchangeTest {
    private val fence = SessionFence("selected", 3L)
    private val send = SendMessageIntent(fence, "send-1", "\tfirst\n\"second\"\\界")
    private val stop = StopIntent(fence, "stop-2", send.operationToken)
    private val streamId = "one/&+?"
    private val csrf = UUID.randomUUID().toString()
    private val admitted = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, port = 8123, pid = 43, startedAt = 1L,
        payloadId = "revision", runtimeJobId = "runtime", token = UUID.randomUUID().toString(),
        webCookie = "hermes_session=${UUID.randomUUID()}; Path=/",
    )
    @Volatile private var live = admitted
    @Volatile private var selected = fence
    @Volatile private var activeSend = send.operationToken
    @Volatile private var activeStop = stop.operationToken
    private val calls = CopyOnWriteArrayList<Connection>()
    private val posts = AtomicInteger()
    private val cancels = AtomicInteger()
    private val sockets = CopyOnWriteArrayList<CancelSocket>()
    private var response = framed(cancellation())
    private var onConnect: () -> Unit = {}
    private var afterWrite: () -> Unit = {}

    private fun framed(body: String) = "HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n" +
        "Content-Length: ${body.encodeToByteArray().size}\r\n\r\n$body"

    private inner class CancelSocket : Socket() {
        val sent = object : ByteArrayOutputStream() {
            override fun write(bytes: ByteArray, off: Int, len: Int) {
                cancels.incrementAndGet()
                super.write(bytes, off, len)
                afterWrite()
            }
        }
        var closedByCall = false
        override fun connect(endpoint: SocketAddress, timeout: Int) {
            val address = endpoint as InetSocketAddress
            check(address.address.hostAddress == "127.0.0.1" && address.port == admitted.port && timeout > 0)
            onConnect()
        }
        override fun setSoTimeout(timeout: Int) { check(timeout > 0) }
        override fun getOutputStream(): OutputStream = sent
        override fun getInputStream(): InputStream = response.byteInputStream().also {
            // Any internal retry of the lost-header case would see an apparently valid reply.
            if (response.isEmpty()) response = framed(cancellation())
        }
        override fun close() { closedByCall = true }
    }

    private inner class Connection(address: URL) : HttpURLConnection(address) {
        val root = address.path == "/"
        val sent = ByteArrayOutputStream()
        var code = 200
        var declared: String? = null
        var bytes = when {
            root -> "csrfToken: '$csrf'"
            else -> admission()
        }.encodeToByteArray()
        var beforeStatus: () -> Unit = {}
        var closed = false
        override fun connect() = error("No real connection")
        override fun usingProxy() = false
        override fun disconnect() { closed = true }
        override fun getContentType() = if (root) "text/html" else "application/json; charset=utf-8"
        override fun getHeaderField(name: String?): String? = if (name == "Content-Length") declared else null
        override fun getOutputStream(): OutputStream {
            posts.incrementAndGet()
            return sent
        }
        override fun getResponseCode(): Int {
            beforeStatus()
            return code
        }
        override fun getInputStream(): InputStream = bytes.inputStream()
    }

    private fun admission(session: String = fence.sessionId, id: String = streamId) =
        """{"session_id":"$session","stream_id":"$id"}"""

    private fun cancellation(id: String = streamId, accepted: String = "true", ok: String = "true") =
        """{"stream_id":"$id","ok":$ok,"cancelled":$accepted}"""

    private fun exchange(worker: Boolean = true, configure: Connection.() -> Unit = {}) = NativeTurnExchange(
        ownsSend = { f, token -> selected == f && activeSend == token },
        ownsStop = { it.fence == selected && it.operationToken == activeStop },
        admitted = admitted, runtime = { live }, onWorker = { worker },
        timeoutMillis = 20_000L, cancelSocket = { CancelSocket().also { sockets.add(it) } },
        open = { endpoint -> Connection(endpoint).apply(configure).also { calls.add(it) } },
    )

    @Test fun admissionBindsReaderAndMatchingStopOnlyAcknowledges() {
        val wire = exchange()
        val start = wire.start(send)
        assertEquals(fence, start.fence)
        assertEquals(send.operationToken, start.operationToken)
        val handle = start.outcome as Admission
        assertEquals(fence, handle.owner.fence)
        assertEquals(send.operationToken, handle.owner.operationToken)
        assertEquals(streamId, handle.streamId)
        assertTrue(handle.owner.streamOwner != streamId)
        val pending = NativeTurn.pending(handle.owner, "assistant")
        val reader = requireNotNull(wire.stream(handle))
        val receipt = wire.stop(stop, handle)
        assertEquals(stop.operationToken, receipt.operationToken)
        assertEquals(fence, receipt.fence)
        assertSame(StopAcknowledged, receipt.outcome)
        assertTrue(pending.running)
        assertNotNull(wire.stream(handle))
        reader.close()
        assertSame(NotDispatched, wire.start(send).outcome)
        assertSame(NotDispatched, wire.stop(stop, handle).outcome)
        assertEquals(1, posts.get())
        assertEquals(1, cancels.get())
        assertEquals(listOf("GET", "POST"), calls.map { it.requestMethod })
        assertEquals(listOf("/", "/api/chat/start"), calls.map { it.url.file })
        assertTrue(sockets.single().closedByCall)
        val lines = sockets.single().sent.toString("UTF-8").split("\r\n")
        assertTrue(lines.first() == "GET /api/chat/cancel?stream_id=one%2F%26%2B%3F HTTP/1.1")
        assertTrue("Host: 127.0.0.1:8123" in lines && "Connection: close" in lines)
        assertTrue("Cookie: ${admitted.webCookie.substringBefore(';')}" in lines)
        assertTrue("X-Hermes-Session-Token: ${admitted.token}" in lines)
        assertTrue("Origin: http://127.0.0.1:8123" in lines && "Referer: http://127.0.0.1:8123/" in lines)
        for (call in calls) {
            assertEquals("127.0.0.1", call.url.host)
            assertEquals(admitted.port, call.url.port)
            assertTrue(call.closed && call.readTimeout > 0 && call.connectTimeout > 0)
            assertFalse(call.instanceFollowRedirects || call.useCaches)
            assertTrue(call.getRequestProperty("Cookie") == admitted.webCookie.substringBefore(';'))
            assertTrue(call.getRequestProperty("X-Hermes-Session-Token") == admitted.token)
            assertTrue(call.getRequestProperty("Origin") == "http://127.0.0.1:8123")
        }
        assertTrue(calls[1].getRequestProperty("X-Hermes-CSRF-Token") == csrf)
        val fields = SessionJson(calls[1].sent.toString("UTF-8")).parse() as Map<*, *>
        assertTrue(fields.size == 2 && fields["session_id"] == fence.sessionId && fields["message"] == send.text)
    }

    @Test fun invalidOrUnownedInputNeverOpensTransport() {
        val binding = AttachmentOperationBinding(fence.sessionId, send.operationToken)
        assertSame(NotDispatched, exchange().start(send.copy(attachmentOperation = binding)).outcome)
        assertSame(NotDispatched, exchange(false).start(send).outcome)
        assertSame(NotDispatched, exchange().start(send.copy(text = "x".repeat(131073))).outcome)
        assertSame(NotDispatched, exchange().start(send.copy(text = "\uD800")).outcome)
        assertSame(NotDispatched, exchange().start(send.copy(operationToken = "old")).outcome)
        assertSame(NotDispatched, exchange().start(send.copy(fence = fence.copy(generation = 4))).outcome)
        live = admitted.copy(startedAt = 2)
        assertSame(NotDispatched, exchange().start(send).outcome)
        assertTrue(calls.isEmpty())
    }

    @Test fun staleOrForeignHandleCannotCancel() {
        val wire = exchange()
        val handle = wire.start(send).outcome as Admission
        val other = exchange()
        val otherHandle = other.start(send).outcome as Admission
        assertNull(other.stream(handle))
        assertSame(NotDispatched, wire.stop(stop, otherHandle).outcome)
        assertSame(NotDispatched, wire.stop(stop.copy(targetOperationToken = null), handle).outcome)
        assertSame(NotDispatched, wire.stop(stop.copy(targetOperationToken = "next"), handle).outcome)
        assertSame(NotDispatched, wire.stop(stop.copy(operationToken = "retired"), handle).outcome)
        assertSame(NotDispatched, wire.stop(stop.copy(fence = fence.copy(generation = 4)), handle).outcome)
        activeSend = "replacement"
        assertNull(wire.stream(handle))
        assertSame(NotDispatched, wire.stop(stop, handle).outcome)
        activeSend = send.operationToken
        live = admitted.copy(runtimeJobId = "restarted")
        assertSame(NotDispatched, wire.stop(stop, handle).outcome)
        assertEquals(0, cancels.get())
        assertEquals(4, calls.size)
    }

    @Test fun conflictingOrMissingIdentityCannotAdmitOrResend() {
        for (invalid in listOf(
            admission(session = "other"), admission(id = " "), "{}", """{"status":"suppressed"}""",
            """{"session_id":"selected","stream_id":1}""",
            """{"session_id":"selected","stream_id":"a","stream_id":"b"}""",
            admission().dropLast(1) + ",\"run_id\":\"other\"}", admission(id = csrf),
        )) {
            val before = posts.get()
            val wire = exchange { if (!root) bytes = invalid.encodeToByteArray() }
            assertSame(Uncertain, wire.start(send).outcome)
            assertSame(NotDispatched, wire.start(send).outcome)
            assertEquals(before + 1, posts.get())
        }
    }

    @Test fun lostHeadersNeverReplayCancel() {
        response = ""
        val wire = exchange()
        val handle = wire.start(send).outcome as Admission
        assertSame(Uncertain, wire.stop(stop, handle).outcome)
        assertTrue(response.isNotEmpty())
        assertSame(NotDispatched, wire.stop(stop, handle).outcome)
        assertEquals(1, sockets.size)
        assertEquals(1, cancels.get())
        assertTrue(sockets.single().closedByCall)
        assertEquals(2, calls.size)
    }

    @Test fun staleAfterConnectDoesNotWrite() {
        onConnect = { activeStop = "retired" }
        val wire = exchange()
        val handle = wire.start(send).outcome as Admission
        assertSame(NotDispatched, wire.stop(stop, handle).outcome)
        assertEquals(0, cancels.get())
        assertTrue(sockets.single().closedByCall)
    }

    @Test fun ambiguousFramingOrRedirectCannotAcknowledge() {
        val ok = framed(cancellation())
        for (bad in listOf(ok.dropLast(1), ok + "x", ok.replace("200 OK", "307 Redirect"),
            ok.replace("200 OK", "2000 OK"), ok.replace("200 OK", "200 " + "a".repeat(32768)),
            ok.replace("Content-Length: ", "Content-Length: 65537"),
            ok.replace("Content-Length:", "Content-Length: 1\r\nContent-Length:"),
            ok.replace("Content-Length:", "Transfer-Encoding: chunked\r\nContent-Length:"),
            ok.replace("application/json", "text/html"), ok.replace("\r\n", "\n"))) {
            response = bad
            val wire = exchange()
            val handle = wire.start(send).outcome as Admission
            val before = cancels.get()
            assertSame(Uncertain, wire.stop(stop, handle).outcome)
            assertEquals(before + 1, cancels.get())
            assertTrue(sockets.last().closedByCall)
        }
    }

    @Test fun declinedStopAllowsOnlyFreshOwnedCancellationOnTheSameStream() {
        val wire = exchange()
        val handle = wire.start(send).outcome as Admission
        response = framed(cancellation(accepted = "false"))
        assertSame(StopDeclined, wire.stop(stop, handle).outcome)
        assertSame(NotDispatched, wire.stop(stop, handle).outcome)
        val retry = stop.copy(operationToken = "stop-3")
        assertSame(NotDispatched, wire.stop(retry, handle).outcome)
        assertEquals(1, cancels.get())
        activeStop = retry.operationToken
        response = framed(cancellation())
        assertSame(StopAcknowledged, wire.stop(retry, handle).outcome)
        activeStop = "stop-4"
        assertSame(NotDispatched, wire.stop(stop.copy(operationToken = activeStop), handle).outcome)
        assertEquals(2, cancels.get())
        assertEquals(1, posts.get())
    }

    @Test fun malformedOrNegativeCancellationIsNotAcknowledgement() {
        val negative = cancellation(accepted = "false")
        for (reply in listOf(negative, cancellation(id = "wrong"), cancellation(ok = "false"),
            cancellation(accepted = "\"true\""), "{}", "{")) {
            val before = cancels.get()
            response = framed(reply)
            val wire = exchange()
            val handle = wire.start(send).outcome as Admission
            val expected = if (reply == negative) StopDeclined else Uncertain
            assertSame(expected, wire.stop(stop, handle).outcome)
            assertSame(NotDispatched, wire.stop(stop, handle).outcome)
            assertEquals(before + 1, cancels.get())
        }
    }

    @Test fun timeoutAndOwnershipLossRespectDispatchBoundary() {
        val stale = exchange { if (root) beforeStatus = { selected = fence.copy(generation = 4) } }
        assertSame(NotDispatched, stale.start(send).outcome)
        assertEquals(0, posts.get())
        selected = fence
        val lost = exchange { if (!root) beforeStatus = { throw SocketTimeoutException() } }
        assertSame(Uncertain, lost.start(send).outcome)
        assertSame(NotDispatched, lost.start(send).outcome)
        assertEquals(1, posts.get())
        afterWrite = { activeStop = "later" }
        val wire = exchange()
        val handle = wire.start(send).outcome as Admission
        assertSame(Uncertain, wire.stop(stop, handle).outcome)
        assertSame(NotDispatched, wire.stop(stop.copy(operationToken = activeStop), handle).outcome)
        assertEquals(1, cancels.get())
        assertTrue(calls.all { it.closed })
    }

    @Test fun redirectsAndInvalidResponseBoundsFailClosed() {
        assertSame(NotDispatched, exchange { if (root) code = 302 }.start(send).outcome)
        assertSame(Uncertain, exchange { if (!root) code = 307 }.start(send).outcome)
        assertSame(Uncertain, exchange { if (!root) declared = "65537" }.start(send).outcome)
        assertSame(Uncertain, exchange { if (!root) bytes = ByteArray(65537) }.start(send).outcome)
        assertSame(Uncertain, exchange { if (!root) bytes = byteArrayOf(-1) }.start(send).outcome)
        assertEquals(4, posts.get())
        assertTrue(calls.all { it.closed })
    }
}
