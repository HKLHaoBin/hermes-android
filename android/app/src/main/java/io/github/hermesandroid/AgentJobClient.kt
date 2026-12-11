package io.github.hermesandroid

import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStream
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.util.regex.Pattern

/** Small authenticated HTTP client for the local Hermes WebUI Agent endpoints. */
class AgentJobClient(private val runtime: () -> HermesRuntime.Snapshot) {
    data class SessionStatus(
        val running: Boolean,
        val streamId: String?,
        val error: String? = null,
        val workspace: String? = null,
        val model: String? = null,
        val modelProvider: String? = null,
        val profile: String? = null,
        val journalStreamId: String? = null,
        val journalRunId: String? = null,
        val journalMirrorToken: String? = null,
        val journalExecutionGeneration: String? = null,
        val journalTerminal: Boolean = false,
        val journalNonterminal: Boolean = false,
        val journalTerminalState: String? = null,
        val pendingUserMessage: String? = null,
        val pendingGoalContinuationId: String? = null,
        val pendingOperationToken: String? = null,
        val composerDraftText: String? = null,
        val composerDraftGoalContinuationId: String? = null,
        val composerDraftOperationToken: String? = null,
    )

    data class RunIdentity(
        val streamId: String,
        val runId: String? = null,
        val mirrorToken: String? = null,
        val executionGeneration: String? = null,
    ) {
        val ownerTuple: List<String?> get() = listOf(runId, mirrorToken, streamId, executionGeneration)
        /** The pinned WebUI contract identifies a run by stream_id + run_id. */
        val hasSafeOwnerTuple: Boolean
            get() = streamId.isNotBlank() && !runId.isNullOrBlank()
        val hasCompleteOwnerTuple: Boolean
            get() = hasSafeOwnerTuple && !mirrorToken.isNullOrBlank()
                && !executionGeneration.isNullOrBlank()
    }

    data class StreamStatus(
        val active: Boolean,
        val terminal: Boolean,
        val terminalState: String?,
        val identity: RunIdentity,
    )

    enum class CancelResult { CONFIRMED, NOT_ACTIVE, DELIVERY_UNCERTAIN }

    fun start(payload: AgentJobPayload, captured: SessionStatus? = null): RunIdentity? {
        val session = captured ?: sessionStatus(payload.sessionId)
        check(!session.running && !session.journalNonterminal) { "Agent session already running" }
        val body = JSONObject().apply {
            put("session_id", payload.sessionId)
            put("message", payload.prompt)
            put("workspace", session.workspace ?: JSONObject.NULL)
            put("model", session.model ?: JSONObject.NULL)
            put("model_provider", session.modelProvider ?: JSONObject.NULL)
            put("profile", session.profile ?: payload.profileId)
            put("goal_continuation_id", payload.goalContinuationId ?: "")
        }
        val result = request("POST", "/api/chat/start", body, csrf = true)
        val nested = result.optJSONObject("stream")
        val streamId = result.nonBlank("stream_id") ?: result.nonBlank("id") ?: nested?.nonBlank("id")
            ?: return null
        val responseIdentity = RunIdentity(
            streamId = streamId,
            runId = result.nonBlank("run_id") ?: result.nonBlank("runId"),
            mirrorToken = result.nonBlank("mirror_token") ?: result.nonBlank("mirrorToken"),
            executionGeneration = result.nonBlank("execution_generation") ?: result.nonBlank("generation"),
        )
        val status = runCatching { streamStatus(payload.sessionId, responseIdentity) }.getOrNull()
        return (status?.identity ?: responseIdentity).takeIf { it.hasSafeOwnerTuple }
    }

    fun admissionSnapshot(session: SessionStatus): AgentAdmissionSnapshot = AgentAdmissionSnapshot(
        running = session.running,
        activeStreamId = session.streamId,
        pendingUserMessage = session.pendingUserMessage,
        pendingGoalContinuationId = session.pendingGoalContinuationId,
        journalStreamId = session.journalStreamId,
        journalRunId = session.journalRunId,
        journalTerminal = session.journalTerminal,
        journalNonterminal = session.journalNonterminal,
    )

