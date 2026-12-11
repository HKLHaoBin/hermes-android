package io.github.hermesandroid

import android.content.Context
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.util.regex.Pattern

/** App-private payload storage for Agent jobs; the JobLedger stores metadata only. */
class AgentJobPayloadStore(context: Context) {
    private val root = File(context.applicationContext.filesDir, "agent-jobs")

    fun save(payloadRef: String, payload: AgentJobPayload) {
        requireValidRef(payloadRef)
        require(payload.profileId.isNotBlank()) { "profileId must not be blank" }
        require(payload.sessionId.isNotBlank()) { "sessionId must not be blank" }
        require(payload.prompt.isNotBlank()) { "prompt must not be blank" }
        root.mkdirs()
        val target = file(payloadRef)
        val temporary = File(root, ".${target.name}.tmp")
        val body = JSONObject().apply {
            put("profileId", payload.profileId)
            put("sessionId", payload.sessionId)
            put("prompt", payload.prompt)
            put("mode", payload.mode.value)
            put("streamId", payload.streamId ?: JSONObject.NULL)
            put("runId", payload.runId ?: JSONObject.NULL)
            put("mirrorToken", payload.mirrorToken ?: JSONObject.NULL)
            put("executionGeneration", payload.executionGeneration ?: JSONObject.NULL)
            put("goalContinuationId", payload.goalContinuationId ?: JSONObject.NULL)
            put("operationToken", payload.operationToken ?: JSONObject.NULL)
            put("preAdmissionSnapshot", payload.preAdmissionSnapshot?.let { snapshot ->
                JSONObject().apply {
                    put("running", snapshot.running)
                    put("activeStreamId", snapshot.activeStreamId ?: JSONObject.NULL)
                    put("pendingUserMessage", snapshot.pendingUserMessage ?: JSONObject.NULL)
                    put("pendingGoalContinuationId", snapshot.pendingGoalContinuationId ?: JSONObject.NULL)
                    put("journalStreamId", snapshot.journalStreamId ?: JSONObject.NULL)
                    put("journalRunId", snapshot.journalRunId ?: JSONObject.NULL)
                    put("journalTerminal", snapshot.journalTerminal)
                    put("journalNonterminal", snapshot.journalNonterminal)
                }
            } ?: JSONObject.NULL)
            put("pendingAction", payload.pendingAction ?: JSONObject.NULL)
            put("admissionPending", payload.admissionPending)
            put("createdAt", payload.createdAt)
        }.toString()
        FileOutputStream(temporary).use { output ->
            output.write(body.toByteArray(Charsets.UTF_8))
            output.fd.sync()
        }
        check(temporary.renameTo(target)) { "failed to publish Agent job payload" }
    }

    fun load(payloadRef: String): AgentJobPayload? {
        requireValidRef(payloadRef)
        val target = file(payloadRef)
        if (!target.isFile) return null
        val json = JSONObject(target.readText(Charsets.UTF_8))
        return AgentJobPayload(
            profileId = json.getString("profileId"),
            sessionId = json.getString("sessionId"),
            prompt = json.getString("prompt"),
            mode = AgentJobMode.fromValue(json.getString("mode")),
            streamId = json.optString("streamId").takeUnless { it.isBlank() || it == "null" },
            runId = json.optString("runId").takeUnless { it.isBlank() || it == "null" },
            mirrorToken = json.optString("mirrorToken").takeUnless { it.isBlank() || it == "null" },
            executionGeneration = json.optString("executionGeneration").takeUnless { it.isBlank() || it == "null" },
            goalContinuationId = json.optString("goalContinuationId").takeUnless { it.isBlank() || it == "null" },
            operationToken = json.optString("operationToken").takeUnless { it.isBlank() || it == "null" },
            preAdmissionSnapshot = json.optJSONObject("preAdmissionSnapshot")?.let { snapshot ->
                AgentAdmissionSnapshot(
                    running = snapshot.optBoolean("running", false),
                    activeStreamId = snapshot.optString("activeStreamId")
                        .takeUnless { it.isBlank() || it == "null" },
                    pendingUserMessage = snapshot.optString("pendingUserMessage")
                        .takeUnless { it.isBlank() || it == "null" },
                    pendingGoalContinuationId = snapshot.optString("pendingGoalContinuationId")
                        .takeUnless { it.isBlank() || it == "null" },
                    journalStreamId = snapshot.optString("journalStreamId")
                        .takeUnless { it.isBlank() || it == "null" },
                    journalRunId = snapshot.optString("journalRunId")
                        .takeUnless { it.isBlank() || it == "null" },
                    journalTerminal = snapshot.optBoolean("journalTerminal", false),
                    journalNonterminal = snapshot.optBoolean("journalNonterminal", false),
                )
            },
            pendingAction = json.optString("pendingAction").takeUnless { it.isBlank() || it == "null" },
            admissionPending = json.optBoolean("admissionPending", false),
            createdAt = json.optLong("createdAt", 0L),
        ).also {
            require(it.profileId.isNotBlank() && it.sessionId.isNotBlank() && it.prompt.isNotBlank()) {
                "malformed Agent payload"
            }
        }
    }

    fun exists(payloadRef: String): Boolean {
        requireValidRef(payloadRef)
        return file(payloadRef).isFile
    }

    fun delete(payloadRef: String): Boolean {
        requireValidRef(payloadRef)
        val target = file(payloadRef)
        File(root, ".${target.name}.tmp").delete()
        return !target.exists() || target.delete()
    }

    fun references(): List<String> = root.listFiles().orEmpty().mapNotNull { entry ->
        val name = if (entry.name.startsWith(".") && entry.name.endsWith(".json.tmp")) {
            entry.name.removePrefix(".").removeSuffix(".tmp")
        } else entry.name
        val ref = name.removeSuffix(".json")
        ref.takeIf { entry.isFile && name.endsWith(".json") && REF_PATTERN.matcher(ref).matches() }
    }.distinct()

    private fun file(payloadRef: String): File = File(root, "$payloadRef.json")

    private fun requireValidRef(payloadRef: String) {
        require(REF_PATTERN.matcher(payloadRef).matches()) { "invalid payloadRef" }
    }

    companion object {
        private val REF_PATTERN = Pattern.compile("[A-Za-z0-9._-]{1,128}")
    }
}

enum class AgentJobMode(val value: String) {
    UI_HANDOFF("ui"),
    NATIVE("native"),
    ;

    companion object {
        fun fromValue(value: String): AgentJobMode = entries.firstOrNull { it.value == value }
            ?: error("unknown Agent job mode: $value")
    }
}

data class AgentAdmissionSnapshot(
    val running: Boolean,
    val activeStreamId: String? = null,
    val pendingUserMessage: String? = null,
    val pendingGoalContinuationId: String? = null,
    val journalStreamId: String? = null,
    val journalRunId: String? = null,
    val journalTerminal: Boolean = false,
    val journalNonterminal: Boolean = false,
) {
    fun isIdle(): Boolean = !running && activeStreamId.isNullOrBlank()
        && pendingUserMessage.isNullOrBlank() && !journalNonterminal
}

data class AgentJobPayload(
    val profileId: String,
    val sessionId: String,
    val prompt: String,
    val mode: AgentJobMode,
    val createdAt: Long,
    val streamId: String? = null,
    val runId: String? = null,
    val mirrorToken: String? = null,
    val executionGeneration: String? = null,
    val goalContinuationId: String? = null,
    val operationToken: String? = null,
    val preAdmissionSnapshot: AgentAdmissionSnapshot? = null,
    val pendingAction: String? = null,
    val admissionPending: Boolean = false,
)
