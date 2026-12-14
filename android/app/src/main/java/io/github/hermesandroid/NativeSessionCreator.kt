package io.github.hermesandroid

import android.os.Looper
import androidx.annotation.WorkerThread
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/** One creator per admitted runtime. The caller owns a fresh positive operation number per
 * explicit action, not a session fence or a server idempotency key. Never replay Uncertain.
 * Created supplies only the identity for a subsequent fenced read, not a ready session. */
internal class NativeSessionCreator(
    private val admitted: HermesRuntime.Snapshot = HermesRuntime.snapshot,
    private val runtime: () -> HermesRuntime.Snapshot = { HermesRuntime.snapshot },
    private val timeoutMillis: Long = 20_000L,
    private val onWorker: () -> Boolean = { Thread.currentThread() !== Looper.getMainLooper().thread },
    private val open: (URL) -> HttpURLConnection = { it.openConnection(Proxy.NO_PROXY) as HttpURLConnection },
) {
    class Generation
    private val generation = Generation()

    sealed class Result(val operationToken: Long, val generation: Generation) {
        class NotDispatched(token: Long, owner: Generation) : Result(token, owner)
        class Uncertain(token: Long, owner: Generation) : Result(token, owner)
        class Created(token: Long, owner: Generation, val sessionId: String) : Result(token, owner)
    }

    /** Check again at consumption, including when a newer operation superseded the caller. */
    fun isCurrent(result: Result, operationToken: Long): Boolean =
        result.generation === generation && result.operationToken == operationToken && current()

    private fun current(): Boolean {
        val live = runtime()
        return live.phase == HermesRuntime.Phase.RUNNING && live.startedAt == admitted.startedAt &&
            live.runtimeJobId == admitted.runtimeJobId && live.payloadId == admitted.payloadId &&
            live.port == admitted.port && live.pid == admitted.pid && live.token == admitted.token &&
            live.webCookie == admitted.webCookie
    }

    @WorkerThread
    fun create(operationToken: Long): Result {
        val rejected = Result.NotDispatched(operationToken, generation)
        if (operationToken <= 0 || !onWorker() || Thread.currentThread().isInterrupted || timeoutMillis !in 1L..60_000L) {
            return rejected
        }
        val call = Call(timeoutMillis)
        val task = try {
            network.submit<String> { execute(call) }
        } catch (_: RejectedExecutionException) {
            return rejected
        }
        return try {
            val id = task.get(call.remaining(), TimeUnit.NANOSECONDS)
            call.remaining()
            Result.Created(operationToken, generation, id)
        } catch (failure: Exception) {
            val dispatched = call.abort()
            task.cancel(false)
            if (failure is InterruptedException) Thread.currentThread().interrupt()
            if (dispatched) Result.Uncertain(operationToken, generation) else rejected
        }
    }

    private fun execute(call: Call): String {
        call.remaining()
        require(admitted.phase == HermesRuntime.Phase.RUNNING && admitted.port in 1..65535)
        require(admitted.startedAt > 0 && admitted.runtimeJobId.isNotBlank())
        require(admitted.webCookie.length <= 8192 && header(admitted.token))
        val cookie = admitted.webCookie.substringBefore(';')
        val value = cookie.removePrefix("hermes_session=")
        require(value != cookie && header(value) && value.none { it in "\",\\" })
        val html = exchange(call, cookie, null)
        val marker = CSRF_KEY.findAll(html).singleOrNull() ?: error("Missing or ambiguous CSRF")
        val csrf = CSRF_VALUE.matchAt(html, marker.range.last + 1)?.groupValues?.get(2)
        require(csrf != null && header(csrf))
        val reply = exchange(call, cookie, csrf)
        val id = CreationReply(reply).identity()
        require(admitted.token !in id && value !in id && csrf !in id)
        check(current())
        call.remaining()
        return id
    }

    private fun header(text: String) = text.length in 1..4096 && text.all { it in '!'..'~' }

    private fun exchange(call: Call, cookie: String, csrf: String?): String {
        check(current())
        call.remaining()
        val base = "http://127.0.0.1:${admitted.port}"
        val path = if (csrf == null) "/" else "/api/session/new"
        val media = if (csrf == null) "text/html" else "application/json"
        val connection = open(URL(base + path))
        call.active.set(connection)
        try {
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            connection.connectTimeout = 5_000
            connection.readTimeout = 20_000
            connection.requestMethod = if (csrf == null) "GET" else "POST"
            connection.setRequestProperty("Cookie", cookie)
            connection.setRequestProperty("Origin", base)
            connection.setRequestProperty("Referer", "$base/")
            connection.setRequestProperty("X-Hermes-Session-Token", admitted.token)
            connection.setRequestProperty("Accept", media)
            if (csrf != null) {
                connection.setRequestProperty("X-Hermes-CSRF-Token", csrf)
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                connection.doOutput = true
                // Stream a single fixed body; do not give the HTTP client a buffered replay body.
                val body = """{"worktree":false}""".encodeToByteArray()
                connection.setFixedLengthStreamingMode(body.size)
                check(current())
                call.beginDispatch()
                connection.outputStream.use { output ->
                    check(current())
                    call.remaining()
                    output.write(body)
                }
            }
            check(current())
            call.remaining()
            check(connection.responseCode == HttpURLConnection.HTTP_OK)
            check(connection.contentType?.substringBefore(';')?.trim().equals(media, ignoreCase = true))
            val length = connection.getHeaderField("Content-Length")?.toLong()
            require(length == null || length in 1L..MAX_BYTES.toLong())
            val bytes = ByteArrayOutputStream()
            connection.inputStream.use { input ->
                val buffer = ByteArray(8192)
                while (true) {
                    call.remaining()
                    val count = input.read(buffer)
                    if (count == -1) break
                    require(count > 0 && bytes.size() + count <= MAX_BYTES)
                    bytes.write(buffer, 0, count)
                }
            }
            require(length == null || length == bytes.size().toLong())
            call.remaining()
            return bytes.toByteArray().decodeToString(throwOnInvalidSequence = true)
        } finally {
            call.disconnect()
        }
    }

    private enum class Phase { BEFORE, DISPATCHED, CANCELLED }

    private class Call(timeoutMillis: Long) {
        private val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis)
        private val phase = AtomicReference(Phase.BEFORE)
        val active = AtomicReference<HttpURLConnection?>()

        fun remaining(): Long = (deadline - System.nanoTime()).also { check(it > 0 && phase.get() != Phase.CANCELLED) }

        // Linearize timeout against the first operation that might put POST headers on the wire.
        fun beginDispatch() {
            remaining()
            check(phase.compareAndSet(Phase.BEFORE, Phase.DISPATCHED))
            remaining()
        }

        fun disconnect() = active.getAndSet(null)?.disconnect()

        fun abort(): Boolean {
            val previous = phase.getAndSet(Phase.CANCELLED)
            if (active.get() != null) {
                try {
                    cleanup.execute { disconnect() }
                } catch (_: RejectedExecutionException) {
                    // The exchange still disconnects in finally. Never block the caller on cleanup.
                }
            }
            return previous == Phase.DISPATCHED
        }
    }

    private companion object {
        const val MAX_BYTES = 2 * 1024 * 1024
        val CSRF_KEY = Regex("""\bcsrfToken\s*:\s*""")
        val CSRF_VALUE = Regex("""(["'])([^"']{1,4096})\1""")
        val network = workers("session-create")
        val cleanup = workers("session-create-disconnect")

        fun workers(name: String) = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, name).apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }
    }
}