    fun sessionStatus(sessionId: String): SessionStatus {
        val encoded = URLEncoder.encode(sessionId, StandardCharsets.UTF_8.name())
        val result = request("GET", "/api/session?session_id=$encoded&messages=0")
        val session = result.optJSONObject("session") ?: result
        val streamId = session.nonBlank("active_stream_id") ?: session.nonBlank("active_stream") ?: session.nonBlank("stream_id")
        val journal = session.optJSONObject("runtime_journal")
        val snapshot = session.optJSONObject("runtime_journal_snapshot")
        val snapshotIdentity = snapshot?.optJSONObject("identity")
            ?: snapshot?.optJSONObject("anchor_activity_scene")?.optJSONObject("identity")
        val journalIdentity = journal?.optJSONObject("identity")
            ?: journal?.optJSONObject("anchor_activity_scene")?.optJSONObject("identity")
        val journalStreamId = snapshot?.nonBlank("stream_id") ?: snapshot?.nonBlank("run_id")
            ?: snapshotIdentity?.nonBlank("stream_id")
            ?: journal?.nonBlank("stream_id") ?: journalIdentity?.nonBlank("stream_id")
            ?: journal?.nonBlank("run_id") ?: journalIdentity?.nonBlank("run_id")
        val journalRunId = snapshot?.nonBlank("run_id") ?: snapshotIdentity?.nonBlank("run_id")
            ?: journal?.nonBlank("run_id") ?: journalIdentity?.nonBlank("run_id")
        val journalMirrorToken = snapshot?.nonBlank("mirror_token") ?: snapshotIdentity?.nonBlank("mirror_token")
            ?: journal?.nonBlank("mirror_token") ?: journalIdentity?.nonBlank("mirror_token")
        val journalExecutionGeneration = snapshot?.nonBlank("execution_generation")
            ?: snapshot?.nonBlank("generation") ?: snapshotIdentity?.nonBlank("execution_generation")
            ?: snapshotIdentity?.nonBlank("generation") ?: journal?.nonBlank("execution_generation")
            ?: journal?.nonBlank("generation") ?: journalIdentity?.nonBlank("execution_generation")
            ?: journalIdentity?.nonBlank("generation")
        val pending = session.opt("pending_user_message")
        val pendingUserMessage = when (pending) {
            is JSONObject -> pending.nonBlank("text") ?: pending.nonBlank("message")
            is String -> pending.takeIf { it.isNotBlank() }
            else -> null
        }
        val pendingGoalContinuationId = (pending as? JSONObject)?.nonBlank("goal_continuation_id")
        val pendingOperationToken = (pending as? JSONObject)?.nonBlank("operation_token")
        val draft = session.optJSONObject("composer_draft")
        val composerDraftText = draft?.nonBlank("text")
        val composerDraftGoalContinuationId = draft?.nonBlank("goal_continuation_id")
        val composerDraftOperationToken = draft?.nonBlank("operation_token")
        val running = if (session.has("running")) {
            session.optBoolean("running", false)
        } else {
            streamId != null || !session.isNull("pending_user_message") || session.optBoolean("busy", false)
        }
        val snapshotTerminal = snapshot?.optBoolean("terminal", false) == true
            || snapshot?.optJSONObject("lifecycle")?.optBoolean("terminal", false) == true
        val journalSummaryTerminal = journal?.optBoolean("terminal", false) == true
        return SessionStatus(
            running = running,
            streamId = streamId,
            workspace = session.nonBlank("workspace"),
            model = session.nonBlank("model"),
            modelProvider = session.nonBlank("model_provider") ?: session.nonBlank("provider"),
            profile = session.nonBlank("profile"),
            journalStreamId = journalStreamId,
            journalRunId = journalRunId,
            journalMirrorToken = journalMirrorToken,
            journalExecutionGeneration = journalExecutionGeneration,
            journalTerminal = snapshotTerminal || journalSummaryTerminal,
            journalNonterminal = (snapshot != null && !snapshotTerminal)
                || (journal != null && !journalSummaryTerminal),
            journalTerminalState = snapshot?.nonBlank("terminal_state")
                ?: snapshot?.optJSONObject("lifecycle")?.nonBlank("terminal_state")
                ?: journal?.nonBlank("terminal_state"),
            pendingUserMessage = pendingUserMessage,
            pendingGoalContinuationId = pendingGoalContinuationId,
            pendingOperationToken = pendingOperationToken,
            composerDraftText = composerDraftText,
            composerDraftGoalContinuationId = composerDraftGoalContinuationId,
            composerDraftOperationToken = composerDraftOperationToken,
        )
    }

