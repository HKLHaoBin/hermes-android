package io.github.hermesandroid

import android.os.Looper
import androidx.annotation.WorkerThread
import io.github.hermesandroid.ui.ModelRef
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL
import java.net.URLEncoder
import java.util.Collections
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/** One exchange per admitted runtime. The adapter owns session fences, model policy and readback.
 * Use a fresh Operation per call and recheck ownership before consuming a decoded reply. */
internal class NativeModelExchange(
    private val admitted: HermesRuntime.Snapshot = HermesRuntime.snapshot,
    private val runtime: () -> HermesRuntime.Snapshot = { HermesRuntime.snapshot },
    private val timeoutMillis: Long = 20_000L,
    private val onWorker: () -> Boolean = { Thread.currentThread() !== Looper.getMainLooper().thread },
    private val open: (URL) -> HttpURLConnection = { it.openConnection(Proxy.NO_PROXY) as HttpURLConnection },
) {
    class Operation
    private val generation = Any()

    sealed class Result {
        object NotDispatched : Result()
        object ReadFailed : Result()
        object Uncertain : Result()

        /** Transport only; never a persistence receipt. Do not publish the document to UI or logs. */
        class Decoded internal constructor(
            internal val owner: Any,
            val operation: Operation,
            val document: Map<*, *>,
        ) : Result()
    }

    fun isCurrent(reply: Result.Decoded, operation: Operation): Boolean =
        reply.owner === generation && reply.operation === operation && current()

    @WorkerThread
    fun updateSessionModel(operation: Operation, sessionId: String, model: ModelRef): Result =
        run(operation, Route.SESSION, model, sessionId = sessionId)

    @WorkerThread
    fun updateDefaultModel(operation: Operation, model: ModelRef): Result =
        run(operation, Route.DEFAULT, model)

    @WorkerThread
    fun readEffort(operation: Operation, model: ModelRef): Result = run(operation, Route.READ, model)

    @WorkerThread
    fun writeEffort(operation: Operation, model: ModelRef, effort: String): Result =
        run(operation, Route.WRITE, model, effort = effort)

    private enum class Route(val path: String) {
        SESSION("/api/session/update"), DEFAULT("/api/default-model"),
        READ("/api/reasoning"), WRITE("/api/reasoning"),
    }

    private fun current(): Boolean {
        val live = runtime()
        return live.phase == HermesRuntime.Phase.RUNNING && admitted.phase == live.phase &&
            live.startedAt == admitted.startedAt && live.runtimeJobId == admitted.runtimeJobId &&
            live.payloadId == admitted.payloadId && live.port == admitted.port && live.pid == admitted.pid &&
            live.token == admitted.token && live.webCookie == admitted.webCookie
    }

    private fun run(
        operation: Operation, route: Route, model: ModelRef, sessionId: String? = null, effort: String? = null,
    ): Result {
        if (!onWorker() || Thread.currentThread().isInterrupted || timeoutMillis !in 1L..60_000L) {
            return Result.NotDispatched
        }
        val call = Call(timeoutMillis)
        val task = try {
            network.submit<Map<*, *>> { execute(call, route, model, sessionId, effort) }
        } catch (_: RejectedExecutionException) {
            return Result.NotDispatched
        }
        return try {
            val document = task.get(call.remaining(), TimeUnit.NANOSECONDS)
            check(current())
            call.remaining()
            Result.Decoded(generation, operation, document)
        } catch (failure: Exception) {
            val dispatched = call.abort()
            task.cancel(false)
            if (failure is InterruptedException) Thread.currentThread().interrupt()
            when {
                dispatched -> Result.Uncertain
                route == Route.READ -> Result.ReadFailed
                else -> Result.NotDispatched
            }
        }
    }

    private fun execute(
        call: Call, route: Route, model: ModelRef, sessionId: String?, effort: String?,
    ): Map<*, *> {
        call.remaining()
        require(admitted.port in 1..65535 && admitted.startedAt > 0)
        require(admitted.runtimeJobId.length in 1..1024 && admitted.runtimeJobId.isNotBlank())
        require(admitted.webCookie.length <= 8192 && header(admitted.token))
        val cookie = admitted.webCookie.substringBefore(';')
        val value = cookie.removePrefix("hermes_session=")
        require(value != cookie && header(value) && value.none { it in "\",\\" })
        check(current())

        fun field(text: String?, limit: Int): String {
            require(text != null && text.length in 1..limit && text.isNotBlank() && text.trim() == text)
            require(text.none { it.isISOControl() } && Charsets.UTF_8.newEncoder().canEncode(text))
            require(admitted.token !in text && value !in text)
            return text
        }
        val id = field(model.modelId, 512)
        val provider = field(model.providerId, 256)
        val body = when (route) {
            Route.SESSION -> json("session_id" to field(sessionId, 1024), "model" to id, "model_provider" to provider)
            Route.DEFAULT -> json("model" to id, "provider" to provider)
            // Only an explicit empty effort clears the override; "none" is a separate setting.
            Route.WRITE -> json("effort" to (if (effort == "") "" else field(effort, 256)), "model" to id, "provider" to provider)
            Route.READ -> null
        }
        val path = if (route == Route.READ) {
            route.path + "?model=" + URLEncoder.encode(id, "UTF-8") + "&provider=" + URLEncoder.encode(provider, "UTF-8")
        } else route.path
        val csrf = if (body != null) {
            val html = exchange(call, cookie, "/", null, null)
            val marker = CSRF_KEY.findAll(html).single()
            val token = requireNotNull(CSRF_VALUE.matchAt(html, marker.range.last + 1)).groupValues[2]
            require(header(token))
            token
        } else null
        val reply = exchange(call, cookie, path, body, csrf)
        check(current())
        call.remaining()
        val root = SessionJson(reply).parse() as Map<*, *>
        require(root["error"] == null && ("ok" !in root || root["ok"] == true))
        require("success" !in root || root["success"] == true)

        // Check decoded names as well as values (including JSON escapes). Session updates can
        // include history. Never carry it into a model receipt or stringify a server response.
        fun clean(item: Any?): Any? {
            call.remaining()
            return when (item) {
                is String -> item.also { require(admitted.token !in it && value !in it && (csrf == null || csrf !in it)) }
                is List<*> -> Collections.unmodifiableList(item.map { clean(it) })
                is Map<*, *> -> {
                    val fields = mutableMapOf<String, Any?>()
                    for ((key, child) in item) {
                        val name = clean(key) as String
                        val decoded = clean(child)
                        if (name != "messages") fields[name] = decoded
                    }
                    Collections.unmodifiableMap(fields)
                }
                else -> item
            }
        }
        return clean(root) as Map<*, *>
    }

    private fun header(text: String) = text.length in 1..4096 && text.all { it in '!'..'~' }

    // Keys are fixed above; field() has already rejected control characters and malformed UTF-16.
    private fun json(vararg fields: Pair<String, String>): ByteArray =
        fields.joinToString(",", "{", "}") { (key, text) ->
            val escaped = text.replace("\\", "\\\\").replace("\"", "\\\"")
            "\"$key\":\"$escaped\""
        }.encodeToByteArray()

    private fun exchange(call: Call, cookie: String, path: String, body: ByteArray?, csrf: String?): String {
        check(current())
        call.remaining()
        val base = "http://127.0.0.1:${admitted.port}"
        val media = if (path == "/") "text/html" else "application/json"
        val connection = open(URL(base + path))
        call.active.set(connection)
        try {
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            connection.connectTimeout = 5_000
            connection.readTimeout = 20_000
            connection.requestMethod = if (body == null) "GET" else "POST"
            connection.setRequestProperty("Cookie", cookie)
            connection.setRequestProperty("Origin", base)
            connection.setRequestProperty("Referer", "$base/")
            connection.setRequestProperty("X-Hermes-Session-Token", admitted.token)
            connection.setRequestProperty("Accept", media)
            if (body != null) {
                connection.setRequestProperty("X-Hermes-CSRF-Token", requireNotNull(csrf))
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                connection.doOutput = true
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

        // The output stream itself can send headers. Race cancellation against that boundary.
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
                    // The network worker also owns disconnect in finally.
                }
            }
            return previous == Phase.DISPATCHED
        }
    }

    private companion object {
        const val MAX_BYTES = 2 * 1024 * 1024
        val CSRF_KEY = Regex("""\bcsrfToken\s*:\s*""")
        val CSRF_VALUE = Regex("""(["'])([^"']{1,4096})\1""")
        val network = workers("model-exchange")
        val cleanup = workers("model-disconnect")

        fun workers(name: String) = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, name).apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }
    }
}
