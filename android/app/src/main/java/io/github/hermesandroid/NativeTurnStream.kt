package io.github.hermesandroid

import androidx.annotation.WorkerThread
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.NativeTurnEvent
import io.github.hermesandroid.ui.NativeTurnOwner
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.net.URLEncoder
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/** One fresh subscription. The admission owner binds the opaque local key to the server ID.
 * owns and onTurn run on the reader, except synchronous scheduling failure (no I/O).
 * The host must fence any further UI post.
 * Closing retires observation, never the remote run. */
internal class NativeTurnStream(
    private val owner: NativeTurnOwner,
    private val streamId: String,
    private val owns: (NativeTurnOwner, String) -> Boolean,
    private val admitted: HermesRuntime.Snapshot = HermesRuntime.snapshot,
    private val runtime: () -> HermesRuntime.Snapshot = { HermesRuntime.snapshot },
    private val open: (URL) -> HttpURLConnection = { it.openConnection(Proxy.NO_PROXY) as HttpURLConnection },
) : Closeable {
    private val active = AtomicReference<HttpURLConnection?>()
    private var started = false
    private var queuedReader: Runnable? = null
    @Volatile private var closed = false

    @Synchronized
    fun subscribe(initial: NativeTurn, onTurn: (NativeTurn) -> Unit) {
        check(!started && !closed)
        require(initial.owner == owner && initial.running && initial.assistant.text.isEmpty())
        started = true
        val task = Runnable {
            synchronized(this) { queuedReader = null }
            if (!closed) receive(initial, onTurn)
        }
        queuedReader = task
        try {
            readers.execute(task)
        } catch (_: RejectedExecutionException) {
            queuedReader = null
            try {
                if (!current()) return
                val failed = initial.reduce(owner, NativeTurnEvent.Failed)
                if (current()) onTurn(failed)
            } catch (_: Exception) {
                // As on the reader, never retry a failing observer.
            } finally {
                closed = true
            }
        }
    }

    @Synchronized
    override fun close() {
        closed = true
        queuedReader?.let { readers.remove(it) }
        queuedReader = null
        if (active.get() != null) {
            try {
                cleanup.execute { disconnect() }
            } catch (_: RejectedExecutionException) {
                // The reader still owns its finite socket timeouts and finally block.
            }
        }
    }

    private fun disconnect(opening: HttpURLConnection? = null) {
        // An abort before the socket exists can be a no-op. Only the reader owns this fallback.
        (active.getAndSet(null) ?: opening)?.disconnect()
    }

    private fun current(): Boolean {
        if (closed || !owns(owner, streamId)) return false
        val live = runtime()
        return live.phase == HermesRuntime.Phase.RUNNING && live.phase == admitted.phase &&
            live.startedAt == admitted.startedAt && live.runtimeJobId == admitted.runtimeJobId &&
            live.pid == admitted.pid && live.port == admitted.port && live.payloadId == admitted.payloadId &&
            live.webCookie == admitted.webCookie && live.token == admitted.token && !closed
    }

    @WorkerThread
    private fun receive(initial: NativeTurn, onTurn: (NativeTurn) -> Unit) {
        var opening: HttpURLConnection? = null
        var turn = initial
        fun publish(event: NativeTurnEvent): Boolean = synchronized(this) {
            if (!turn.running || !current()) return@synchronized false
            turn = turn.reduce(owner, event)
            if (!current()) return@synchronized false
            try {
                onTurn(turn)
            } catch (_: Exception) {
                // Never feed a failing observer a second callback as a transport error.
                closed = true
            }
            turn.running && !closed
        }
        try {
            require(streamId.length in 1..1024 && streamId.isNotBlank() && streamId == streamId.trim())
            require(streamId.none { it.isISOControl() } && Charsets.UTF_8.newEncoder().canEncode(streamId))
            if (!current()) return
            val cookie = admitted.webCookie.substringBefore(';')
            require(admitted.port in 1..65535 && admitted.startedAt > 0 && admitted.runtimeJobId.isNotBlank())
            require(cookie.startsWith("hermes_session=") && cookie.substringAfter('=').isNotEmpty())
            require(cookie.all { it in '!'..'~' } && admitted.token.isNotEmpty() && admitted.token.all { it in '!'..'~' })
            val base = "http://127.0.0.1:${admitted.port}"
            val encoded = URLEncoder.encode(streamId, "UTF-8")
            val connection = open(URL("$base/api/chat/stream?stream_id=$encoded"))
            active.set(connection)
            if (!current()) return
            connection.requestMethod = "GET"
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            connection.connectTimeout = 5_000
            connection.readTimeout = 30_000
            connection.setRequestProperty("Accept", "text/event-stream")
            connection.setRequestProperty("Cookie", cookie)
            connection.setRequestProperty("X-Hermes-Session-Token", admitted.token)
            connection.setRequestProperty("Origin", base)
            connection.setRequestProperty("Referer", "$base/")
            synchronized(this) {
                if (!current()) return
                opening = connection
            }
            check(connection.responseCode == HttpURLConnection.HTTP_OK)
            if (!current()) return
            check(connection.contentType?.substringBefore(';')?.trim().equals("text/event-stream", true))
            if (!current()) return
            val decoder = ReplyEvents(owner, streamId)
            connection.inputStream.use { input ->
                if (!current()) return
                // Once the body is open, an abort can actually release it. Keep single-close semantics.
                opening = null
                readFrames(input, ::current) { name, data ->
                    val event = decoder.decode(name, data, turn.assistant.text.length)
                    event == null || publish(event)
                }
            }
        } catch (_: Exception) {
            publish(NativeTurnEvent.Failed)
        } finally {
            closed = true
            disconnect(opening)
        }
    }

    private companion object {
        val readers = pool("turn-stream")
        val cleanup = pool("turn-disconnect")
        fun pool(name: String) = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, name).apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }
    }
}