    /** Read only this admitted run's journal; session idleness is not an outcome. */
    fun streamStatus(sessionId: String, streamId: String?): StreamStatus =
        streamStatus(sessionId, RunIdentity(requireNotNull(streamId) { "Agent stream identity unavailable" }))

    fun streamStatus(sessionId: String, expected: RunIdentity): StreamStatus {
        // /api/chat/stream/status on the pinned WebUI returns stream_id plus a
        // journal containing session_id/run_id/terminal fields. Mirror and
        // execution-generation fields are optional extensions, not admission
        // requirements.
        require(expected.streamId.isNotBlank()) { "Agent stream identity unavailable" }
        val encoded = URLEncoder.encode(expected.streamId, StandardCharsets.UTF_8.name())
        val result = request("GET", "/api/chat/stream/status?stream_id=$encoded")
        val observedStreamId = result.nonBlank("stream_id")
        if (observedStreamId != null) check(observedStreamId == expected.streamId) {
            "Agent stream identity changed"
        }
        check(observedStreamId != null) { "Agent stream identity unavailable" }
        val journal = result.optJSONObject("journal")
        val journalAnchorIdentity = journal?.optJSONObject("anchor_activity_scene")?.optJSONObject("identity")
        val journalIdentity = journal?.optJSONObject("identity")
            ?: journalAnchorIdentity
        val observedSessionId = journal?.nonBlank("session_id")
            ?: journalIdentity?.nonBlank("session_id")
        val observedRunId = journal?.nonBlank("run_id") ?: journalIdentity?.nonBlank("run_id")
        val observedMirrorToken = journal?.nonBlank("mirror_token")
            ?: journalIdentity?.nonBlank("mirror_token") ?: result.nonBlank("mirror_token")
        val observedExecutionGeneration = journal?.nonBlank("execution_generation")
            ?: journal?.nonBlank("generation") ?: journalIdentity?.nonBlank("execution_generation")
            ?: journalIdentity?.nonBlank("generation") ?: result.nonBlank("execution_generation")
            ?: result.nonBlank("generation")
        // The caller's expected tuple is not a server ownership receipt. Even
        // a terminal reply needs the pinned journal's session/run plus the
        // response stream id; missing fields leave custody uncertain.
        check(journal != null && observedSessionId != null && observedRunId != null) {
            "Agent journal identity unavailable"
        }
        for (owner in listOfNotNull(journal, journalIdentity, journalAnchorIdentity, result)) {
            val ownerStreamId = owner.nonBlank("stream_id")
            val ownerSessionId = owner.nonBlank("session_id")
            val ownerRunId = owner.nonBlank("run_id")
            if (ownerStreamId != null) check(ownerStreamId == observedStreamId) {
                "Agent journal stream identity changed"
            }
            if (ownerSessionId != null) check(ownerSessionId == observedSessionId) {
                "Agent journal session identity changed"
            }
            if (ownerRunId != null) check(ownerRunId == observedRunId) {
                "Agent journal run identity changed"
            }
            val ownerMirrorToken = owner.nonBlank("mirror_token")
            val ownerGeneration = owner.nonBlank("execution_generation") ?: owner.nonBlank("generation")
            if (ownerMirrorToken != null) check(ownerMirrorToken == observedMirrorToken) {
                "Agent journal mirror identity changed"
            }
            if (ownerGeneration != null) check(ownerGeneration == observedExecutionGeneration) {
                "Agent journal execution generation changed"
            }
        }
        if (observedRunId != null && expected.runId != null) check(observedRunId == expected.runId) {
            "Agent journal run identity changed"
        }
        if (observedMirrorToken != null && expected.mirrorToken != null) check(observedMirrorToken == expected.mirrorToken) {
            "Agent journal mirror identity changed"
        }
        if (observedExecutionGeneration != null && expected.executionGeneration != null) check(
            observedExecutionGeneration == expected.executionGeneration,
        ) {
            "Agent execution generation changed"
        }
        if (observedSessionId != null) check(observedSessionId == sessionId) {
            "Agent journal session identity changed"
        }
        val identity = RunIdentity(
            streamId = observedStreamId,
            runId = observedRunId,
            mirrorToken = observedMirrorToken ?: expected.mirrorToken,
            executionGeneration = observedExecutionGeneration ?: expected.executionGeneration,
        )
        val terminal = result.optBoolean("terminal", false)
            || journal?.optBoolean("terminal", false) == true
        val terminalState = result.nonBlank("terminal_state")
            ?: journal?.nonBlank("terminal_state")
        return StreamStatus(result.optBoolean("active", false), terminal, terminalState, identity)
    }

