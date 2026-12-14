package io.github.hermesandroid

import io.github.hermesandroid.ui.MessageStatus
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.NativeTurnOwner
import io.github.hermesandroid.ui.SessionFence
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

class NativeTurnStreamTest {
    private val owner = NativeTurnOwner(SessionFence("session", 3L), "operation", "local-key")
    private val initial = NativeTurn.pending(owner, "answer")
    private val streamId = "one/&+?"
    private val admitted = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, startedAt = 1L, runtimeJobId = "job", port = 8123,
        token = UUID.randomUUID().toString(), webCookie = "hermes_session=${UUID.randomUUID()}; Path=/",
    )

    private class Body(bytes: ByteArray, val split: Int) : ByteArrayInputStream(bytes) {
        val closed = CountDownLatch(1)
        override fun read(buffer: ByteArray, offset: Int, length: Int): Int =
            super.read(buffer, offset, minOf(split, length))
        override fun close() { closed.countDown() }
    }

    private inner class Fixture(
        val body: InputStream,
        val status: Int = 200,
        val mime: String = "text/event-stream; charset=utf-8",
        val release: () -> Unit = {},
    ) {
        val disconnected = CountDownLatch(1)
        val connections = AtomicInteger()
        val closes = AtomicInteger()
        val bodyRequests = AtomicInteger()
        var beforeStatus: () -> Unit = {}
        var beforeType: () -> Unit = {}
        val updates = mutableListOf<NativeTurn>()
        var live = admitted
        var activeOwner = owner
        var authenticated = false
        lateinit var connection: HttpURLConnection
        lateinit var worker: Thread
        val subscription = NativeTurnStream(
            owner, streamId, { key, id -> activeOwner == key && id == streamId }, admitted, { live },
        ) { address ->
            worker = Thread.currentThread()
            connections.incrementAndGet()
            connection = object : HttpURLConnection(address) {
                override fun connect() = error("Unexpected network access")
                override fun usingProxy() = false
                override fun getResponseCode(): Int {
                    beforeStatus()
                    authenticated = getRequestProperty("Cookie") == admitted.webCookie.substringBefore(';') &&
                        getRequestProperty("X-Hermes-Session-Token") == admitted.token
                    return this@Fixture.status
                }
                override fun getContentType(): String {
                    beforeType()
                    return mime
                }
                override fun getInputStream(): InputStream {
                    bodyRequests.incrementAndGet()
                    return body
                }
                override fun disconnect() {
                    closes.incrementAndGet()
                    release()
                    disconnected.countDown()
                }
            }
            connection
        }

        fun run(after: (NativeTurn) -> Unit = {}): List<NativeTurn> {
            subscription.subscribe(initial) {
                updates.add(it)
                after(it)
            }
            assertTrue(disconnected.await(5, TimeUnit.SECONDS))
            assertEquals(1, connections.get())
            assertEquals(1, closes.get())
            return updates
        }
    }

    // Only generated protocol fixtures. No runtime, recorded responses or Android JSON stubs.
    private fun event(name: String, fields: String = "") = "event: $name\ndata: {$fields}\n\n"
    private fun text(value: String) = "\"text\":\"$value\""
    private fun token(value: String) = event("token", text(value))
    private val end = event("stream_end", "\"session_id\":\"session\"")
    private fun fixture(source: String, split: Int = 8192) = Fixture(Body(source.encodeToByteArray(), split))

    @Test
    fun splitMultilineThroughFixedRoute() {
        val first = ": ping\r\n\r\nid: 7\r\nevent: token\r\ndata: {\r\ndata: ${text("界 ")}\r\ndata: }\r\n\r\n"
        val done = event("done", text("界 界 "))
        val f = fixture(first + token("界 ") + done + done + event("title") + end + token("late"), 1)
        val updates = f.run()
        assertNotSame(Thread.currentThread(), f.worker)
        assertEquals("http://127.0.0.1:8123/api/chat/stream?stream_id=one%2F%26%2B%3F", f.connection.url.toString())
        assertEquals("GET", f.connection.requestMethod)
        assertEquals("text/event-stream", f.connection.getRequestProperty("Accept"))
        assertTrue(f.authenticated)
        assertFalse(f.connection.instanceFollowRedirects)
        assertTrue((f.body as Body).closed.await(1, TimeUnit.SECONDS))
        assertEquals(listOf("界 ", "界 界 ", "界 界 ", "界 界 ", "界 界 "), updates.map { it.assistant.text })
        assertTrue(updates.all { it.owner == owner && it.assistant.id == "answer" })
        assertTrue(updates.dropLast(1).all { it.running })
        assertEquals(MessageStatus.COMPLETE, updates.last().assistant.status)
    }

    @Test
    fun emptyDoneUsesOnlyFinalVisibleAssistant() {
        val answer = "{\"role\":\"assistant\",\"content\":\"final\"}"
        fun done(rows: String) = event("done", text("") + ",\"session\":{\"id\":\"session\",\"messages\":[$rows]}")
        val updates = fixture(done(answer) + end).run()
        assertEquals(listOf(MessageStatus.STREAMING, MessageStatus.COMPLETE), updates.map { it.assistant.status })
        assertEquals(listOf("final", "final"), updates.map { it.assistant.text })
        assertEquals("part", fixture(token("part") + done(answer) + end).run().last().assistant.text)
        for (tail in listOf("\"role\":\"user\"", "\"role\":\"assistant\",\"display_kind\":\"hidden\"",
            "\"role\":\"assistant\",\"session_id\":\"other\"")) {
            val rejected = fixture(done("$answer,{$tail,${text("skip")}}") + end).run().single()
            assertEquals(MessageStatus.FAILED, rejected.assistant.status)
            assertEquals("", rejected.assistant.text)
        }
    }

    @Test
    fun saturatedReadersFailOnlyCurrentOwner() {
        val reading = CountDownLatch(2)
        val release = CountDownLatch(1)
        val busy = List(2) {
            Fixture(object : ByteArrayInputStream(end.encodeToByteArray()) {
                override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
                    reading.countDown()
                    check(release.await(10, TimeUnit.SECONDS))
                    return super.read(buffer, offset, length)
                }
            })
        }
        val queued = List(2) { fixture(end) }
        val retired = List(2) { fixture(end) }
        try {
            busy.forEach { it.subscription.subscribe(initial) {} }
            assertTrue(reading.await(3, TimeUnit.SECONDS))
            // Keep a live neighbor in the queue while recycling only the other slot.
            val neighbor = queued.first()
            neighbor.subscription.subscribe(initial) { neighbor.updates.add(it) }
            for (old in retired) {
                old.subscription.subscribe(initial) { old.updates.add(it) }
                old.subscription.close()
                old.subscription.close()
            }
            val replacement = queued.last()
            replacement.subscription.subscribe(initial) { replacement.updates.add(it) }
            assertTrue(replacement.updates.isEmpty())
            assertEquals(0, replacement.connections.get())
            val rejected = fixture(end)
            rejected.subscription.subscribe(initial) { rejected.updates.add(it) }
            assertEquals(MessageStatus.FAILED, rejected.updates.single().assistant.status)
            assertEquals(0, rejected.connections.get())
            val stale = fixture(end)
            stale.activeOwner = owner.copy(operationToken = "replaced")
            stale.subscription.subscribe(initial) { stale.updates.add(it) }
            assertTrue(stale.updates.isEmpty())
            assertEquals(0, stale.connections.get())
        } finally {
            release.countDown()
        }
        (busy + queued).forEach { assertTrue(it.disconnected.await(3, TimeUnit.SECONDS)) }
        assertTrue(retired.all { it.updates.isEmpty() && it.connections.get() == 0 })
        queued.forEach { assertEquals(MessageStatus.COMPLETE, it.updates.single().assistant.status) }
    }

    @Test
    fun crLfAndSplitCrLfDispatchExactlyOnce() {
        for (ending in listOf("\r", "\n", "\r\n")) {
            val source = (token("界") + event("done") + end).replace("\n", ending)
            for (split in listOf(1, 8192)) {
                val updates = fixture(source, split).run()
                assertEquals(listOf(MessageStatus.STREAMING, MessageStatus.STREAMING, MessageStatus.COMPLETE),
                    updates.map { it.assistant.status })
                assertTrue(updates.all { it.assistant.text == "界" })
            }
            val incomplete = fixture(source.dropLast(ending.length), 1).run()
            assertEquals(MessageStatus.FAILED, incomplete.last().assistant.status)
        }
        val mixed = token("a").replace("\n", "\r") + event("done").replace("\n", "\r\n") + end
        assertEquals(MessageStatus.COMPLETE, fixture(mixed, 1).run().last().assistant.status)
    }

    @Test
    fun onlyOneStreamLeadingBomIsConsumed() {
        val bom = "\uFEFF"
        val answer = "a${bom}b"
        for (split in listOf(1, 8192)) {
            val updates = fixture(bom + token(answer) + end, split).run()
            assertEquals(listOf(MessageStatus.STREAMING, MessageStatus.COMPLETE), updates.map { it.assistant.status })
            assertEquals(listOf(answer, answer), updates.map { it.assistant.text })
            for (prefix in listOf(bom + bom, "\n" + bom, ": ping\r\n" + bom)) {
                assertEquals(MessageStatus.FAILED, fixture(prefix + end, split).run().single().assistant.status)
            }
        }
        val truncated = bom.encodeToByteArray().copyOf(2) + end.encodeToByteArray()
        assertEquals(MessageStatus.FAILED, Fixture(Body(truncated, 1)).run().single().assistant.status)
    }

    @Test
    fun retryMetadataDoesNotDispatchOrResubscribe() {
        val before = "retry: 3000\r\n\r\n"
        val within = token("ok").replace("data:", "retry: ${"9".repeat(40)}\rdata:")
        for (split in listOf(1, 8192)) {
            val f = fixture(before + within + "retry\nretry: ignored\n\n" + end + token("late"), split)
            val updates = f.run()
            assertEquals(1, f.connections.get())
            assertEquals(listOf(MessageStatus.STREAMING, MessageStatus.COMPLETE), updates.map { it.assistant.status })
            assertTrue(updates.all { it.assistant.text == "ok" })
        }
        for (bad in listOf(before, before + end.dropLast(1), before + event("token"), "retrying: 1\n" + end)) {
            assertEquals(MessageStatus.FAILED, fixture(bad, 1).run().single().assistant.status)
        }
    }

    @Test
    fun snapshotsAndSideChannels() {
        val nested = "\"session\":{\"session_id\":\"session\",\"messages\":[{\"role\":\"assistant\",${text("final")}}]}"
        val side = listOf("tool", "interim_assistant", "reasoning", "metering").joinToString("") { event(it, text("skip")) }
        for (source in listOf(event("done", nested) + end, event("stream_end", text("final")))) {
            val last = fixture(side + source).run().last()
            assertEquals("final", last.assistant.text)
            assertEquals(MessageStatus.COMPLETE, last.assistant.status)
        }
    }

    @Test
    fun terminalFailureAndCancellationWin() {
        val partial = token("part") + event("done", text("snapshot"))
        val failed = listOf(
            event("error"), event("apperror"), event("apperror", "\"recovery_control\":true"),
            event("stream_end", "\"failed\":true"), event("stream_end", "\"status\":\"error\""),
            event("done", "\"terminal_state\":\"tool_limit_reached\""),
        )
        val stopped = listOf(event("cancel"), event("stream_end", "\"status\":\"interrupted\""))
        for (terminal in failed + stopped) {
            val updates = fixture(partial + terminal + end).run()
            assertEquals(3, updates.size)
            assertEquals("part", updates.last().assistant.text)
            assertEquals(if (terminal in failed) MessageStatus.FAILED else MessageStatus.STOPPED, updates.last().assistant.status)
        }
    }

    @Test
    fun earlyEofAndMalformedInput() {
        val partial = token("part") + event("done")
        for (source in listOf("", partial, partial + end.dropLast(1))) {
            assertEquals(MessageStatus.FAILED, fixture(source).run().last().assistant.status)
        }
        val malformed = listOf(
            "event: stream_end\ndata: []\n\n", "event: stream_end\ndata: {\n\n",
            event("token", "\"text\":7"), event("token", text("a") + "," + text("b")),
            event("token", text("\\uD800")), event("stream_end", "\"status\":false"),
            event("secret"), event("approval"), event("unknown"), event("stream_end", "\"recovery_control\":true"),
        )
        for (bad in malformed) assertEquals(MessageStatus.FAILED, fixture(bad + end).run().single().assistant.status)
        val invalid = byteArrayOf(0xc3.toByte(), 10, 10) + end.encodeToByteArray()
        assertEquals(MessageStatus.FAILED, Fixture(Body(invalid, 1)).run().single().assistant.status)
    }

    @Test
    fun boundedInputAndTransport() {
        val max = "a".repeat(128 * 1024)
        assertEquals(MessageStatus.COMPLETE, fixture(token(max) + end).run().last().assistant.status)
        val line = ":" + "a".repeat(1024 * 1024) + "\n"
        for (bad in listOf(token(max) + token("b"), ":" + max.repeat(16) + "\n\n", line.repeat(3) + "\n")) {
            assertEquals(MessageStatus.FAILED, fixture(bad + end).run().last().assistant.status)
        }
        for (f in listOf(Fixture(end.byteInputStream(), status = 302), Fixture(end.byteInputStream(), mime = "text/plain"))) {
            assertEquals(MessageStatus.FAILED, f.run().single().assistant.status)
        }
    }

    @Test
    fun wrongOwnerAndExplicitConflicts() {
        val f = fixture(end)
        val wrong = NativeTurn.pending(owner.copy(operationToken = "old"), "other")
        assertThrows(IllegalArgumentException::class.java) { f.subscription.subscribe(wrong) {} }
        assertEquals(0, f.connections.get())
        for (key in listOf("session_id", "stream_id", "run_id", "operation_token", "stream_owner")) {
            val bad = event("token", text("foreign") + ",\"$key\":\"other\"")
            val last = fixture(bad + end).run().single()
            assertEquals("", last.assistant.text)
            assertEquals(MessageStatus.FAILED, last.assistant.status)
        }
        val nested = event("done", "\"session\":{\"id\":\"other\"}")
        assertEquals(MessageStatus.FAILED, fixture(nested + end).run().single().assistant.status)
    }

    @Test
    fun replacementAndRuntimeChangeFenceBufferedEvents() {
        for (changeRuntime in listOf(false, true)) {
            val f = fixture(token("first") + token("late") + end)
            val updates = f.run {
                if (changeRuntime) f.live = admitted.copy(startedAt = 2L)
                else f.activeOwner = owner.copy(fence = owner.fence.copy(generation = 4L))
            }
            assertEquals("first", updates.single().assistant.text)
            assertTrue(updates.single().running)
        }
    }

    @Test
    fun closeDuringHandshakeStillDisconnectsAfterRejection() {
        for (rejectStatus in listOf(true, false)) {
            val entered = CountDownLatch(1)
            val resume = CountDownLatch(1)
            val cleanup = CountDownLatch(2)
            val threads = mutableListOf<Thread>()
            val f = Fixture(end.byteInputStream(), status = if (rejectStatus) 403 else 200, mime = "text/plain",
                release = {
                    threads.add(Thread.currentThread())
                    cleanup.countDown()
                })
            val pause = {
                entered.countDown()
                check(resume.await(5, TimeUnit.SECONDS))
            }
            if (rejectStatus) f.beforeStatus = pause else f.beforeType = pause
            f.subscription.subscribe(initial) { f.updates.add(it) }
            try {
                assertTrue(entered.await(3, TimeUnit.SECONDS))
                f.subscription.close()
                // The abort runs before the fake establishes the response, so cannot release it.
                assertTrue(f.disconnected.await(3, TimeUnit.SECONDS))
                assertNotSame(Thread.currentThread(), threads.single())
                assertNotSame(f.worker, threads.single())
            } finally {
                resume.countDown()
            }
            assertTrue(cleanup.await(3, TimeUnit.SECONDS))
            assertTrue(threads.last() === f.worker)
            assertEquals(1, f.connections.get())
            assertEquals(2, f.closes.get())
            assertEquals(0, f.bodyRequests.get())
            assertTrue(f.updates.isEmpty())
        }
    }

    @Test
    fun disposalDuringRead() {
        val reading = CountDownLatch(1)
        val release = CountDownLatch(1)
        val finished = CountDownLatch(1)
        val input = object : ByteArrayInputStream(end.encodeToByteArray()) {
            override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
                reading.countDown()
                check(release.await(5, TimeUnit.SECONDS))
                return super.read(buffer, offset, length)
            }
            override fun close() { finished.countDown() }
        }
        val f = Fixture(input, release = { release.countDown() })
        f.subscription.subscribe(initial) { f.updates.add(it) }
        assertTrue(reading.await(3, TimeUnit.SECONDS))
        f.subscription.close()
        f.subscription.close()
        assertTrue(finished.await(3, TimeUnit.SECONDS))
        assertTrue(f.disconnected.await(3, TimeUnit.SECONDS))
        assertTrue(f.updates.isEmpty())
        assertEquals(1, f.closes.get())
    }
}
