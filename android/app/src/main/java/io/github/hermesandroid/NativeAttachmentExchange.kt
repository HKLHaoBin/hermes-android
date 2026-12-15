package io.github.hermesandroid

import android.os.Looper
import androidx.annotation.WorkerThread
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import java.util.concurrent.atomic.AtomicReference

/** Bound to an admitted runtime. The caller owns ordered admission, one call per member
 * and the final consumption fence. owns must be nonblocking, thread-safe and monotonic
 * for the captured send generation (including cancellation and session changes). */
internal class NativeAttachmentExchange(
    private val admitted: HermesRuntime.Snapshot,
    private val owns: (AttachmentOperation) -> Boolean,
    private val codec: NativeAttachmentCodec = NativeAttachmentCodec(),
    private val runtime: () -> HermesRuntime.Snapshot = { HermesRuntime.snapshot },
    private val timeoutMillis: Long = 20_000L,
    private val onWorker: () -> Boolean = { Thread.currentThread() !== Looper.getMainLooper().thread },
    private val open: () -> Socket = { Socket(Proxy.NO_PROXY) },
) {
    class NotDispatched : IllegalStateException("Attachment request not dispatched")
    class UnverifiedPreflight : IllegalStateException("Unverified attachment preflight")

    @WorkerThread
    fun preflight(operation: AttachmentOperation, attachments: List<AttachmentEnvelope>): AttachmentCapabilityResult {
        if (!onWorker() || Thread.currentThread().isInterrupted) throw NotDispatched()
        // Do not retain a caller-owned mutable list while waiting for a network slot.
        val snapshot = try {
            val count = attachments.size
            require(count in 1..20)
            List(count) { attachments[it] }
        } catch (_: Exception) {
            throw NotDispatched()
        }
        return exchange(operation, Route.PREFLIGHT, { throw UnverifiedPreflight() }) {
            codec.preflight(operation, snapshot)
        }
    }

    @WorkerThread
    fun upload(operation: AttachmentOperation, prepared: PreparedAttachment): AttachmentUploadResult =
        uploadOnce(operation) { codec.upload(operation, prepared) }

    private fun uploadOnce(
        operation: AttachmentOperation, encode: () -> NativeAttachmentCodec.Request<AttachmentUploadResult>,
    ): AttachmentUploadResult = exchange(operation, Route.UPLOAD, { AttachmentUploadResult.Uncertain() }, encode)

    private enum class Route(val path: String) {
        PREFLIGHT("/api/android/attachments/preflight"), UPLOAD("/api/android/attachments/upload"),
    }

    private enum class Phase { BEFORE, DISPATCHED, CANCELLED }
    private class Reply(val status: Int, val bytes: ByteArray)

    private fun <T> exchange(
        operation: AttachmentOperation, route: Route, uncertain: () -> T, encode: () -> NativeAttachmentCodec.Request<T>,
    ): T {
        if (!onWorker() || Thread.currentThread().isInterrupted || timeoutMillis !in 1L..60_000L) throw NotDispatched()
        val call = Call(operation)
        val task = try {
            network.submit<T> {
                call.guard()
                val cookie = sessionCookie()
                val request = encode()
                call.guard()
                val page = call.send(cookie).bytes.decodeToString(throwOnInvalidSequence = true)
                val key = CSRF_KEY.findAll(page).single()
                val csrf = requireNotNull(CSRF_VALUE.matchAt(page, key.range.last + 1)).groupValues[2]
                require(header(csrf))
                call.guard()
                val reply = call.send(cookie, route, request, csrf)
                call.guard()
                request.decode(reply.status, reply.bytes).also { call.guard() }
            }
        } catch (_: RejectedExecutionException) {
            throw NotDispatched()
        }
        try {
            // Observe revocation even while a socket write is blocked. Never restart the task.
            while (true) {
                call.guard()
                val result = try {
                    task.get(minOf(call.remaining(), POLL_NANOS), TimeUnit.NANOSECONDS)
                } catch (_: TimeoutException) {
                    continue
                }
                call.guard()
                return result
            }
        } catch (failure: Exception) {
            val dispatched = call.abort()
            task.cancel(false)
            if (failure is InterruptedException) Thread.currentThread().interrupt()
            if (!dispatched) throw NotDispatched()
            return uncertain()
        }
    }

    private fun header(text: String) = text.length in 1..4096 && text.all { it in '!'..'~' }

    private fun sessionCookie(): String {
        require(admitted.port in 1..65535 && admitted.startedAt > 0)
        require(admitted.runtimeJobId.length in 1..1024 && admitted.runtimeJobId.isNotBlank())
        require(admitted.webCookie.length <= 8192 && header(admitted.token))
        val cookie = admitted.webCookie.substringBefore(';')
        val value = cookie.removePrefix("hermes_session=")
        require(value != cookie && header(value) && value.none { it in "\",\\" })
        return cookie
    }

    private inner class Call(private val operation: AttachmentOperation) {
        private val caller = Thread.currentThread()
        private val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis)
        private val phase = AtomicReference(Phase.BEFORE)
        private val active = AtomicReference<Socket?>()

        fun remaining(): Long = (deadline - System.nanoTime()).also {
            check(it > 0 && phase.get() != Phase.CANCELLED && !caller.isInterrupted)
        }

        fun guard() {
            check(!Thread.currentThread().isInterrupted && owns(operation))
            val live = runtime()
            check(live.phase == HermesRuntime.Phase.RUNNING && live.phase == admitted.phase &&
                live.startedAt == admitted.startedAt && live.runtimeJobId == admitted.runtimeJobId &&
                live.payloadId == admitted.payloadId && live.port == admitted.port && live.pid == admitted.pid &&
                live.token == admitted.token && live.webCookie == admitted.webCookie)
            remaining()
        }

        fun abort(): Boolean {
            val previous = phase.getAndSet(Phase.CANCELLED)
            val socket = active.get()
            if (socket != null) try {
                cleanup.execute { try { socket.close() } catch (_: Exception) { } }
            } catch (_: RejectedExecutionException) {
                // The network worker also closes its own socket on every exit.
            }
            return previous == Phase.DISPATCHED
        }

        private fun timeout(cap: Int) = TimeUnit.NANOSECONDS.toMillis(remaining()).toInt().coerceIn(1, cap)

        // One fresh direct socket per leg: no implicit retries, ambient cookies, redirects,
        // proxy resolution or automatic compression. Closing the socket owns both streams.
        fun send(
            cookie: String, route: Route? = null, request: NativeAttachmentCodec.Request<*>? = null, csrf: String? = null,
        ): Reply {
            guard()
            val host = "127.0.0.1:${admitted.port}"
            val media = if (route == null) "text/html" else "application/json"
            val body = request?.body()
            require((route == null) == (body == null))
            val headers = buildString {
                if (route == null) append("GET / HTTP/1.1\r\n") else append("POST ${route.path} HTTP/1.1\r\n")
                append("Host: $host\r\nOrigin: http://$host\r\nReferer: http://$host/\r\n")
                append("Cookie: $cookie\r\nX-Hermes-Session-Token: ${admitted.token}\r\n")
                append("Accept: $media\r\nAccept-Encoding: identity\r\nConnection: close\r\n")
                if (request != null) {
                    require(request.contentLength == requireNotNull(body).size)
                    append("X-Hermes-CSRF-Token: ${requireNotNull(csrf)}\r\n")
                    append("Content-Type: ${request.contentType}\r\nContent-Length: ${request.contentLength}\r\n")
                }
                append("\r\n")
            }.encodeToByteArray()
            require(headers.size <= MAX_HEADERS)
            guard()
            val socket = open()
            active.set(socket)
            try {
                guard()
                socket.connect(InetSocketAddress(LOOPBACK, admitted.port), timeout(5_000))
                socket.soTimeout = timeout(20_000)
                guard()
                if (body != null) check(phase.compareAndSet(Phase.BEFORE, Phase.DISPATCHED))
                guard()
                val output = socket.getOutputStream()
                guard()
                output.write(headers)
                if (body != null) {
                    var offset = 0
                    while (offset < body.size) {
                        guard()
                        val count = minOf(32_768, body.size - offset)
                        output.write(body, offset, count)
                        offset += count
                    }
                }
                guard()
                output.flush()
                guard()
                return response(socket.getInputStream().buffered(), media, route == null)
            } finally {
                try { socket.close() } finally { active.compareAndSet(socket, null) }
            }
        }

        // Only identity, connection-close responses. Bound headers separately from actual
        // bytes and reject conflicting framing before passing any receipt to the codec.
        private fun response(input: InputStream, media: String, html: Boolean): Reply {
            var budget = MAX_HEADERS
            fun octet(): Int {
                require(--budget >= 0)
                remaining()
                return input.read().also { require(it >= 0) }
            }
            fun line(): String = buildString {
                while (true) {
                    val b = octet()
                    if (b == 13) {
                        require(octet() == 10)
                        break
                    }
                    require(b == 9 || b in 32..126)
                    append(b.toChar())
                }
            }
            val status = requireNotNull(STATUS.matchEntire(line())).groupValues[1].toInt()
            require(status == 200 || (!html && status in 400..599))
            val limit = if (html) MAX_HTML else NativeAttachmentCodec.MAX_RESPONSE_BYTES
            var length: Int? = null
            var typed = false
            while (true) {
                val field = line()
                if (field.isEmpty()) break
                val name = field.substringBefore(':')
                require(':' in field && FIELD.matches(name))
                val value = field.substringAfter(':').trim(' ', '\t')
                when (name.lowercase()) {
                    "transfer-encoding", "content-encoding" -> error("Unsupported coding")
                    "content-type" -> {
                        require(!typed && value.substringBefore(';').trim().equals(media, true))
                        typed = true
                    }
                    "content-length" -> {
                        require(length == null && value.length in 1..10 && value.all { it in '0'..'9' })
                        length = value.toInt().also { require(it in 1..limit) }
                    }
                }
            }
            require(typed)
            val bytes = ByteArrayOutputStream()
            val buffer = ByteArray(8192)
            val cap = length ?: limit
            while (true) {
                guard()
                val count = input.read(buffer, 0, minOf(buffer.size, cap - bytes.size() + 1))
                if (count == -1) break
                require(count > 0 && bytes.size() + count <= cap)
                bytes.write(buffer, 0, count)
            }
            guard()
            require(bytes.size() > 0 && (length == null || bytes.size() == length))
            return Reply(status, bytes.toByteArray())
        }
    }

    private companion object {
        const val MAX_HTML = 2 * 1024 * 1024
        const val MAX_HEADERS = 32 * 1024
        val POLL_NANOS = TimeUnit.MILLISECONDS.toNanos(50)
        val LOOPBACK: InetAddress = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
        val CSRF_KEY = Regex("""\bcsrfToken\s*:\s*""")
        val CSRF_VALUE = Regex("""(["'])([^"']{1,4096})\1""")
        val STATUS = Regex("HTTP/1\\.[01] ([0-9]{3}) [\\t -~]*")
        val FIELD = Regex("[!#$%&'*+.^_`|~0-9A-Za-z-]+")
        val network = pool("attachment-exchange")
        val cleanup = pool("attachment-close")
        fun pool(name: String) = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, name).apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }
    }
}