    fun cancel(identity: RunIdentity?): CancelResult {
        if (identity == null || !identity.hasSafeOwnerTuple) return CancelResult.DELIVERY_UNCERTAIN
        val encoded = URLEncoder.encode(identity.streamId, StandardCharsets.UTF_8.name())
        return try {
            val result = request("GET", "/api/chat/cancel?stream_id=$encoded")
            when {
                result.optBoolean("cancelled", false) -> CancelResult.CONFIRMED
                result.optBoolean("no_active_stream", false) || result.optString("status") == "no_active_stream" -> CancelResult.NOT_ACTIVE
                else -> CancelResult.DELIVERY_UNCERTAIN
            }
        } catch (_: Throwable) {
            CancelResult.DELIVERY_UNCERTAIN
        }
    }

    private fun JSONObject.nonBlank(key: String): String? {
        return when (val value = opt(key)) {
            is String -> value.takeIf { it.isNotBlank() && it != "null" }
            is Number -> value.toString()
            else -> null
        }
    }

    private fun request(method: String, path: String, body: JSONObject? = null, csrf: Boolean = false): JSONObject {
        val snapshot = runtime()
        require(snapshot.phase == HermesRuntime.Phase.RUNNING) { "Hermes runtime is not running" }
        require(snapshot.port > 0 && snapshot.webCookie.isNotBlank()) { "Hermes runtime session is unavailable" }
        val base = "http://127.0.0.1:${snapshot.port}"
        val connection = (URL(base + path).openConnection() as HttpURLConnection).apply {
            requestMethod = method
            connectTimeout = 5_000
            readTimeout = 20_000
            instanceFollowRedirects = false
            setRequestProperty("Accept", "application/json")
            setRequestProperty("Cookie", snapshot.webCookie)
            setRequestProperty("Origin", base)
            setRequestProperty("Referer", "$base/")
            if (snapshot.token.isNotBlank()) setRequestProperty("X-Hermes-Session-Token", snapshot.token)
        }
        try {
            if (csrf) connection.setRequestProperty("X-Hermes-CSRF-Token", csrfToken(snapshot))
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val code = connection.responseCode
            val text = readLimited(if (code >= 400) connection.errorStream else connection.inputStream)
            if (code !in 200..299) throw IllegalStateException("Hermes Agent HTTP $code")
            return if (text.isBlank()) JSONObject() else JSONObject(text)
        } finally {
            connection.disconnect()
        }
    }

    private fun csrfToken(snapshot: HermesRuntime.Snapshot): String {
        val base = "http://127.0.0.1:${snapshot.port}"
        val connection = (URL("$base/").openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 5_000
            readTimeout = 10_000
            setRequestProperty("Accept", "text/html")
            setRequestProperty("Cookie", snapshot.webCookie)
            setRequestProperty("Origin", base)
            setRequestProperty("Referer", "$base/")
        }
        return try {
            val html = readLimited(connection.inputStream)
            CSRF_PATTERN.matcher(html).takeIf { it.find() }?.group(1).orEmpty()
        } finally {
            connection.disconnect()
        }
    }

    private fun readLimited(stream: InputStream?): String {
        if (stream == null) return ""
        val output = StringBuilder()
        BufferedReader(InputStreamReader(stream, Charsets.UTF_8)).use { reader ->
            val buffer = CharArray(4096)
            while (output.length < MAX_RESPONSE_CHARS) {
                val read = reader.read(buffer)
                if (read <= 0) break
                output.append(buffer, 0, minOf(read, MAX_RESPONSE_CHARS - output.length))
            }
        }
        return output.toString()
    }

    companion object {
        private const val MAX_RESPONSE_CHARS = 2 * 1024 * 1024
        private val CSRF_PATTERN = Pattern.compile("csrfToken\\s*:\\s*[\\\"']([^\\\"']+)[\\\"']")
    }
}
