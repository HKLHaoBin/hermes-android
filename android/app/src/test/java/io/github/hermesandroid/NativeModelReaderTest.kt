package io.github.hermesandroid

import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionFence
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class NativeModelReaderTest {
    private val intent = ReadSessionIntent(SessionFence("a&二+", 9L), "read-9")
    private val marker = UUID.randomUUID().toString()
    private val admitted = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, startedAt = 100L, port = 19123, pid = 7,
        runtimeJobId = "job", payloadId = "build", token = UUID.randomUUID().toString(),
        webCookie = "hermes_session=$marker; Path=/",
    )
    private var live = admitted
    private val requests = mutableListOf<Reply>()

    private class Reply(
        url: URL,
        private val bytes: ByteArray,
        private val status: Int,
        private val onClose: () -> Unit,
    ) : HttpURLConnection(url) {
        var closed = false
        var opened = false
        override fun connect() = error("No real HTTP")
        override fun usingProxy() = false
        override fun getResponseCode() = status
        override fun getContentType() = "application/json"
        override fun getHeaderField(name: String?): String? = if (name == "Content-Length") bytes.size.toString() else null
        override fun getInputStream(): InputStream {
            opened = true
            return bytes.inputStream()
        }
        override fun disconnect() {
            closed = true
            onClose()
        }
    }

    private fun read(
        session: String = SESSION,
        catalog: String = CATALOG,
        status: Int = 200,
        timeout: Long = 20_000L,
        after: (Int) -> Unit = {},
    ): NativeModelReadResult {
        requests.clear()
        val sessions = NativeSessionReader(admitted, { live }, timeout) { url ->
            val step = requests.size + 1
            check(step <= 2)
            val body = if (step == 1) session else catalog
            Reply(url, body.encodeToByteArray(), if (step == 1) 200 else status) { after(step) }
                .also { requests.add(it) }
        }
        val result = NativeModelReader(sessions).readModels(intent)
        assertSame(intent.fence, result.fence)
        assertEquals(intent.operationToken, result.operationToken)
        return result
    }

    private fun failed(result: NativeModelReadResult, count: Int, code: HermesErrorCode = HermesErrorCode.FAILED) {
        val error = (result as NativeModelReadResult.Failed).error
        assertEquals(code, error.code)
        val expected = if (code == HermesErrorCode.STALE_RESULT) "Session or runtime changed" else "Session data unavailable"
        assertEquals(expected, error.message)
        assertEquals(count, requests.size)
        assertTrue(requests.all { it.closed })
    }

    @Test
    fun readsOrderedAuthenticatedRoutesAndKeepsProviderScopedSelection() {
        val models = (read() as NativeModelReadResult.Loaded).models
        val paths = listOf("/api/session?session_id=a%26%E4%BA%8C%2B&messages=0", "/api/models")
        assertEquals(paths, requests.map { it.url.file })
        for (reply in requests) {
            assertEquals("http", reply.url.protocol)
            assertEquals("127.0.0.1", reply.url.host)
            assertEquals(admitted.port, reply.url.port)
            assertEquals("GET", reply.requestMethod)
            assertTrue(reply.getRequestProperty("Cookie") == admitted.webCookie.substringBefore(';'))
            assertTrue(reply.getRequestProperty("X-Hermes-Session-Token") == admitted.token)
            assertFalse(reply.instanceFollowRedirects)
            assertFalse(reply.useCaches)
            assertTrue(reply.opened && reply.closed)
        }
        val first = ModelRef("shared", "a")
        val second = ModelRef("shared", "b")
        assertEquals(listOf(first, second), models.availableModels.map { it.ref })
        assertEquals(second, models.currentModel)
        assertEquals(first, models.defaultModel)
        assertNull(models.error)
    }

    @Test
    fun missingAndNonmemberSelectionsNeverFallBackToInventory() {
        val missing = (read("""{"id":"a&二+"}""") as NativeModelReadResult.Loaded).models
        assertNull(missing.currentModel)
        assertEquals(ModelRef("shared", "a"), missing.defaultModel)
        val unknown = read("""{"session_id":"a&二+","model":"shared"}""") as NativeModelReadResult.Loaded
        assertEquals(ModelRef("shared"), unknown.models.currentModel)
        val other = read("""{"id":"a&二+","model":"remote/shared","provider":"c"}""") as NativeModelReadResult.Loaded
        assertEquals(ModelRef("remote/shared", "c"), other.models.currentModel)
        val empty = read(catalog = """{"groups":[]}""") as NativeModelReadResult.Loaded
        assertEquals(ModelInventoryState(currentModel = ModelRef("shared", "b")), empty.models)
    }

    @Test
    fun onlyOmittedCanonicalProviderAdmitsLegacyAlias() {
        val canonical = "\"model_provider\":\"b\""
        val alias = "\"provider\":\"a\""
        val legacy = read(SESSION.replace(canonical, alias)) as NativeModelReadResult.Loaded
        assertEquals(ModelRef("shared", "a"), legacy.models.currentModel)
        assertEquals(ModelRef("shared", "a"), legacy.models.defaultModel)

        for (value in listOf("null", "\"\"", "\"   \"")) {
            val mixed = SESSION.replace(canonical, "\"model_provider\":$value,$alias")
            val result = read(mixed) as NativeModelReadResult.Loaded
            assertEquals(legacy.models.copy(currentModel = ModelRef("shared")), result.models)
            assertEquals(2, requests.size)
            assertTrue(requests.all { it.opened && it.closed })
        }
        failed(read(SESSION.replace(canonical, "$canonical,$alias")), 1)
    }

    @Test
    fun wrongOrAmbiguousMetadataStopsBeforeCatalog() {
        for (body in listOf(
            SESSION.replace("a&二+", "other"),
            """{"id":"other","session":{"session_id":"a&二+"}}""",
            """{"session_id":"a&二+","id":"other"}""",
        )) failed(read(body), 1, HermesErrorCode.STALE_RESULT)
        for (body in listOf(
            """{"session":{}}""",
            """{"id":"a&二+","model":7}""",
            """{"id":"a&二+","model_provider":"a","provider":"b"}""",
            """{"id":"a&二+","model":"bad\nname"}""",
            SESSION.replace("shared", "m".repeat(513)),
            SESSION.replace("shared", admitted.token),
        )) failed(read(body), 1)
    }

    @Test
    fun invalidOrFailedCatalogNeverReturnsPartialState() {
        for (body in listOf(
            """{"groups":null}""", """{"groups":[],"groups":[]}""", """{"groups":[],"ok":false}""",
            CATALOG.replace("\"provider_id\":\"b\"", "\"provider_id\":\"a\""),
            CATALOG.replace("Same", "x".repeat(513)), CATALOG.replace("Same", marker),
            CATALOG.replace("shared", admitted.token),
        )) failed(read(catalog = body), 2)
        failed(read(catalog = """{"session_id":"other","groups":[]}"""), 2, HermesErrorCode.STALE_RESULT)
        for (status in listOf(302, 401, 503)) {
            failed(read(status = status), 2)
            assertFalse(requests.last().opened)
        }
    }

    @Test
    fun runtimeIsFencedBeforeBetweenAndAfterReads() {
        live = admitted.copy(phase = HermesRuntime.Phase.STOPPED)
        failed(read(), 0, HermesErrorCode.STALE_RESULT)
        for (step in 1..2) {
            for (replacement in listOf(
                admitted.copy(phase = HermesRuntime.Phase.STOPPING), admitted.copy(startedAt = 101L),
                admitted.copy(runtimeJobId = "other"), admitted.copy(payloadId = "next"),
                admitted.copy(port = 19124), admitted.copy(pid = 8),
                admitted.copy(token = UUID.randomUUID().toString()), admitted.copy(webCookie = ""),
            )) {
                live = admitted
                failed(read { if (it == step) live = replacement }, step, HermesErrorCode.STALE_RESULT)
            }
        }
    }

    @Test
    fun blockedCatalogDisconnectCannotReturnLateSuccess() {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val exited = CountDownLatch(1)
        try {
            val result = read(timeout = 500L) {
                if (it == 2) {
                    entered.countDown()
                    release.await(5, TimeUnit.SECONDS)
                    exited.countDown()
                }
            }
            assertTrue(entered.await(1, TimeUnit.SECONDS))
            assertEquals(1L, exited.count)
            failed(result, 2)
        } finally {
            release.countDown()
            assertTrue(exited.await(1, TimeUnit.SECONDS))
        }
    }

    private companion object {
        const val SESSION = """{"session":{"session_id":"a&二+","model":"shared","model_provider":"b"}}"""
        const val CATALOG = """{"active_provider":"a","default_model":"shared","groups":[
            {"provider_id":"a","models":[{"id":"shared","label":"Same"}]},
            {"provider_id":"b","models":[{"id":"shared","label":"Same"}]}]}"""
    }
}