// A done line can contain a whole session (same byte budget as NativeSessionReader).
private const val MAX_LINE = 2 * 1024 * 1024
private const val MAX_FRAME = MAX_LINE + 4096
private const val MAX_TEXT = 128 * 1024 // UTF-16 units, before reducer concatenation

private fun readFrames(input: InputStream, current: () -> Boolean, deliver: (String, String) -> Boolean) {
    val deadline = System.nanoTime() + TimeUnit.MINUTES.toNanos(30)
    val chunk = ByteArray(8192)
    val line = ByteArrayOutputStream()
    val data = StringBuilder()
    var name: String? = null
    var frameBytes = 0
    var firstLine = true
    var afterCR = false
    var nextFrame = false
    var remaining = 16 * 1024 * 1024
    var frames = 32_768
    while (current()) {
        check(deadline - System.nanoTime() > 0)
        val count = input.read(chunk)
        check(count > 0 && count <= remaining) // EOF, even after done, is not a terminal frame.
        remaining -= count
        for (index in 0 until count) {
            val byte = chunk[index].toInt()
            // CR terminates immediately. Charge a paired LF to the same frame, even across reads.
            if (afterCR && byte == '\n'.code) {
                afterCR = false
                check(++frameBytes <= MAX_FRAME)
                continue
            }
            if (nextFrame) {
                frameBytes = 0
                nextFrame = false
            }
            check(++frameBytes <= MAX_FRAME)
            afterCR = byte == '\r'.code
            if (!afterCR && byte != '\n'.code) {
                check(line.size() < MAX_LINE)
                line.write(byte)
                continue
            }
            val decoded = line.toByteArray().decodeToString(throwOnInvalidSequence = true)
            line.reset()
            // Strip one stream signature only after counting and strictly decoding the complete line.
            val field = if (firstLine) decoded.removePrefix("\uFEFF") else decoded
            firstLine = false
            require('\r' !in field && '\u0000' !in field)
            when {
                field.isEmpty() -> {
                    check(--frames >= 0 && deadline - System.nanoTime() > 0)
                    if (!current()) return
                    if (data.isNotEmpty() || name != null) {
                        require(data.isNotEmpty())
                        if (!deliver(requireNotNull(name), data.toString())) return
                    }
                    name = null
                    data.clear()
                    nextFrame = true
                }
                field.startsWith(":") || field.startsWith("id:") -> Unit // no resume cursor
                field == "retry" || field.startsWith("retry:") -> Unit // single subscription, no reconnect
                field.startsWith("event:") -> {
                    require(name == null)
                    name = field.substringAfter(':').removePrefix(" ")
                }
                field.startsWith("data:") -> data.append(field.substringAfter(':').removePrefix(" ")).append('\n')
                else -> error("Unsupported SSE field")
            }
        }
    }
}

private class ReplyEvents(private val owner: NativeTurnOwner, private val streamId: String) {
    private var ordinal = 0L
    private var sawDone = false

    fun decode(name: String, data: String, length: Int): NativeTurnEvent? {
        val body = FrameJson(data).parse()
        checkIdentity(body)
        val session = if ("session" in body) body["session"] as Map<*, *> else null
        if (session != null) {
            checkIdentity(session)
            if ("id" in session) require(session["id"] == owner.fence.sessionId)
        }
        if ("recovery_control" in body && body["recovery_control"] != false) return NativeTurnEvent.Failed
        if (name in setOf("token", "done", "stream_end") &&
            (body["error"] != null || "failed" in body && body["failed"] != false ||
                "success" in body && body["success"] != true || "ok" in body && body["ok"] != true)
        ) return NativeTurnEvent.Failed
        return when (name) {
            // The pinned WebUI classifies provider failures on apperror, not the loopback HTTP status.
            "apperror" -> if (body["type"] == "auth_mismatch") {
                NativeTurnEvent.ProviderAuthenticationFailed
            } else NativeTurnEvent.Failed
            "error" -> NativeTurnEvent.Failed
            "cancel" -> NativeTurnEvent.Interrupted
            "token" -> {
                require(!sawDone)
                val text = body["text"] as String
                require(text.length in 1..(MAX_TEXT - length))
                NativeTurnEvent.Delta(ordinal++, text)
            }
            "done", "stream_end" -> {
                val states = listOf("status", "terminal_state").filter { it in body }.map { body[it] as String }
                for (key in listOf("cancelled", "canceled", "interrupted")) {
                    if (key in body && body[key] != false) {
                        require(body[key] == true && states.all { it in setOf("cancelled", "canceled", "interrupted") })
                        return NativeTurnEvent.Interrupted
                    }
                }
                if (states.isNotEmpty() && states.all { it in setOf("cancelled", "canceled", "interrupted") }) {
                    return NativeTurnEvent.Interrupted
                }
                require(states.all { it == "complete" || it == "completed" || it == "success" })
                val fallback = snapshot(body, session, length, name == "done")
                if (name == "stream_end") NativeTurnEvent.Completed(fallback) else {
                    sawDone = true
                    NativeTurnEvent.Done(fallback)
                }
            }
            "interim_assistant", "reasoning", "tool", "tool_complete", "warning", "title", "status",
            "todo_state", "title_status", "context_status", "compressing", "compressed", "metering",
            "runtime_model", "memory_status", "state_saved", "goal", "goal_continue", "pending_steer_leftover",
            "server_turn_started", "session-updated", "bg_task_complete" -> null
            else -> error("Unsupported reply event")
        }
    }

