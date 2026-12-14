package io.github.hermesandroid

import io.github.hermesandroid.NativeSessionCreator.Result
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

class NativeSessionCreatorTest {
    private val admitted = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, port = 12345, pid = 42, startedAt = 1L,
        runtimeJobId = "job", payloadId = "bundle", token = "synthetic-runtime",
        webCookie = "hermes_session=synthetic-cookie; Path=/; HttpOnly",
    )
    @Volatile private var live = admitted
    private val opened = CopyOnWriteArrayList<Reply>()
    private val writes = AtomicInteger()
    private var html = "csrfToken: 'synthetic-csrf'"
    private var response = """{"session":{"session_id":"fresh","messages":[]}}""".encodeToByteArray()
    private var prepare: (Reply) -> Unit = {}

    private inner class Reply(url: URL) : HttpURLConnection(url) {
        val bootstrap = url.path == "/"
        val bytes = if (bootstrap) html.encodeToByteArray() else response
        val written = ByteArrayOutputStream()
        var status = 200
        var type = if (bootstrap) "text/html; charset=utf-8" else "application/json"
        var length: String? = bytes.size.toString()
        var beforeStatus: () -> Unit = {}
        var onClose: () -> Unit = {}
        var closed = false
        val fixedLength: Int get() = fixedContentLength

        override fun connect() = error("No real connection")
        override fun usingProxy() = false
        override fun disconnect() { closed = true; onClose() }
        override fun getResponseCode(): Int { beforeStatus(); return status }
        override fun getContentType() = type
        override fun getHeaderField(name: String?): String? = if (name == "Content-Length") length else null
        override fun getInputStream(): InputStream = bytes.inputStream()
        override fun getOutputStream(): OutputStream {
            writes.incrementAndGet()
            return written
        }
    }

    private fun creator(
        snapshot: HermesRuntime.Snapshot = admitted,
        timeoutMillis: Long = 5_000L,
        worker: Boolean = true,
    ) = NativeSessionCreator(snapshot, { live }, timeoutMillis, { worker }) { url ->
        Reply(url).also { opened.add(it); prepare(it) }
    }

    @Test
    fun authenticatedCreationReturnsOnlyAnOwnedIdentity() {
        response = """{"id":"fresh","ok":true,"session":{"session_id":"fr\u0065sh","id":"fresh","messages":[],"extra":[false,null,1.0e2]}}""".encodeToByteArray()
        val owner = creator()
        val result = owner.create(7) as Result.Created
        assertEquals("fresh", result.sessionId)
        assertTrue(owner.isCurrent(result, 7))
        assertFalse(owner.isCurrent(result, 8))
        assertFalse(creator().isCurrent(result, 7))
        live = admitted.copy(startedAt = 2L)
        assertFalse(owner.isCurrent(result, 7))
        assertEquals(listOf("GET", "POST"), opened.map { it.requestMethod })
        assertEquals(listOf("/", "/api/session/new"), opened.map { it.url.file })
        for (connection in opened) {
            assertTrue(connection.closed)
            assertFalse(connection.useCaches)
            assertFalse(connection.instanceFollowRedirects)
            assertEquals("http://127.0.0.1:12345", "${connection.url.protocol}://${connection.url.authority}")
            assertTrue(connection.getRequestProperty("Cookie") == admitted.webCookie.substringBefore(';'))
            assertTrue(connection.getRequestProperty("X-Hermes-Session-Token") == admitted.token)
            assertEquals("http://127.0.0.1:12345", connection.getRequestProperty("Origin"))
            assertEquals("http://127.0.0.1:12345/", connection.getRequestProperty("Referer"))
        }
        val post = opened.last()
        assertTrue(post.getRequestProperty("X-Hermes-CSRF-Token") == "synthetic-csrf")
        assertTrue(post.written.toByteArray().decodeToString() == """{"worktree":false}""")
        assertEquals(post.written.size(), post.fixedLength)
        assertEquals(1, writes.get())
    }

    @Test
    fun rejectsBeforeNetworkOrMutation() {
        assertTrue(creator(worker = false).create(1) is Result.NotDispatched)
        assertTrue(creator().create(0) is Result.NotDispatched)
        for (bad in listOf(
            admitted.copy(phase = HermesRuntime.Phase.STOPPED), admitted.copy(port = 0),
            admitted.copy(runtimeJobId = ""), admitted.copy(webCookie = "hermes_session="),
            admitted.copy(token = "\r\n"),
        )) {
            live = bad
            assertTrue(creator(bad).create(1) is Result.NotDispatched)
        }
        live = admitted.copy(runtimeJobId = "replacement")
        assertTrue(creator().create(1) is Result.NotDispatched)
        assertTrue(opened.isEmpty())
        live = admitted
        for (invalid in listOf("", "$html; $html", "csrfToken: 'bad\nvalue'")) {
            html = invalid
            assertTrue(creator().create(1) is Result.NotDispatched)
        }
        assertTrue(opened.all { it.bootstrap && it.closed })
        assertEquals(0, writes.get())
    }

    @Test
    fun requiresUnambiguousNestedIdentityAndCompleteJson() {
        for (bad in listOf(
            "{}", """{"session_id":"flat"}""", """{"session":{"id":"alias"}}""",
            """{"session":{"session_id":" "}}""", """{"session":{"session_id":42}}""",
            """{"session":{"session_id":"a","id":"b"}}""",
            """{"id":"b","session":{"session_id":"a"}}""",
            """{"session":{"session_id":"a","session_\u0069d":"b"}}""",
            """{"session":{"session_id":"a","ok":false}}""",
            """{"error":"failed","session":{"session_id":"a"}}""",
            """{"session":{"session_id":"a"}} trailing""", """{"session":{"session_id":"a"}""",
            """{"session":{"session_id":"\uD800"}}""",
            """{"session":{"session_id":"synthetic-csrf"}}""",
            """{"session":{"session_id":"synthetic-runtime"}}""",
            """{"session":{"session_id":"synthetic-cookie"}}""",
            """{"session":{"session_id":"fresh"},"ignored":${"[".repeat(40)}0${"]".repeat(40)}}""",
        )) {
            response = bad.encodeToByteArray()
            assertUncertainOnce()
        }
        response = byteArrayOf(0xc0.toByte(), 0x80.toByte())
        assertUncertainOnce()
    }

    private fun assertUncertainOnce() {
        val before = writes.get()
        val connections = opened.size
        val owner = creator()
        val result = owner.create(22)
        assertTrue(result is Result.Uncertain)
        assertTrue(owner.isCurrent(result, 22))
        assertEquals(before + 1, writes.get())
        assertEquals(connections + 2, opened.size)
        assertTrue(opened.last().closed)
    }

    @Test
    fun refusesRedirectsUntrustedLengthsAndPostTimeoutWithoutReplay() {
        prepare = { if (it.bootstrap) it.status = 302 }
        assertTrue(creator().create(1) is Result.NotDispatched)
        assertEquals(0, writes.get())
        for (code in listOf(302, 307, 401, 408, 500)) {
            prepare = { if (!it.bootstrap) it.status = code }
            assertUncertainOnce()
        }
        prepare = { if (!it.bootstrap) it.type = "text/html" }
        assertUncertainOnce()
        prepare = { if (!it.bootstrap) it.length = "1" }
        assertUncertainOnce()
        prepare = { if (!it.bootstrap) it.length = Long.MAX_VALUE.toString() }
        assertUncertainOnce()
        prepare = { if (!it.bootstrap) it.beforeStatus = { throw SocketTimeoutException() } }
        assertUncertainOnce()
        response = ByteArray(2 * 1024 * 1024 + 1) { 32 }
        prepare = { if (!it.bootstrap) it.length = null }
        assertUncertainOnce()
    }

    @Test
    fun restartBeforeAndAfterDispatchHaveDifferentOutcomes() {
        prepare = { if (it.bootstrap) it.onClose = { live = admitted.copy(pid = 43) } }
        assertTrue(creator().create(1) is Result.NotDispatched)
        assertEquals(0, writes.get())
        live = admitted
        prepare = { if (!it.bootstrap) it.onClose = { live = admitted.copy(startedAt = 2L) } }
        assertTrue(creator().create(2) is Result.Uncertain)
        assertEquals(1, writes.get())
    }

    @Test
    fun expiredBootstrapCannotWriteAndLateResponseCannotConfirm() {
        for (bootstrap in listOf(true, false)) {
            val release = CountDownLatch(1)
            val entered = CountDownLatch(1)
            val resumed = CountDownLatch(1)
            prepare = { reply ->
                if (reply.bootstrap == bootstrap) reply.beforeStatus = {
                    entered.countDown()
                    release.await(5, TimeUnit.SECONDS)
                    resumed.countDown()
                }
            }
            val result = try {
                creator(timeoutMillis = 500L).create(3)
            } finally {
                release.countDown()
            }
            assertEquals(0L, entered.count)
            assertTrue(resumed.await(2, TimeUnit.SECONDS))
            if (bootstrap) assertTrue(result is Result.NotDispatched) else assertTrue(result is Result.Uncertain)
            assertEquals(if (bootstrap) 0 else 1, writes.get())
        }
    }
}
