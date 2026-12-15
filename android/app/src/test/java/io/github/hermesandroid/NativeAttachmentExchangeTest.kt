package io.github.hermesandroid

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketAddress
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeAttachmentExchangeTest {
    private val admitted = HermesRuntime.Snapshot(
        phase = HermesRuntime.Phase.RUNNING, startedAt = 7, pid = 42, runtimeJobId = "job", payloadId = "bundle",
        port = 17444, token = "fixture-session", webCookie = "hermes_session=fixture-cookie; Path=/",
    )
    private val op = AttachmentOperation("sid", "op")
    private val codec = NativeAttachmentCodec()
    private val file = byteArrayOf(0, -1, 13, 10, 1)
    private val boundary = "fixture-boundary-105"
    private val reference = "a1-" + "b".repeat(64)
    private val page = "csrfToken:'fixture-csrf'"
    private val supported = codec.preflight(op, listOf(item(file))).body().decodeToString().dropLast(1) +
        """, "status":"supported"}"""

    private fun item(bytes: ByteArray): AttachmentEnvelope {
        val digest = MessageDigest.getInstance("SHA-256").digest(bytes).toHexString()
        return AttachmentEnvelope(op, AttachmentIdentity(op, digest, digest, bytes.size.toLong()), "file.bin", "test/bin")
    }

    private fun confirmed(bytes: ByteArray = file): String {
        val row = item(bytes)
        val envelope = codec.preflight(op, listOf(row)).body().decodeToString().substringAfter('[').substringBefore(']')
        return """{"status":"confirmed","session_id":"sid","operation_token":"op","envelope":$envelope,"confirmed_size":${bytes.size},"confirmed_sha256":"${row.identity.sha256}","remote_reference":"$reference"}"""
    }

    private fun frame(
        body: String, status: Int = 200, media: String = "application/json",
        length: String = "Content-Length: ${body.encodeToByteArray().size}\r\n",
    ) = "HTTP/1.1 $status fixture\r\nContent-Type: $media; charset=utf-8\r\n$length\r\n$body".encodeToByteArray()

    private inner class Leg(var response: ByteArray) : Socket() {
        val closed = CountDownLatch(1)
        var beforeOutput: () -> Unit = {}
        var beforeRead: () -> Unit = {}
        var failBody = false
        val outputs = AtomicInteger()
        val sent = object : ByteArrayOutputStream() {
            override fun write(bytes: ByteArray, off: Int, len: Int) {
                if (failBody && size() > 0) {
                    super.write(bytes, off, 1)
                    throw IOException("fixture-write-error")
                }
                super.write(bytes, off, len)
            }
        }
        override fun connect(endpoint: SocketAddress, timeout: Int) {
            val address = endpoint as InetSocketAddress
            check(address.address.hostAddress == "127.0.0.1" && address.port == admitted.port && timeout in 1..5000)
        }
        override fun setSoTimeout(timeout: Int) { check(timeout in 1..20000) }
        override fun getOutputStream(): OutputStream {
            outputs.incrementAndGet()
            beforeOutput()
            return sent
        }
        override fun getInputStream(): InputStream {
            beforeRead()
            return response.inputStream()
        }
        override fun close() { closed.countDown() }
    }

    private inner class Fixture(reply: ByteArray) {
        val get = Leg(frame(page, media = "text/html"))
        val post = Leg(reply)
        val opened = AtomicInteger()
        val live = AtomicReference(admitted)
        val owned = AtomicBoolean(true)
        fun wire(worker: Boolean = true, timeout: Long = 5000L, snapshot: HermesRuntime.Snapshot = admitted) = NativeAttachmentExchange(
            snapshot, { it == op && owned.get() }, codec, live::get, timeout, { worker },
        ) {
            when (opened.incrementAndGet()) {
                1 -> get
                2 -> post
                else -> error("unexpected replay")
            }
        }
        fun preflight() = wire().preflight(op, listOf(item(file)))

        // Plain JUnit has no working Android Uri. Enter the private upload path at its
        // encoder boundary with the real multipart request, not an alternate public API.
        fun upload(bytes: ByteArray = file, timeout: Long = 5000L): AttachmentUploadResult {
            val encode = { codec.multipart(op, item(bytes), bytes) { boundary } }
            val method = NativeAttachmentExchange::class.java.getDeclaredMethod(
                "uploadOnce", AttachmentOperation::class.java, Function0::class.java,
            )
            method.isAccessible = true
            return method.invoke(wire(timeout = timeout), op, encode) as AttachmentUploadResult
        }

        fun assertClosedOnce() {
            assertTrue(get.closed.await(2, TimeUnit.SECONDS))
            assertTrue(post.closed.await(2, TimeUnit.SECONDS))
            assertEquals(2, opened.get())
            assertEquals(1, get.outputs.get())
            assertEquals(1, post.outputs.get())
        }

        fun assertWire(path: String, request: NativeAttachmentCodec.Request<*>) {
            assertClosedOnce()
            val common = "Host: 127.0.0.1:17444\r\nOrigin: http://127.0.0.1:17444\r\n" +
                "Referer: http://127.0.0.1:17444/\r\nCookie: hermes_session=fixture-cookie\r\n" +
                "X-Hermes-Session-Token: fixture-session\r\n"
            val end = "Accept-Encoding: identity\r\nConnection: close\r\n"
            val root = "GET / HTTP/1.1\r\n${common}Accept: text/html\r\n$end\r\n"
            val write = "POST $path HTTP/1.1\r\n${common}Accept: application/json\r\n$end" +
                "X-Hermes-CSRF-Token: fixture-csrf\r\nContent-Type: ${request.contentType}\r\n" +
                "Content-Length: ${request.contentLength}\r\n\r\n"
            assertArrayEquals(root.encodeToByteArray(), get.sent.toByteArray())
            assertArrayEquals(write.encodeToByteArray() + request.body(), post.sent.toByteArray())
        }
    }

    @Test fun authenticatedPreflightAndSingleFileFrames() {
        val pre = Fixture(frame(supported))
        val result = pre.preflight() as AttachmentCapabilityResult.Supported
        assertEquals(op, result.operation)
        assertEquals(listOf(item(file)), result.attachments)
        pre.assertWire("/api/android/attachments/preflight", codec.preflight(op, result.attachments))
        for (bytes in listOf(byteArrayOf(), file, ByteArray(40000) { it.toByte() })) {
            val upload = Fixture(frame(confirmed(bytes), length = ""))
            val receipt = (upload.upload(bytes) as AttachmentUploadResult.Confirmed).receipt
            assertEquals(op, receipt.operation)
            assertEquals(item(bytes).identity, receipt.identity)
            assertEquals(reference, receipt.remoteReference)
            assertEquals(bytes.size.toLong(), receipt.confirmedSize)
            assertEquals(item(bytes).identity.sha256, receipt.confirmedSha256)
            upload.assertWire("/api/android/attachments/upload", codec.multipart(op, item(bytes), bytes) { boundary })
        }
    }

    @Test fun onlyExactServiceDenialsAreDefinitive() {
        for (status in listOf(400, 403, 404, 409, 413, 503)) {
            val kind = if (status == 503) "unsupported" else "rejected"
            val reply = frame("""{"status":"$kind"}""", status)
            val pre = Fixture(reply)
            val result = pre.preflight()
            if (status == 503) assertTrue(result is AttachmentCapabilityResult.Unsupported)
            else assertTrue(result is AttachmentCapabilityResult.Rejected)
            pre.assertClosedOnce()
            val upload = Fixture(reply)
            val code = (upload.upload() as AttachmentUploadResult.Rejected).code
            assertEquals(if (status == 503) AttachmentFailureCode.CAPABILITY_UNSUPPORTED else AttachmentFailureCode.UPLOAD_REJECTED, code)
            upload.assertClosedOnce()
        }
    }

    @Test fun missingMalformedAndAmbiguousNeverReplay() {
        val limit = NativeAttachmentCodec.MAX_RESPONSE_BYTES
        val valid = confirmed()
        val bad = listOf(
            byteArrayOf(), frame(""), frame("{"), frame("{}", 403), frame("""{"status":"rejected"}""", 503),
            frame("""{"status":"uncertain"}""", 500), frame(valid, 307), frame(valid, media = "text/html"),
            frame(valid, length = "Content-Length: 1\r\n"), frame(valid).dropLast(1).toByteArray(),
            frame(valid, length = "Content-Length: 1\r\nContent-Length: 1\r\n"),
            frame(valid, length = "Transfer-Encoding: chunked\r\n"), frame(valid, length = "Content-Encoding: gzip\r\n"),
            frame(valid.padEnd(limit + 1)), frame(valid.padEnd(limit + 1), length = ""),
            frame(valid.replace("sid", "other")), frame(valid.replace(reference, "bad")),
        )
        for (response in bad) {
            val pre = Fixture(response)
            val failure = assertThrows(NativeAttachmentExchange.UnverifiedPreflight::class.java) { pre.preflight() }
            assertTrue(failure.cause == null)
            pre.assertClosedOnce()
            val upload = Fixture(response)
            assertTrue(upload.upload() is AttachmentUploadResult.Uncertain)
            upload.assertClosedOnce()
        }
        val invalid = Fixture(frame(valid.replace(reference, "bad"))).upload() as AttachmentUploadResult.Uncertain
        assertEquals(AttachmentFailureCode.UPLOAD_RECEIPT_INVALID, invalid.code)
        assertTrue(Fixture(frame(valid.padEnd(limit))).upload() is AttachmentUploadResult.Confirmed)
    }

    @Test fun refuseBeforeMutation() {
        val denied = NativeAttachmentExchange.NotDispatched::class.java
        val f = Fixture(frame(supported))
        assertThrows(denied) { f.wire(worker = false).preflight(op, listOf(item(file))) }
        assertThrows(denied) { f.wire(timeout = 0).preflight(op, listOf(item(file))) }
        assertThrows(denied) { f.wire().preflight(op, listOf(item(file), item(file))) }
        f.live.set(admitted.copy(pid = 7))
        assertThrows(denied) { f.preflight() }
        assertEquals(0, f.opened.get())
        for (bad in listOf(frame("none", media = "text/html"), frame("$page $page", media = "text/html"),
            frame(page, 302, "text/html"), frame(page), frame("csrfToken:'bad value'", media = "text/html"))) {
            val attempt = Fixture(frame(supported))
            attempt.get.response = bad
            assertThrows(denied) { attempt.preflight() }
            assertEquals(1, attempt.opened.get())
            assertTrue(attempt.get.closed.await(2, TimeUnit.SECONDS))
        }
        val stale = Fixture(frame(supported))
        stale.get.beforeRead = { stale.live.set(admitted.copy(webCookie = "changed")) }
        assertThrows(denied) { stale.preflight() }
        assertEquals(0, stale.post.outputs.get())
    }

    @Test fun malformedAuthorityAndRevokedGenerationOpenNothing() {
        val denied = NativeAttachmentExchange.NotDispatched::class.java
        for (invalid in listOf(
            admitted.copy(port = 0), admitted.copy(port = 65536), admitted.copy(startedAt = 0),
            admitted.copy(runtimeJobId = " "), admitted.copy(phase = HermesRuntime.Phase.STOPPING),
            admitted.copy(token = "invalid\r\nheader"), admitted.copy(webCookie = "other=wrong"),
            admitted.copy(webCookie = "hermes_session=two,values"), admitted.copy(webCookie = "hermes_session="),
        )) {
            val f = Fixture(frame(supported))
            f.live.set(invalid)
            assertThrows(denied) { f.wire(snapshot = invalid).preflight(op, listOf(item(file))) }
            assertEquals(0, f.opened.get())
        }
        val revoked = Fixture(frame(supported))
        revoked.owned.set(false)
        assertThrows(denied) { revoked.preflight() }
        assertEquals(0, revoked.opened.get())
    }

    @Test fun staleOrPartialPostCannotPublishOrRetry() {
        val stale = Fixture(frame(confirmed()))
        stale.post.beforeRead = { stale.live.set(admitted.copy(runtimeJobId = "new")) }
        assertTrue(stale.upload() is AttachmentUploadResult.Uncertain)
        stale.assertClosedOnce()
        val cancelled = Fixture(frame(supported))
        cancelled.post.beforeOutput = { cancelled.owned.set(false) }
        assertThrows(NativeAttachmentExchange.UnverifiedPreflight::class.java) { cancelled.preflight() }
        cancelled.assertClosedOnce()
        assertEquals(0, cancelled.post.sent.size())
        val partial = Fixture(frame(confirmed()))
        partial.post.failBody = true
        assertTrue(partial.upload() is AttachmentUploadResult.Uncertain)
        partial.assertClosedOnce()
    }

    @Test fun interruptAndDeadlineCloseBlockedPost() {
        for (cause in listOf("interrupt", "revoke", "deadline")) {
            val f = Fixture(frame(confirmed()))
            val entered = CountDownLatch(1)
            f.post.beforeRead = { entered.countDown(); f.post.closed.await(5, TimeUnit.SECONDS) }
            val result = AtomicReference<AttachmentUploadResult>()
            val preserved = AtomicBoolean()
            val caller = Thread {
                result.set(f.upload(timeout = if (cause == "deadline") 1000L else 5000L))
                preserved.set(Thread.currentThread().isInterrupted)
            }
            caller.start()
            assertTrue(entered.await(2, TimeUnit.SECONDS))
            if (cause == "interrupt") caller.interrupt()
            if (cause == "revoke") f.owned.set(false)
            caller.join(3000)
            assertTrue(result.get() is AttachmentUploadResult.Uncertain)
            assertEquals(cause == "interrupt", preserved.get())
            f.assertClosedOnce()
        }
    }
}