    private fun checkIdentity(fields: Map<*, *>) {
        for (key in listOf("stream_id", "run_id")) if (key in fields) require(fields[key] == streamId)
        for (key in listOf("session_id", "stream_owner_session_id")) {
            if (key in fields) require(fields[key] == owner.fence.sessionId)
        }
        if ("operation_token" in fields) require(fields["operation_token"] == owner.operationToken)
        if ("stream_owner" in fields) require(fields["stream_owner"] == owner.streamOwner)
    }

    private fun snapshot(body: Map<*, *>, session: Map<*, *>?, length: Int, done: Boolean): String {
        val explicit = listOf("text", "final_response", "response", "answer").filter { it in body }
            .map { (body[it] as String).also { value -> require(value.length <= MAX_TEXT) } }
            .filterNot { done && length == 0 && it.isBlank() }.distinct()
        require(explicit.size <= 1)
        val text = explicit.firstOrNull() ?: if (length == 0 && session != null) {
            // Never scan backwards into an earlier turn or stringify tool/structured content.
            require("session_id" in session || "id" in session)
            val last = (session["messages"] as List<*>).last() as Map<*, *>
            checkIdentity(last)
            require(last["role"] == "assistant" && last["display_kind"] != "hidden")
            (last["content"] ?: last["text"]) as String
        } else ""
        require(text.length <= MAX_TEXT)
        return text
    }
}

/** Strict JSON on both Android and the plain JVM (no org.json in the fixture classpath).
 * Reject duplicate keys, malformed escapes and non-object roots. Never coerce numbers to text. */
private class FrameJson(private val source: String) {
    private var pos = 0
    private var remaining = 100_000

    fun parse(): Map<*, *> {
        val result = value(0) as Map<*, *>
        space()
        require(pos == source.length)
        return result
    }

    private fun value(depth: Int): Any? {
        require(depth <= 32 && remaining-- > 0)
        space()
        return when (source[pos]) {
            '{' -> {
                pos++
                val fields = mutableMapOf<String, Any?>()
                if (!take('}')) {
                    do {
                        space()
                        val key = string()
                        require(key !in fields && take(':'))
                        fields[key] = value(depth + 1)
                    } while (take(','))
                    require(take('}'))
                }
                fields
            }
            '[' -> {
                pos++
                val items = mutableListOf<Any?>()
                if (!take(']')) {
                    do { items.add(value(depth + 1)) } while (take(','))
                    require(take(']'))
                }
                items
            }
            '"' -> string()
            else -> {
                val start = pos
                while (pos < source.length && source[pos] !in ",]} \r\n\t") pos++
                when (val atom = source.substring(start, pos)) {
                    "null" -> null
                    "true" -> true
                    "false" -> false
                    else -> { require(NUMBER.matches(atom)); Unit }
                }
            }
        }
    }

    private fun space() {
        while (pos < source.length && source[pos] in " \r\n\t") pos++
    }

    private fun take(c: Char): Boolean {
        space()
        if (source.getOrNull(pos) != c) return false
        pos++
        return true
    }

    private fun string(): String {
        require(source[pos++] == '"')
        val result = StringBuilder()
        while (true) {
            val c = source[pos++]
            require(c >= ' ')
            if (c == '"') break
            if (c != '\\') {
                result.append(c)
                continue
            }
            result.append(when (val escaped = source[pos++]) {
                '"', '/', '\\' -> escaped
                'b' -> '\b'
                'f' -> '\u000c'
                'n' -> '\n'
                'r' -> '\r'
                't' -> '\t'
                'u' -> {
                    val hex = source.substring(pos, pos + 4)
                    require(hex.all { it in "0123456789abcdefABCDEF" })
                    pos += 4
                    hex.toInt(16).toChar()
                }
                else -> error("Invalid escape")
            })
        }
        return result.toString().also { require(Charsets.UTF_8.newEncoder().canEncode(it)) }
    }

    private companion object {
        val NUMBER = Regex("-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
    }
}
