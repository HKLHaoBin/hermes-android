package io.github.hermesandroid

import androidx.annotation.WorkerThread
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionReadFailed
import io.github.hermesandroid.ui.SessionReadResult
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.net.URLEncoder
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ExecutionException
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

internal data class NativeSessionRow(val sessionId: String, val title: String, val preview: String)

internal sealed interface NativeSessionListResult {
    data class Loaded(val rows: List<NativeSessionRow>) : NativeSessionListResult
    data class Failed(val error: HermesFeatureError) : NativeSessionListResult
}

/**
 * Blocking, worker-thread only. Bind one reader to the running service snapshot at admission;
 * discard it and its list on restart. The repository's SessionFence is a separate selection epoch.
 * This is a read dependency for a future host, not an implementation of the write-capable port.
 */
internal class NativeSessionReader(
    private val admitted: HermesRuntime.Snapshot = HermesRuntime.snapshot,
    private val runtime: () -> HermesRuntime.Snapshot = { HermesRuntime.snapshot },
    private val requestTimeoutMillis: Long = 20_000L,
    private val open: (URL) -> HttpURLConnection = { it.openConnection(Proxy.NO_PROXY) as HttpURLConnection },
) {
    private val cookie = admitted.webCookie.substringBefore(';')
    private val cookieValue = cookie.substringAfter('=', "")

    @WorkerThread
    fun listSessions(): NativeSessionListResult = read({ NativeSessionListResult.Failed(it) }) { request ->
        val root = get("/api/sessions", request)
        val seen = mutableSetOf<String>()
        val rows = root.array("sessions").map { item ->
            val row = item.record()
            val id = row.identity()
            require(seen.add(id))
            NativeSessionRow(
                id,
                row.firstText("display_title", "title"),
                row.firstText("preview", "last_message", "last_message_preview"),
            )
        }
        NativeSessionListResult.Loaded(rows)
    }

    @WorkerThread
    fun readSession(intent: ReadSessionIntent): SessionReadResult = read({ error ->
        SessionReadFailed(intent.fence, intent.operationToken, error)
    }) { request ->
        val id = validId(intent.sessionId)
        val encoded = URLEncoder.encode(id, "UTF-8")
        val root = get("/api/session?session_id=$encoded&messages=1", request)
        val session = selectedSession(root, id)
        val messages = session.array("messages").mapIndexedNotNull { index, item ->
            val message = item.record()
            if ("session_id" in message) match(message["session_id"] as String, id)
            // renderHistory excludes hidden records. Never stringify a tool payload or metadata.
            if (message.text("display_kind") == "hidden") return@mapIndexedNotNull null
            val role = when (message["role"]) {
                "user" -> MessageRole.USER
                "assistant" -> MessageRole.ASSISTANT
                "tool" -> MessageRole.TOOL
                else -> error("Unsupported history role")
            }
            val text = message.text("text") ?: message.text("content")
            require(!text.isNullOrBlank())
            // History need not carry message IDs. This is a local list key, not a server receipt.
            MessageState("history:${intent.fence.generation}:$index", role, text)
        }
        val running = session.isRunning()
        val state = SessionState(
            fence = intent.fence,
            title = session.text("title").orEmpty(),
            profileId = if ("profile" in session) session.text("profile") else "default",
            status = if (running) SessionStatus.RUNNING else SessionStatus.READY,
            running = running,
        )
        SessionReadSucceeded(intent.fence, intent.operationToken, SessionReadSnapshot(state, messages))
    }

    @WorkerThread
    internal fun readModelInventory(intent: ReadSessionIntent): NativeModelReadResult = read({ error ->
        NativeModelReadResult.Failed(intent.fence, intent.operationToken, error)
    }) { request ->
        val id = validId(intent.sessionId)
        val encoded = URLEncoder.encode(id, "UTF-8")
        val root = get("/api/session?session_id=$encoded&messages=0", request)
        val session = selectedSession(root, id)
        // Only legacy sessions omit the key. An explicit unknown must not inherit the alias.
        val alias = session.text("provider")
        val selectedProvider = if ("model_provider" in session) session.text("model_provider") else alias
        val current = NativeModelReader.selection(session.text("model"), selectedProvider, alias)

        // Do not even open the second connection after a runtime replacement.
        requireCurrent()
        val catalog = get("/api/models", request)
        if ("session_id" in catalog) match(catalog.identity(), id)
        val inventory = NativeModelCatalog.project(catalog)
        require(inventory.error == null)
        // The mapper only sets a default from these exact options. Check every projected string.
        for (option in inventory.availableModels) {
            safe(option.ref.modelId)
            safe(requireNotNull(option.ref.providerId))
            safe(option.displayName)
        }
        NativeModelReadResult.Loaded(intent.fence, intent.operationToken, inventory.copy(currentModel = current))
    }

    private fun selectedSession(root: Map<*, *>, id: String): Map<*, *> {
        val session = if ("session" in root) {
            require("messages" !in root)
            if ("session_id" in root || "id" in root) match(root.identity(), id)
            root["session"].record()
        } else root
        match(session.identity(), id)
        return session
    }

    private fun <T> read(failed: (HermesFeatureError) -> T, project: (Request) -> T): T = try {
        val request = Request(requestTimeoutMillis)
        val task = network.submit<T> {
            request.remaining()
            requireAdmitted()
            requireCurrent()
            val result = project(request)
            requireCurrent()
            request.remaining()
            result
        }
        try {
            task.get(request.remaining(), TimeUnit.NANOSECONDS).also { request.remaining() }
        } catch (failure: ExecutionException) {
            // Preserve StaleSession from both runtime fences and session identity checks.
            throw (failure.cause ?: failure)
        } catch (interrupted: InterruptedException) {
            Thread.currentThread().interrupt()
            throw interrupted
        } finally {
            // Never interrupt a socket operation or disconnect on the waiting thread.
            if (task.cancel(false)) request.cancel()
        }
    } catch (_: StaleSession) {
        failed(HermesFeatureError(HermesErrorCode.STALE_RESULT, "Session or runtime changed"))
    } catch (_: Exception) {
        // Neither HTTP errors nor parser/transport exceptions are presentation data.
        failed(HermesFeatureError(HermesErrorCode.FAILED, "Session data unavailable"))
    }

    private fun requireAdmitted() {
        require(admitted.phase == HermesRuntime.Phase.RUNNING && admitted.port in 1..65535)
        require(admitted.startedAt > 0 && admitted.runtimeJobId.isNotBlank())
        require(cookie.startsWith("hermes_session=") && cookieValue.isNotEmpty())
        require(admitted.token.isNotEmpty() && admitted.token.all { it in '!'..'~' })
        require(cookie.all { it in '!'..'~' })
    }

    private class StaleSession : Exception()

    private fun requireCurrent() {
        val live = runtime()
        if (live.phase != HermesRuntime.Phase.RUNNING || live.startedAt != admitted.startedAt ||
            live.port != admitted.port || live.pid != admitted.pid || live.runtimeJobId != admitted.runtimeJobId ||
            live.payloadId != admitted.payloadId || live.webCookie != admitted.webCookie || live.token != admitted.token
        ) throw StaleSession()
    }

    private fun match(actual: String, expected: String) {
        if (actual != expected) throw StaleSession()
    }

    private fun validId(id: String): String {
        require(id.length in 1..1024 && id.isNotBlank() && id == id.trim() && id.none { it.isISOControl() })
        require(Charsets.UTF_8.newEncoder().canEncode(id))
        return safe(id)
    }

    private fun Map<*, *>.identity(): String {
        val id = if ("session_id" in this) this["session_id"] else this["id"]
        require(id is String)
        if ("id" in this) match(this["id"] as String, id)
        return validId(id)
    }

    private fun safe(text: String): String {
        require(admitted.token !in text && cookieValue !in text)
        return text
    }

    private fun Map<*, *>.text(key: String): String? = this[key]?.let { safe(it as String) }

    private fun Map<*, *>.firstText(vararg keys: String): String =
        keys.firstNotNullOfOrNull { key -> text(key)?.takeIf { it.isNotEmpty() } }.orEmpty()

    // Same idle signals as _session_was_idle; journal contents are never copied to UI state.
    private fun Map<*, *>.isRunning(): Boolean {
        val pending = this["pending_user_message"]
        require(pending == null || pending is String || pending is Map<*, *>)
        val active = this["active_stream_id"] as String?
        val busy = this["busy"] as Boolean?
        val running = this["running"] as Boolean?
        val nonterminal = listOfNotNull(this["runtime_journal"], this["runtime_journal_snapshot"]).any {
            val journal = it as Map<*, *>
            val lifecycle = journal["lifecycle"] as Map<*, *>?
            val terminal = (journal["terminal"] ?: lifecycle?.get("terminal")) as Boolean?
            terminal != true
        }
        return running == true || busy == true || !active.isNullOrEmpty() ||
            (pending != null && pending != "") || nonterminal
    }

    private fun get(path: String, request: Request): Map<*, *> {
        val bytes = fetch(path, request)
        request.remaining()
        val root = SessionJson(bytes.decodeToString(throwOnInvalidSequence = true)).parse().record()
        request.remaining()
        return root
    }

    private class Request(timeoutMillis: Long) {
        private val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis)
        val active = AtomicReference<HttpURLConnection?>()
        @Volatile private var cancelled = false

        fun remaining(): Long = (deadline - System.nanoTime()).also { check(!cancelled && it > 0) }

        fun disconnect() {
            val connection = active.getAndSet(null) ?: return
            connection.disconnect()
        }

        fun cancel() {
            cancelled = true
            if (active.get() == null) return
            try {
                cleanup.submit { disconnect() }
            } catch (_: RejectedExecutionException) {
                // Saturated cleanup pool: fetch still owns its finally block.
            }
        }
    }

    private fun fetch(path: String, request: Request): ByteArray {
        request.remaining()
        val base = "http://127.0.0.1:${admitted.port}"
        val connection = open(URL(base + path))
        request.active.set(connection)
        return try {
            connection.requestMethod = "GET"
            connection.useCaches = false
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 5_000
            connection.readTimeout = 20_000
            connection.setRequestProperty("Accept", "application/json")
            connection.setRequestProperty("Cookie", cookie)
            connection.setRequestProperty("Origin", base)
            connection.setRequestProperty("Referer", "$base/")
            connection.setRequestProperty("X-Hermes-Session-Token", admitted.token)
            requireCurrent()
            request.remaining()
            check(connection.responseCode == HttpURLConnection.HTTP_OK)
            request.remaining()
            check(connection.contentType?.substringBefore(';')?.trim().equals("application/json", ignoreCase = true))
            readBounded(connection, request)
        } finally {
            request.disconnect()
        }
    }

    private fun readBounded(connection: HttpURLConnection, request: Request): ByteArray {
        val length = connection.getHeaderField("Content-Length")?.toLong()
        require(length == null || length in 1L..MAX_BYTES.toLong())
        val output = ByteArrayOutputStream()
        request.remaining()
        connection.inputStream.use { input ->
            val buffer = ByteArray(8192)
            while (true) {
                val count = input.read(buffer)
                request.remaining()
                if (count == -1) break
                require(count > 0 && output.size() + count <= MAX_BYTES)
                output.write(buffer, 0, count)
            }
        }
        require(length == null || length == output.size().toLong())
        return output.toByteArray()
    }

    private companion object {
        const val MAX_BYTES = 2 * 1024 * 1024

        // Shared across readers. Stuck sockets cannot grow either pool or its backlog.
        val network = workers("session-read")
        val cleanup = workers("session-disconnect")

        fun workers(name: String) = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, name).apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }
    }
}

