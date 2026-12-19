package io.github.hermesandroid

import android.os.Looper
import androidx.annotation.WorkerThread
import io.github.hermesandroid.ui.NativeTurnOwner
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.StopIntent
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.net.URL
import java.net.URLEncoder
import java.util.UUID
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/** One instance per dispatcher turn. Both predicates must check the captured dispatcher generation
 * against live state, without blocking. Retire ownsSend on replacement or termination, not on stop
 * acknowledgement. Recheck ownership on publication; never replay an uncertain mutation. */
internal class NativeTurnExchange(
    private val cancelSocket: () -> Socket,
    private val ownsSend: (SessionFence, String) -> Boolean,
    private val ownsStop: (StopIntent) -> Boolean,
    private val admitted: HermesRuntime.Snapshot,
    private val runtime: () -> HermesRuntime.Snapshot,
    private val timeoutMillis: Long,
    private val onWorker: () -> Boolean,
    private val open: (URL) -> HttpURLConnection,
) {
    constructor(
        ownsSend: (SessionFence, String) -> Boolean,
        ownsStop: (StopIntent) -> Boolean,
        admitted: HermesRuntime.Snapshot = HermesRuntime.snapshot,
        runtime: () -> HermesRuntime.Snapshot = { HermesRuntime.snapshot },
        timeoutMillis: Long = 20_000L,
        onWorker: () -> Boolean = { Thread.currentThread() !== Looper.getMainLooper().thread },
        open: (URL) -> HttpURLConnection = { it.openConnection(Proxy.NO_PROXY) as HttpURLConnection },
    ) : this({ Socket(Proxy.NO_PROXY) }, ownsSend, ownsStop, admitted, runtime, timeoutMillis, onWorker, open)

    sealed interface Outcome
    object NotDispatched : Outcome
    object Uncertain : Outcome
    object StopDeclined : Outcome
    object StopAcknowledged : Outcome
    class Admission internal constructor(val owner: NativeTurnOwner, internal val streamId: String) : Outcome
    class Receipt(val fence: SessionFence, val operationToken: String, val outcome: Outcome)

    private val started = AtomicBoolean()
    private val stopClaimed = AtomicBoolean()
    private val declinedStops = ConcurrentHashMap.newKeySet<String>()
    @Volatile private var issued: Admission? = null

    @WorkerThread
    fun start(intent: SendMessageIntent): Receipt {
        val fence = intent.fence
        val token = intent.operationToken
        if (intent.attachmentOperation != null || intent.attachmentSendRequest != null ||
            !identity(fence.sessionId) || !identity(token) || intent.text.length !in 1..MAX_TEXT ||
            intent.text.isBlank() || !Charsets.UTF_8.newEncoder().canEncode(intent.text)
        ) return Receipt(fence, token, NotDispatched)

        val result = runOnce(started, { ownsSend(fence, token) }) { call, cookie ->
            val body = "{\"session_id\":${quote(fence.sessionId)},\"message\":${quote(intent.text)}}".encodeToByteArray()
            require(body.size <= MAX_BODY)
            val html = call.request(cookie, "/")
            val marker = CSRF_KEY.findAll(html).single()
            val csrf = requireNotNull(CSRF_VALUE.matchAt(html, marker.range.last + 1)).groupValues[2]
            require(header(csrf))
            val reply = decode(call.request(cookie, "/api/chat/start", body, csrf))
            val id = reply["stream_id"] as String
            require(identity(id) && reply["session_id"] == fence.sessionId && "cancelled" !in reply)
            require(admitted.token !in id && cookie.substringAfter('=') !in id && csrf !in id)
            val owner = NativeTurnOwner(fence, token, UUID.randomUUID().toString())
            checkEchoes(reply, owner, id, token)
            Admission(owner, id)
        }
        if (result is Admission) issued = result
        return Receipt(fence, token, result)
    }

    /** Constructs the existing reader without subscribing. Only the original receipt can bind it. */
    fun stream(handle: Admission): NativeTurnStream? {
        if (!current(handle)) return null
        return NativeTurnStream(handle.owner, handle.streamId, { owner, id ->
            owner == handle.owner && id == handle.streamId && current(handle)
        }, admitted, runtime, open)
    }

    @WorkerThread
    fun stop(intent: StopIntent, handle: Admission): Receipt {
        val owner = handle.owner
        val token = intent.operationToken
        if (issued !== handle || intent.fence != owner.fence || !identity(token) ||
            token == owner.operationToken || intent.targetOperationToken != owner.operationToken
        ) return Receipt(intent.fence, token, NotDispatched)

        val result = runOnce(stopClaimed, { current(handle) && ownsStop(intent) && token !in declinedStops }) { call, cookie ->
            val encoded = URLEncoder.encode(handle.streamId, "UTF-8")
            val reply = decode(call.cancel(cookie, encoded))
            require(reply["stream_id"] == handle.streamId && reply["ok"] == true)
            checkEchoes(reply, owner, handle.streamId, token)
            if (reply["cancelled"] as Boolean) StopAcknowledged else StopDeclined
        }
        // A verified refusal permits a fresh explicit stop, never replay of this request.
        if (result === StopDeclined) {
            declinedStops.add(token)
            stopClaimed.set(false)
        }
        return Receipt(intent.fence, token, result)
    }

    private fun current(handle: Admission): Boolean = issued === handle &&
        ownsSend(handle.owner.fence, handle.owner.operationToken) && sameRuntime()

    private fun sameRuntime(): Boolean {
        val live = runtime()
        return live.phase == HermesRuntime.Phase.RUNNING && live.phase == admitted.phase &&
            live.startedAt == admitted.startedAt && live.runtimeJobId == admitted.runtimeJobId &&
            live.pid == admitted.pid && live.port == admitted.port && live.payloadId == admitted.payloadId &&
            live.webCookie == admitted.webCookie && live.token == admitted.token
    }

    private fun decode(text: String): Map<*, *> {
        val reply = SessionJson(text).parse() as Map<*, *>
        require(reply["error"] == null && ("ok" !in reply || reply["ok"] == true))
        require("success" !in reply || reply["success"] == true)
        require("status" !in reply && "active_stream_id" !in reply)
        return reply
    }

    private fun checkEchoes(reply: Map<*, *>, owner: NativeTurnOwner, id: String, token: String) {
        for (key in listOf("session_id", "stream_owner_session_id")) {
            if (key in reply) require(reply[key] == owner.fence.sessionId)
        }
        for (key in listOf("id", "run_id")) if (key in reply) require(reply[key] == id)
        if ("operation_token" in reply) require(reply["operation_token"] == token)
        if ("stream_owner" in reply) require(reply["stream_owner"] == owner.streamOwner)
        require("stream" !in reply && "session" !in reply)
    }

    private fun runOnce(
        claimed: AtomicBoolean, owns: () -> Boolean, action: (Call, String) -> Outcome,
    ): Outcome {
        if (!onWorker() || Thread.currentThread().isInterrupted || timeoutMillis !in 1L..60_000L ||
            !claimed.compareAndSet(false, true)
        ) return NotDispatched
        val call = Call(owns)
        val task = try {
            network.submit<Outcome> {
                require(admitted.port in 1..65535 && admitted.startedAt > 0)
                require(identity(admitted.runtimeJobId) && header(admitted.token) && admitted.webCookie.length <= 8192)
                val cookie = admitted.webCookie.substringBefore(';')
                val value = cookie.removePrefix("hermes_session=")
                require(value != cookie && header(value) && value.none { it in "\",\\" })
                call.guard()
                action(call, cookie)
            }
        } catch (_: RejectedExecutionException) {
            claimed.set(false)
            return NotDispatched
        }
        return try {
            val outcome = task.get(call.remaining(), TimeUnit.NANOSECONDS)
            call.guard()
            outcome
        } catch (failure: Exception) {
            val dispatched = call.abort()
            task.cancel(false)
            if (failure is InterruptedException) Thread.currentThread().interrupt()
            if (dispatched) return Uncertain
            // Only a proven pre-dispatch refusal can release the slot for an explicit new action.
            claimed.set(false)
            NotDispatched
        }
    }

    private enum class Phase { BEFORE, DISPATCHED, CANCELLED }

    private inner class Call(private val owns: () -> Boolean) {
        private val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis)
        private val phase = AtomicReference(Phase.BEFORE)
        private val active = AtomicReference<HttpURLConnection?>()
        private val cancelling = AtomicReference<Socket?>()

        fun remaining(): Long = (deadline - System.nanoTime()).also { check(it > 0 && phase.get() != Phase.CANCELLED) }

        fun guard() {
            check(owns() && sameRuntime())
            remaining()
        }

        fun abort(): Boolean {
            val previous = phase.getAndSet(Phase.CANCELLED)
            val socket = cancelling.get()
            val connection = active.get()
            if (socket != null || connection != null) try {
                cleanup.execute {
                    if (socket != null) runCatching { socket.close() }
                    connection?.disconnect()
                }
            } catch (_: RejectedExecutionException) {
                // Worker still disconnects in finally, including aborts before socket creation.
            }
            return previous == Phase.DISPATCHED
        }

        fun request(cookie: String, path: String, body: ByteArray? = null, csrf: String? = null): String {
            guard()
            val base = "http://127.0.0.1:${admitted.port}"
            val media = if (path == "/") "text/html" else "application/json"
            val connection = open(URL(base + path))
            active.set(connection)
            try {
                connection.instanceFollowRedirects = false
                connection.useCaches = false
                connection.connectTimeout = 5_000
                connection.readTimeout = 20_000
                connection.requestMethod = if (body == null) "GET" else "POST"
                connection.setRequestProperty("Connection", "close")
                connection.setRequestProperty("Cookie", cookie)
                connection.setRequestProperty("X-Hermes-Session-Token", admitted.token)
                connection.setRequestProperty("Origin", base)
                connection.setRequestProperty("Referer", "$base/")
                connection.setRequestProperty("Accept", media)
                if (body != null) {
                    connection.setRequestProperty("X-Hermes-CSRF-Token", requireNotNull(csrf))
                    connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                    connection.doOutput = true
                    connection.setFixedLengthStreamingMode(body.size)
                }
                guard()
                // Opening the POST output stream can put a mutation on the wire.
                if (path != "/") check(phase.compareAndSet(Phase.BEFORE, Phase.DISPATCHED))
                if (body != null) {
                    connection.outputStream.use { output ->
                        guard()
                        output.write(body)
                    }
                }
                guard()
                check(connection.responseCode == HttpURLConnection.HTTP_OK)
                check(connection.contentType?.substringBefore(';')?.trim().equals(media, true))
                val length = connection.getHeaderField("Content-Length")?.toLong()
                val limit = if (path == "/") MAX_HTML else MAX_REPLY
                require(length == null || length in 1L..limit.toLong())
                val bytes = ByteArrayOutputStream()
                connection.inputStream.use { input ->
                    val buffer = ByteArray(8192)
                    while (true) {
                        guard()
                        val count = input.read(buffer)
                        if (count == -1) break
                        require(count > 0 && bytes.size() + count <= limit)
                        bytes.write(buffer, 0, count)
                    }
                }
                require(length == null || length == bytes.size().toLong())
                guard()
                return bytes.toByteArray().decodeToString(throwOnInvalidSequence = true)
            } finally {
                active.compareAndSet(connection, null)
                connection.disconnect()
            }
        }

        // Cancel is a mutation despite its verb. A pooled HTTP client can retry a GET on lost
        // headers, so send exactly one request on a fresh direct socket and never reconnect.
        fun cancel(cookie: String, encoded: String): String {
            val host = "127.0.0.1:${admitted.port}"
            val request = ("GET /api/chat/cancel?stream_id=$encoded HTTP/1.1\r\n" +
                "Host: $host\r\nConnection: close\r\nAccept: application/json\r\nAccept-Encoding: identity\r\n" +
                "Cookie: $cookie\r\nX-Hermes-Session-Token: ${admitted.token}\r\n" +
                "Origin: http://$host\r\nReferer: http://$host/\r\n\r\n").encodeToByteArray()
            require(request.size <= MAX_HEADERS)
            val loopback = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
            val socket = cancelSocket()
            cancelling.set(socket)
            try {
                guard()
                socket.connect(InetSocketAddress(loopback, admitted.port), timeout(5_000))
                socket.soTimeout = timeout(20_000)
                val sink = socket.getOutputStream()
                guard()
                check(phase.compareAndSet(Phase.BEFORE, Phase.DISPATCHED))
                sink.write(request)
                guard()
                return cancelReply(socket.getInputStream().buffered())
            } finally {
                cancelling.compareAndSet(socket, null)
                socket.close()
            }
        }

        private fun timeout(cap: Int) = TimeUnit.NANOSECONDS.toMillis(remaining()).toInt().coerceIn(1, cap)

        // Accept only the fixed-length JSON response. No redirects, transfer codings, folded
        // fields, conflicting delimiters or unbounded lines. EOF before a complete frame fails.
        private fun cancelReply(input: InputStream): String {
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
            require(line().matches(Regex("HTTP/1\\.[01] 200 [\\t -~]*")))
            var length: Int? = null
            var json = false
            while (true) {
                val field = line()
                if (field.isEmpty()) break
                val split = field.indexOf(':')
                require(split > 0)
                val name = field.substring(0, split)
                require(name.matches(FIELD_NAME))
                val value = field.substring(split + 1).trim(' ', '\t')
                when (name.lowercase()) {
                    "transfer-encoding", "content-encoding" -> error("Unsupported coding")
                    "content-length" -> {
                        require(length == null && value.isNotEmpty() && value.all { it in '0'..'9' })
                        length = value.toInt()
                    }
                    "content-type" -> {
                        require(!json && value.substringBefore(';').trim().equals("application/json", true))
                        json = true
                    }
                }
            }
            val size = requireNotNull(length)
            require(json && size in 1..MAX_REPLY)
            val body = ByteArray(size)
            var offset = 0
            while (offset < size) {
                guard()
                val count = input.read(body, offset, size - offset)
                require(count > 0)
                offset += count
            }
            guard()
            require(input.read() == -1)
            return body.decodeToString(throwOnInvalidSequence = true)
        }
    }

    private fun header(text: String) = text.length in 1..4096 && text.all { it in '!'..'~' }

    private fun identity(text: String) = text.length in 1..1024 && text.isNotBlank() && text == text.trim() &&
        text.none { it.isISOControl() } && Charsets.UTF_8.newEncoder().canEncode(text)

    private fun quote(text: String): String = buildString {
        append('"')
        for (c in text) when {
            c == '"' || c == '\\' -> append('\\').append(c)
            c < ' ' -> append("\\u").append(c.code.toString(16).padStart(4, '0'))
            else -> append(c)
        }
        append('"')
    }

    private companion object {
        const val MAX_TEXT = 128 * 1024
        const val MAX_BODY = 512 * 1024
        const val MAX_HTML = 2 * 1024 * 1024
        const val MAX_REPLY = 64 * 1024
        const val MAX_HEADERS = 32 * 1024
        val FIELD_NAME = Regex("[!#$%&'*+.^_`|~0-9A-Za-z-]+")
        val CSRF_KEY = Regex("""\bcsrfToken\s*:\s*""")
        val CSRF_VALUE = Regex("""(["'])([^"']{1,4096})\1""")
        val network = pool("turn-exchange")
        val cleanup = pool("turn-abort")
        fun pool(name: String) = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, name).apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }
    }
}