/** The reader's decoder is file-private. Validate the entire document, including ignored fields;
 * Android JSONObject permits duplicate names and is not available to plain JVM fixtures. */
private class CreationReply(private val text: String) {
    private var pos = 0
    private var budget = 100_000

    fun identity(): String {
        val root = read(0) as Map<*, *>
        space()
        require(pos == text.length)
        val session = root["session"] as Map<*, *>
        val id = session["session_id"] as String
        require(id.length in 1..1024 && id.isNotBlank() && id.trim() == id && id.none { it.isISOControl() })
        for (record in listOf(root, session)) {
            require(record["error"] == null)
            for (flag in listOf("ok", "success")) require(flag !in record || record[flag] == true)
            for (alias in listOf("session_id", "id")) require(alias !in record || record[alias] == id)
        }
        return id
    }

    private fun read(depth: Int): Any? {
        require(depth <= 32 && budget-- > 0)
        space()
        return when {
            take('{') -> {
                val fields = HashMap<String, Any?>()
                if (!take('}')) {
                    do {
                        val key = string()
                        require(key !in fields && take(':'))
                        fields[key] = read(depth + 1)
                    } while (take(','))
                    require(take('}'))
                }
                fields
            }
            take('[') -> {
                if (!take(']')) {
                    do { read(depth + 1) } while (take(','))
                    require(take(']'))
                }
                Unit
            }
            text[pos] == '"' -> string()
            else -> {
                val atom = ATOM.matchAt(text, pos) ?: error("Invalid JSON")
                pos = atom.range.last + 1
                when (atom.value) {
                    "true" -> true
                    "false" -> false
                    "null" -> null
                    else -> Unit
                }
            }
        }
    }

    private fun space() {
        while (pos < text.length && text[pos] in " \r\n\t") pos++
    }

    private fun take(c: Char): Boolean {
        space()
        if (text.getOrNull(pos) != c) return false
        pos++
        return true
    }

    private fun string(): String {
        require(take('"'))
        val out = StringBuilder()
        while (true) {
            val c = text[pos++]
            require(c >= ' ')
            if (c == '"') return out.toString().also { require(Charsets.UTF_8.newEncoder().canEncode(it)) }
            if (c != '\\') {
                out.append(c)
            } else {
                val escaped = text[pos++]
                if (escaped == 'u') {
                    val hex = text.substring(pos, pos + 4)
                    require(hex.all { it in "0123456789abcdefABCDEF" })
                    out.append(hex.toInt(16).toChar())
                    pos += 4
                } else {
                    val index = "\"\\/bfnrt".indexOf(escaped)
                    require(index >= 0)
                    out.append("\"\\/\b\u000c\n\r\t"[index])
                }
            }
        }
    }

    private companion object {
        val ATOM = Regex("""true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?""")
    }
}