private fun Any?.record(): Map<*, *> {
    val obj = this as Map<*, *>
    require(obj["error"] == null && ("ok" !in obj || obj["ok"] == true))
    require("success" !in obj || obj["success"] == true)
    return obj
}

private fun Map<*, *>.array(key: String): List<*> = this[key] as List<*>

/** Strict, bounded JSON for the guarded reads. Android JSONObject accepts ambiguous keys and
 * non-JSON syntax, and the local JVM test classpath has no JSON implementation. */
internal class SessionJson(private val source: String) {
    private var pos = 0
    private var remaining = 100_000

    fun parse(): Any? {
        val result = value(0)
        whitespace()
        require(pos == source.length)
        return result
    }

    private fun value(depth: Int): Any? {
        require(depth <= 32 && remaining-- > 0)
        whitespace()
        return when (source[pos]) {
            '{' -> {
                pos++
                val fields = mutableMapOf<String, Any?>()
                if (!take('}')) {
                    do {
                        whitespace()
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
                    do {
                        items.add(value(depth + 1))
                    } while (take(','))
                    require(take(']'))
                }
                items
            }
            '"' -> string()
            else -> {
                val start = pos
                while (pos < source.length && source[pos] !in ",]} \r\n\t") pos++
                when (val token = source.substring(start, pos)) {
                    "null" -> null
                    "true" -> true
                    "false" -> false
                    else -> {
                        require(NUMBER.matches(token))
                        // No numeric field is projected; keep it distinct from strings and null.
                        Unit
                    }
                }
            }
        }
    }

    private fun take(c: Char): Boolean {
        whitespace()
        if (source.getOrNull(pos) != c) return false
        pos++
        return true
    }

    private fun whitespace() {
        while (pos < source.length && source[pos] in " \r\n\t") pos++
    }

    private fun string(): String {
        require(source[pos++] == '"')
        val text = StringBuilder()
        while (true) {
            val c = source[pos++]
            require(c >= ' ')
            if (c == '"') break
            if (c != '\\') {
                text.append(c)
                continue
            }
            text.append(when (val escape = source[pos++]) {
                '"', '\\', '/' -> escape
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
                else -> error("Invalid JSON escape")
            })
        }
        val result = text.toString()
        require(Charsets.UTF_8.newEncoder().canEncode(result))
        return result
    }

    private companion object {
        val NUMBER = Regex("-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
    }
}
