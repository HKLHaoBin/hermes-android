package io.github.hermesandroid

import io.github.hermesandroid.NativeModelExchange.Operation
import io.github.hermesandroid.NativeModelExchange.Result
import io.github.hermesandroid.ui.ModelRef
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
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

class NativeModelExchangeTest {
    private val cookie = UUID.randomUUID().toString()
    private val csrf = UUID.randomUUID().toString()
    private val snapshot = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, startedAt = 1L, port = 4321, pid = 7,
        payloadId = "fixture", runtimeJobId = "job", token = UUID.randomUUID().toString(),
        webCookie = "hermes_session=$cookie; Path=/",
    )
    private val model = ModelRef("a/\"b\\文 +&", "p?#=+")
    private val calls = CopyOnWriteArrayList<Connection>()
    private val outputs = AtomicInteger()
    @Volatile private var live = snapshot

    private inner class Connection(endpoint: URL) : HttpURLConnection(endpoint) {
        val bootstrap = endpoint.path == "/"
        var bytes = (if (bootstrap) "csrfToken: '$csrf'" else "{}").encodeToByteArray()
        var media = if (bootstrap) "text/html" else "application/json"
        var status = 200
        var length: String? = null
        val sent = ByteArrayOutputStream()
        val fixedBytes get() = fixedContentLength
        var beforeStatus: () -> Unit = {}
        var beforeOutput: () -> Unit = {}
        var onClose: () -> Unit = {}
        var closed = false

        override fun connect() = error("No real connection")
        override fun usingProxy() = false
        override fun getContentType() = media
        override fun getHeaderField(name: String?): String? = if (name == "Content-Length") length else null
        override fun getResponseCode(): Int { beforeStatus(); return status }
        override fun getInputStream(): InputStream = bytes.inputStream()
        override fun getOutputStream(): OutputStream {
            outputs.incrementAndGet()
            beforeOutput()
            return sent
        }
        override fun disconnect() { closed = true; onClose() }
    }

    private fun exchange(
        worker: Boolean = true, timeout: Long = 5_000L, configure: Connection.() -> Unit = {},
    ) = NativeModelExchange(snapshot, { live }, timeout, { worker }) { endpoint ->
        Connection(endpoint).apply(configure).also { calls.add(it) }
    }

    private fun assertRequest(call: Connection, method: String, file: String) {
        val base = "http://127.0.0.1:4321"
        assertEquals(base + file, call.getURL().toString())
        assertEquals(method, call.requestMethod)
        assertFalse(call.instanceFollowRedirects)
        assertFalse(call.useCaches)
        assertTrue(call.closed)
        assertTrue(call.getRequestProperty("Cookie") == "hermes_session=$cookie")
        assertTrue(call.getRequestProperty("X-Hermes-Session-Token") == snapshot.token)
        assertTrue(call.getRequestProperty("X-Hermes-CSRF-Token") == (if (method == "POST") csrf else null))
        assertEquals(base, call.getRequestProperty("Origin"))
        assertEquals("$base/", call.getRequestProperty("Referer"))
        assertEquals(if (file == "/") "text/html" else "application/json", call.getRequestProperty("Accept"))
        if (method == "POST") {
            assertEquals("application/json; charset=utf-8", call.getRequestProperty("Content-Type"))
            assertEquals(call.sent.size(), call.fixedBytes)
        } else {
            assertFalse(call.doOutput)
            assertEquals(0, call.sent.size())
        }
    }

    @Test
    fun onlyPinnedFieldsAndAuthenticatedRoutes() {
        val wire = exchange()
        assertTrue(wire.updateSessionModel(Operation(), "s\"1", model) is Result.Decoded)
        assertTrue(wire.updateDefaultModel(Operation(), model) is Result.Decoded)
        assertTrue(wire.writeEffort(Operation(), model, "high") is Result.Decoded)
        assertTrue(wire.readEffort(Operation(), model) is Result.Decoded)
        assertTrue(wire.readEffort(Operation(), ModelRef(model.modelId, "other")) is Result.Decoded)
        assertEquals(8, calls.size)
        assertEquals(3, outputs.get())
        for (index in listOf(0, 2, 4)) assertRequest(calls[index], "GET", "/")
        assertRequest(calls[1], "POST", "/api/session/update")
        assertRequest(calls[3], "POST", "/api/default-model")
        assertRequest(calls[5], "POST", "/api/reasoning")
        val query = "/api/reasoning?model=a%2F%22b%5C%E6%96%87+%2B%26&provider="
        assertRequest(calls[6], "GET", query + "p%3F%23%3D%2B")
        assertRequest(calls[7], "GET", query + "other")
        fun fields(index: Int) = SessionJson(calls[index].sent.toByteArray().decodeToString()).parse()
        assertTrue(fields(1) == mapOf("session_id" to "s\"1", "model" to model.modelId, "model_provider" to model.providerId))
        val pair = mapOf("model" to model.modelId, "provider" to model.providerId)
        assertTrue(fields(3) == pair)
        assertTrue(fields(5) == pair + ("effort" to "high"))
    }

    @Test
    fun emptyEffortClearsOnceButWhitespaceNeverDispatches() {
        val wire = exchange()
        assertTrue(wire.writeEffort(Operation(), model, " ") === Result.NotDispatched)
        assertTrue(calls.isEmpty())
        assertTrue(wire.writeEffort(Operation(), model, "") is Result.Decoded)
        assertEquals(2, calls.size)
        assertEquals(1, outputs.get())
        assertRequest(calls[0], "GET", "/")
        assertRequest(calls[1], "POST", "/api/reasoning")
        val fields = SessionJson(calls[1].sent.toByteArray().decodeToString()).parse()
        assertTrue(fields == mapOf("effort" to "", "model" to model.modelId, "provider" to model.providerId))
    }

    @Test
    fun decodedIsOwnedButNotPersistenceConfirmation() {
        val wire = exchange {
            if (!bootstrap) bytes = """{"session":{"session_id":"s","messages":[]}}""".encodeToByteArray()
        }
        val op = Operation()
        val reply = wire.updateSessionModel(op, "s", model) as Result.Decoded
        assertTrue(reply.document["session"] == mapOf("session_id" to "s"))
        assertTrue(wire.isCurrent(reply, op))
        assertFalse(wire.isCurrent(reply, Operation()))
        assertFalse(exchange().isCurrent(reply, op))
        live = snapshot.copy(pid = 8)
        assertFalse(wire.isCurrent(reply, op))
    }

    @Test
    fun rejectsBeforeNetworkAndBeforeMutation() {
        assertTrue(exchange(worker = false).readEffort(Operation(), model) === Result.NotDispatched)
        assertTrue(exchange().updateSessionModel(Operation(), "s\n", model) === Result.NotDispatched)
        assertTrue(exchange().updateDefaultModel(Operation(), ModelRef("m")) === Result.NotDispatched)
        assertTrue(exchange().writeEffort(Operation(), model, "a".repeat(257)) === Result.NotDispatched)
        live = snapshot.copy(runtimeJobId = "new")
        assertTrue(exchange().updateDefaultModel(Operation(), model) === Result.NotDispatched)
        assertTrue(calls.isEmpty())
        live = snapshot
        for (configure in listOf<Connection.() -> Unit>(
            { bytes = "missing".encodeToByteArray() }, { bytes = bytes + bytes }, { status = 302 },
            { onClose = { live = snapshot.copy(startedAt = 2L) } },
        )) {
            assertTrue(exchange(configure = configure).updateDefaultModel(Operation(), model) === Result.NotDispatched)
        }
        assertEquals(4, calls.size)
        assertTrue(calls.all { it.bootstrap })
        assertEquals(0, outputs.get())
    }

    private fun uncertainOnce(change: Connection.() -> Unit) {
        calls.clear()
        outputs.set(0)
        val wire = exchange { if (!bootstrap) change() }
        assertTrue(wire.writeEffort(Operation(), model, "low") === Result.Uncertain)
        assertEquals(2, calls.size)
        assertEquals(1, outputs.get())
    }

    @Test
    fun postFailuresNeverReplayOrReturnPartialData() {
        uncertainOnce { beforeOutput = { throw SocketTimeoutException() } }
        uncertainOnce { status = 307 }
        uncertainOnce { status = 500 }
        uncertainOnce { media = "text/html" }
        uncertainOnce { length = "3" }
        uncertainOnce { length = "2097153" }
        uncertainOnce { bytes = ByteArray(2 * 1024 * 1024 + 1) }
        uncertainOnce { bytes = byteArrayOf(0xff.toByte()) }
        uncertainOnce { bytes = """{"ok":true,"ok":true}""".encodeToByteArray() }
        uncertainOnce { bytes = """{"success":false}""".encodeToByteArray() }
        uncertainOnce { bytes = "{}[]".encodeToByteArray() }
        uncertainOnce { beforeOutput = { live = snapshot.copy(pid = 8) } }
        assertEquals(0, calls.last().sent.size())
        live = snapshot
        uncertainOnce { onClose = { live = snapshot.copy(port = 4322) } }
    }

    @Test
    fun noDecodedKeyOrValueMayEchoAuthentication() {
        for (secret in listOf(cookie, snapshot.token, csrf)) {
            val escaped = secret.replace("-", "\\u002d")
            uncertainOnce { bytes = """{"nested":[{"$escaped":true}]}""".encodeToByteArray() }
            uncertainOnce { bytes = """{"nested":["prefix$escaped"]}""".encodeToByteArray() }
        }
        val wire = exchange { bytes = """{"error":"$cookie"}""".encodeToByteArray() }
        assertTrue(wire.readEffort(Operation(), model) === Result.ReadFailed)
    }

    @Test
    fun staleReadAndExpiredPostCannotReturnLateData() {
        val reader = exchange { onClose = { live = snapshot.copy(payloadId = "new") } }
        assertTrue(reader.readEffort(Operation(), model) === Result.ReadFailed)
        live = snapshot
        val release = CountDownLatch(1)
        val wire = exchange(timeout = 500L) {
            if (!bootstrap) beforeStatus = { release.await(5, TimeUnit.SECONDS) }
        }
        try {
            assertTrue(wire.updateDefaultModel(Operation(), model) === Result.Uncertain)
            assertEquals(1, outputs.get())
            assertEquals(3, calls.size)
        } finally {
            release.countDown()
        }
    }
}
