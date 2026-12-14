package io.github.hermesandroid

import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadFailed
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** In-memory HTTP fixtures; no service, socket or Android framework calls. */
class NativeSessionReaderTest {
    private val admitted = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, startedAt = 500L, runtimeJobId = "job-a", pid = 33,
        port = 19123, token = "fixture-token", webCookie = "hermes_session=fixture-cookie; Path=/; HttpOnly",
    )
    private var live = admitted
    private val intent = ReadSessionIntent(SessionFence("sid-1", 7L), "read-one")
    private val requests = mutableListOf<Reply>()

    private open class Reply(url: URL, val body: ByteArray, val code: Int) : HttpURLConnection(url) {
        var mediaType = "application/json; charset=utf-8"
        var length: String? = null
        var bodyOpened = false
        var closed = false
        override fun connect() = error("No real HTTP")
        override fun disconnect() { closed = true }
        override fun usingProxy() = false
        override fun getResponseCode() = code
        override fun getContentType() = mediaType
        override fun getHeaderField(name: String?): String? = if (name == "Content-Length") length else null
        override fun getInputStream(): InputStream {
            bodyOpened = true
            return body.inputStream()
        }
    }

    private fun reader(
        json: String,
        code: Int = 200,
        bytes: ByteArray = json.toByteArray(),
        configure: (Reply) -> Unit = {},
    ) = NativeSessionReader(admitted, { live }) { url ->
        Reply(url, bytes, code).also { reply ->
            requests.add(reply)
            configure(reply)
        }
    }

    private fun assertFailure(reader: NativeSessionReader): SessionReadFailed {
        val failed = reader.readSession(intent) as SessionReadFailed
        assertSame(intent.fence, failed.fence)
        assertEquals(intent.operationToken, failed.operationToken)
        assertFalse(failed.toString().contains("fixture-"))
        return failed
    }

    @Test
    fun listsEveryRowInOrderAndDistinguishesEmptyFromFailure() {
        val result = reader(ROWS).listSessions() as NativeSessionListResult.Loaded
        assertEquals(listOf(
            NativeSessionRow("sid-1", "Pinned title", "Pinned preview"),
            NativeSessionRow("sid-2", "Second", "Other preview"),
        ), result.rows)
        val request = requests.single()
        assertEquals("http://127.0.0.1:19123/api/sessions", request.url.toString())
        assertEquals("GET", request.requestMethod)
        assertEquals("hermes_session=fixture-cookie", request.getRequestProperty("Cookie"))
        assertEquals(admitted.token, request.getRequestProperty("X-Hermes-Session-Token"))
        assertEquals("http://127.0.0.1:19123", request.getRequestProperty("Origin"))
        assertEquals("http://127.0.0.1:19123/", request.getRequestProperty("Referer"))
        assertFalse(request.instanceFollowRedirects)
        assertFalse(request.useCaches)
        assertTrue(request.connectTimeout > 0 && request.readTimeout > 0 && request.closed)
        assertTrue((reader(EMPTY).listSessions() as NativeSessionListResult.Loaded).rows.isEmpty())
        for (body in listOf(
            "{}", "[]", """{"sessions":null}""", """{"sessions":{},"error":"bad"}""",
            """{"sessions":[{"id":"ok"},null]}""", """{"sessions":[{"id":"  "}]}""",
            """{"sessions":[{"id":"a"},{"session_id":"a"}]}""", """{"sessions":[{"id":1}]}""",
            """{"sessions":[{"id":"x","session_id":"y"}]}""", """{"sessions":[{"id":"x","title":3}]}""",
            """{"sessions":[],"error":"fixture-token"}""", """{"sessions":[{"id":"a","preview":"fixture-cookie"}]}""",
        )) {
            val failure = reader(body).listSessions() as NativeSessionListResult.Failed
            assertFalse(failure.toString().contains("fixture-"))
        }
    }

    @Test
    fun projectsFencedVisibleTextWithoutInventingInventoryOrExposingMetadata() {
        val result = reader(HISTORY).readSession(intent) as SessionReadSucceeded
        assertSame(intent.fence, result.fence)
        assertEquals(intent.operationToken, result.operationToken)
        val snapshot = result.snapshot
        assertSame(intent.fence, snapshot.session.fence)
        assertEquals("Conversation", snapshot.session.title)
        assertEquals("work", snapshot.session.profileId)
        assertEquals(SessionStatus.READY, snapshot.session.status)
        assertEquals(listOf(MessageRole.USER, MessageRole.ASSISTANT), snapshot.messages.map { it.role })
        assertEquals(listOf("Hello", "Reply\n二"), snapshot.messages.map { it.text })
        assertEquals(2, snapshot.messages.distinctBy { it.id }.size)
        assertEquals(ModelInventoryState(), snapshot.models)
        assertFalse(result.toString().contains("fixture-"))
        assertEquals("/api/session?session_id=sid-1&messages=1", requests.single().url.file)
        assertEquals("hermes_session=fixture-cookie", requests.single().getRequestProperty("Cookie"))
    }

    @Test
    fun supportsFlatEmptyHistoryAndEncodesTheExactIdentity() {
        val special = ReadSessionIntent(SessionFence("a&b=+/?", 10L), "read-two")
        val result = reader("""{"id":"a&b=+/?","messages":[],"active_stream_id":"active"}""")
            .readSession(special) as SessionReadSucceeded
        assertEquals("/api/session?session_id=a%26b%3D%2B%2F%3F&messages=1", requests.single().url.file)
        assertTrue(result.snapshot.messages.isEmpty())
        assertTrue(result.snapshot.session.running)
        assertEquals(SessionStatus.RUNNING, result.snapshot.session.status)
    }

    @Test
    fun rejectsMissingConflictingOrWrongSessionIdentity() {
        for (body in listOf(
            """{"session":{"messages":[]}}""", """{"session_id":null,"id":"sid-1","messages":[]}""",
            """{"session_id":"sid-1","session":{"id":"other","messages":[]}}""",
            """{"session_id":"other","session":{"id":"sid-1","messages":[]}}""",
            """{"session_id":"sid-1","id":"other","messages":[]}""",
            """{"id":"sid-1","messages":[{"session_id":"other","role":"user","content":"hello"}]}""",
            """{"session_id":"other","session\u005fid":"sid-1","messages":[]}""",
        )) assertFailure(reader(body))
        assertEquals(HermesErrorCode.STALE_RESULT, assertFailure(reader(WRONG)).error.code)
    }

    @Test
    fun rejectsMalformedOrPartialDataRatherThanReturningEmptyHistory() {
        for (body in listOf(
            "", "{", "$HISTORY junk", """{"id":"sid-1","messages":[],}""",
            """{"id":"sid-1","messages":[],"ok":false}""", """{"session":null}""",
            """{"session_id":"sid-1"}""", """{"id":"sid-1","messages":null}""",
            """{"id":"sid-1","messages":[{"role":"assistant","content":"ok"},{}]}""",
            """{"id":"sid-1","messages":[{"role":"user","content":{"key":"fixture-token"}}]}""",
            """{"id":"sid-1","messages":[{"role":"user","content":"fixture-\u0063ookie"}]}""",
            """{"id":"sid-1","title":"fixture-token","messages":[]}""",
            """{"id":"sid-1","messages":[{"role":"other","text":"unknown"}]}""",
            """{"id":"sid-1","messages":[],"title":"\uD800"}""",
            """{"id":"sid-1","messages":[],"x":${"[".repeat(40)}0${"]".repeat(40)}}""",
            HISTORY + " ".repeat(2 * 1024 * 1024),
        )) assertFailure(reader(body))
        assertFailure(reader(HISTORY, bytes = HISTORY.toByteArray() + 0xff.toByte()))
        assertFailure(reader(HISTORY) { it.length = "90000" })
        assertFailure(reader(HISTORY) { it.mediaType = "text/html" })
        assertTrue(requests.all { it.closed })
    }

    @Test
    fun deniesAuthenticationRedirectAndTransportFailuresWithoutBodyOrDiagnostics() {
        for (code in listOf(204, 206, 302, 401, 403, 404, 500)) {
            assertFailure(reader(HISTORY, code))
            assertTrue(reader(EMPTY, code).listSessions() is NativeSessionListResult.Failed)
        }
        assertTrue(requests.all { !it.bodyOpened && it.closed })
        val broken = NativeSessionReader(admitted, { live }) { throw IOException("fixture-token fixture-cookie") }
        assertFailure(broken)
        val failed = broken.listSessions() as NativeSessionListResult.Failed
        assertFalse(failed.toString().contains("fixture-"))
    }

    @Test
    fun slowHeadersAndDisconnectCannotHoldEitherCallerPastTheDeadline() {
        for (listing in listOf(true, false)) {
            val headers = CountDownLatch(1)
            val disconnecting = CountDownLatch(1)
            val release = CountDownLatch(1)
            val bytes = (if (listing) ROWS else HISTORY).toByteArray()
            val slow = NativeSessionReader(admitted, { live }, requestTimeoutMillis = 500L) { url ->
                object : Reply(url, bytes, 200) {
                    override fun getResponseCode(): Int {
                        headers.countDown()
                        release.await(5, TimeUnit.SECONDS)
                        return super.getResponseCode()
                    }

                    override fun disconnect() {
                        disconnecting.countDown()
                        release.await(5, TimeUnit.SECONDS)
                        super.disconnect()
                    }
                }
            }
            try {
                val start = System.nanoTime()
                val error = if (listing) {
                    (slow.listSessions() as NativeSessionListResult.Failed).error
                } else assertFailure(slow).error
                val elapsed = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - start)
                assertEquals(HermesErrorCode.FAILED, error.code)
                assertEquals(0L, headers.count)
                assertTrue(elapsed in 400L..3_000L)
                assertTrue(disconnecting.await(1, TimeUnit.SECONDS))
            } finally {
                release.countDown()
            }
        }
    }

    @Test
    fun blockedProjectionCannotHoldEitherCallerOrReturnLateSuccess() {
        for (listing in listOf(true, false)) {
            val projecting = CountDownLatch(1)
            val release = CountDownLatch(1)
            val exited = CountDownLatch(1)
            val bytes = (if (listing) ROWS else HISTORY).toByteArray()
            var reply: Reply? = null
            val slow = NativeSessionReader(admitted, {
                // Stall the final projection fence after decoding and mapping a valid response.
                if (reply?.closed == true) {
                    projecting.countDown()
                    release.await(5, TimeUnit.SECONDS)
                    exited.countDown()
                }
                live
            }, requestTimeoutMillis = 500L) { url -> Reply(url, bytes, 200).also { reply = it } }
            try {
                val start = System.nanoTime()
                val error = if (listing) {
                    (slow.listSessions() as NativeSessionListResult.Failed).error
                } else assertFailure(slow).error
                val elapsed = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - start)
                assertEquals(HermesErrorCode.FAILED, error.code)
                assertEquals(0L, projecting.count)
                assertEquals(1L, exited.count)
                assertTrue(elapsed in 400L..3_000L)
            } finally {
                release.countDown()
            }
            assertTrue(exited.await(1, TimeUnit.SECONDS))
        }
    }

    @Test
    fun doesNotOpenOnUnavailableOrReplacedRuntime() {
        for (bad in listOf(
            admitted.copy(phase = HermesRuntime.Phase.STOPPED), admitted.copy(port = 65536),
            admitted.copy(webCookie = ""), admitted.copy(token = ""), admitted.copy(startedAt = 0),
        )) {
            val unavailable = NativeSessionReader(bad, { bad }) { throw AssertionError("Unexpected HTTP") }
            assertFailure(unavailable)
            assertTrue(unavailable.listSessions() is NativeSessionListResult.Failed)
        }
        val bound = reader(HISTORY)
        live = admitted.copy(startedAt = 501L)
        assertEquals(HermesErrorCode.STALE_RESULT, assertFailure(bound).error.code)
        assertTrue(requests.isEmpty())
    }

    @Test
    fun fencesBothResultsEvenIfTheRuntimeChangesAtDisconnect() {
        for (changed in listOf(
            admitted.copy(startedAt = 501L), admitted.copy(runtimeJobId = "job-b"),
            admitted.copy(token = "rotated"), admitted.copy(webCookie = "hermes_session=rotated"),
            admitted.copy(phase = HermesRuntime.Phase.STOPPING), admitted.copy(port = 19124),
        )) {
            live = admitted
            fun bound(body: String) = NativeSessionReader(admitted, {
                if (requests.lastOrNull()?.closed == true) changed else live
            }) { url -> Reply(url, body.toByteArray(), 200).also { requests.add(it) } }
            requests.clear()
            assertEquals(HermesErrorCode.STALE_RESULT, assertFailure(bound(HISTORY)).error.code)
            assertTrue(requests.single().bodyOpened)
            requests.clear()
            val result = bound(ROWS).listSessions() as NativeSessionListResult.Failed
            assertEquals(HermesErrorCode.STALE_RESULT, result.error.code)
            assertTrue(requests.single().bodyOpened)
        }
        live = admitted.copy(appVisible = true)
        assertTrue(reader(EMPTY).listSessions() is NativeSessionListResult.Loaded)
    }

    private companion object {
        const val EMPTY = """{"sessions":[]}"""
        const val ROWS = """{"sessions":[
            {"id":"sid-1","display_title":"Pinned title","last_message":"Pinned preview"},
            {"session_id":"sid-2","title":"Second","last_message_preview":"Other preview"}
        ]}"""
        const val HISTORY = """{"session":{
            "session_id":"sid-1","title":"Conversation","profile":"work","model":"not-an-inventory",
            "runtime_journal":{"terminal":true,"mirror_token":"fixture-token"},
            "messages":[{"role":"user","content":"Hello"},
                        {"role":"assistant","display_kind":"hidden","content":"fixture-cookie"},
                        {"role":"assistant","text":"Reply\n\u4e8c"}]
        }}"""
        const val WRONG = """{"session":{"session_id":"different","messages":[]}}"""
    }
}
