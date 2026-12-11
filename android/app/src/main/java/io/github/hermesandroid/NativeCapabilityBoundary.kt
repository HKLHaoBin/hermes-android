package io.github.hermesandroid

import org.json.JSONArray
import org.json.JSONObject
import java.util.Collections
import java.util.concurrent.CopyOnWriteArrayList

/** Closed-world capabilities owned by the Android host, not by JavaScript. */
enum class NativeCapabilityKind(val value: String) {
    SERVICE_CONTROL("service_control"),
    PREFERENCES("preferences"),
    BATTERY_OPTIMIZATION("battery_optimization"),
    APP_SETTINGS("app_settings"),
    EXTERNAL_LINK("external_link"),
    CLIPBOARD("clipboard"),
    SHARING("sharing"),
    SHARED_TEXT("shared_text"),
    USER_FEEDBACK("user_feedback"),
    DEVICE_INFO("device_info"),
    AGENT_JOBS("agent_jobs"),
    MEDIA("media"),
    CAMERA("camera"),
    MICROPHONE("microphone"),
    ;
}

/** The only bridge methods admitted by this foundation. */
enum class NativeBridgeMethod(
    val wireName: String,
    val capability: NativeCapabilityKind,
) {
    START("start", NativeCapabilityKind.SERVICE_CONTROL),
    STOP("stop", NativeCapabilityKind.SERVICE_CONTROL),
    RESTART("restart", NativeCapabilityKind.SERVICE_CONTROL),
    KEEP_AWAKE("keepAwake", NativeCapabilityKind.PREFERENCES),
    SET_KEEP_AWAKE("setKeepAwake", NativeCapabilityKind.PREFERENCES),
    AUTO_START("autoStart", NativeCapabilityKind.PREFERENCES),
    SET_AUTO_START("setAutoStart", NativeCapabilityKind.PREFERENCES),
    BATTERY_OPTIMIZED("batteryOptimized", NativeCapabilityKind.BATTERY_OPTIMIZATION),
    REQUEST_BATTERY_EXEMPTION("requestBatteryExemption", NativeCapabilityKind.BATTERY_OPTIMIZATION),
    OPEN_APP_SETTINGS("openAppSettings", NativeCapabilityKind.APP_SETTINGS),
    OPEN_EXTERNAL("openExternal", NativeCapabilityKind.EXTERNAL_LINK),
    COPY_TEXT("copyText", NativeCapabilityKind.CLIPBOARD),
    SHARE_TEXT("shareText", NativeCapabilityKind.SHARING),
    TAKE_SHARED_TEXT("takeSharedText", NativeCapabilityKind.SHARED_TEXT),
    CLEAR_SHARED_TEXT("clearSharedText", NativeCapabilityKind.SHARED_TEXT),
    TOAST("toast", NativeCapabilityKind.USER_FEEDBACK),
    DEVICE_INFO("deviceInfo", NativeCapabilityKind.DEVICE_INFO),
    REGISTER_AGENT_JOB("registerAgentJob", NativeCapabilityKind.AGENT_JOBS),
    ACTIVATE_AGENT_JOB("activateAgentJob", NativeCapabilityKind.AGENT_JOBS),
    RECONCILE_AGENT_JOB("reconcileAgentJob", NativeCapabilityKind.AGENT_JOBS),
    BIND_AGENT_JOB("bindAgentJob", NativeCapabilityKind.AGENT_JOBS),
    SCHEDULE_AGENT_JOB("scheduleAgentJob", NativeCapabilityKind.AGENT_JOBS),
    RESUME_AGENT_JOB("resumeAgentJob", NativeCapabilityKind.AGENT_JOBS),
    PAUSE_AGENT_JOB("pauseAgentJob", NativeCapabilityKind.AGENT_JOBS),
    CANCEL_AGENT_JOB("cancelAgentJob", NativeCapabilityKind.AGENT_JOBS),
    ;

    companion object {
        private val BY_WIRE_NAME = entries.associateBy { it.wireName }

        fun fromWireName(value: String): NativeBridgeMethod? = BY_WIRE_NAME[value]
    }
}

enum class NativeCapabilityAvailability(val value: String) {
    AVAILABLE("available"),
    UNAVAILABLE("unavailable"),
}

enum class NativeCapabilityPermission(val value: String) {
    NOT_REQUIRED("not_required"),
    GRANTED("granted"),
    DENIED("denied"),
    NOT_DECLARED("not_declared"),
}

enum class NativeCapabilityAuthorization(val value: String) {
    AUTHORIZED("authorized"),
    NOT_AUTHORIZED("not_authorized"),
    DISABLED("disabled"),
}

enum class NativeCapabilityFailureCode(val value: String) {
    NONE("none"),
    UNKNOWN_METHOD("unknown_method"),
    CAPABILITY_UNAVAILABLE("capability_unavailable"),
    PERMISSION_NOT_DECLARED("permission_not_declared"),
    PERMISSION_DENIED("permission_denied"),
    NOT_AUTHORIZED("not_authorized"),
    NATIVE_DISABLED("native_disabled"),
    INVALID_REQUEST("invalid_request"),
}

data class NativeCapabilityStatus(
    val capability: NativeCapabilityKind,
    val availability: NativeCapabilityAvailability,
    val permission: NativeCapabilityPermission,
    val authorization: NativeCapabilityAuthorization,
    val failureCode: NativeCapabilityFailureCode,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("capability", capability.value)
        put("availability", availability.value)
        put("permission", permission.value)
        put("authorization", authorization.value)
        put("failure", failureCode.value)
    }
}

/** Result of the post-origin/frame/nonce/shell gate method admission. */
data class NativeCapabilityAdmission(
    val method: NativeBridgeMethod?,
    val status: NativeCapabilityStatus?,
    val admitted: Boolean,
    val failureCode: NativeCapabilityFailureCode,
) {
    init {
        require(method == null || status != null) { "admitted method needs a status" }
        require(!admitted || method != null) { "admission must name an allowlisted method" }
        require(!admitted || failureCode == NativeCapabilityFailureCode.NONE) {
            "admitted calls must not carry a failure"
        }
    }
}

enum class NativeCapabilityAuditOutcome(val value: String) {
    ADMITTED("admitted"),
    REJECTED("rejected"),
    DISABLED("disabled"),
}

/** Redacted audit record: no arguments, nonce, URI, path, text, or exception. */
data class NativeCapabilityAuditEvent(
    val timestampMillis: Long,
    val method: NativeBridgeMethod?,
    val capability: NativeCapabilityKind?,
    val outcome: NativeCapabilityAuditOutcome,
    val availability: NativeCapabilityAvailability?,
    val permission: NativeCapabilityPermission?,
    val authorization: NativeCapabilityAuthorization?,
    val failureCode: NativeCapabilityFailureCode,
) {
    init {
        require(method == null || method.capability == capability) {
            "audit method and capability must agree"
        }
        require(failureCode == NativeCapabilityFailureCode.NONE || outcome != NativeCapabilityAuditOutcome.ADMITTED) {
            "admitted audit records cannot carry a failure"
        }
    }
}

/** Bounded in-memory audit log for native admission decisions. */
class NativeCapabilityAuditLog(
    private val maxEvents: Int = DEFAULT_MAX_AUDIT_EVENTS,
) {
    private val events = CopyOnWriteArrayList<NativeCapabilityAuditEvent>()
    private val lock = Any()

    init {
        require(maxEvents in 1..MAX_AUDIT_EVENTS) { "invalid native audit bound" }
    }

    fun record(event: NativeCapabilityAuditEvent) {
        synchronized(lock) {
            events += event
            while (events.size > maxEvents) events.removeAt(0)
        }
    }

    fun snapshot(): List<NativeCapabilityAuditEvent> =
        synchronized(lock) { Collections.unmodifiableList(events.toList()) }

    companion object {
        const val DEFAULT_MAX_AUDIT_EVENTS: Int = 128
        const val MAX_AUDIT_EVENTS: Int = 512
    }
}

class NativeCapabilitySnapshot(statuses: List<NativeCapabilityStatus>) {
    private val statusSnapshot = Collections.unmodifiableList(statuses.toList())

    val capabilities: List<NativeCapabilityStatus> get() = statusSnapshot

    init {
        require(statusSnapshot.size == NativeCapabilityKind.entries.size) {
            "native capability status must cover the closed world"
        }
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("enabled", true)
        put("capabilities", JSONArray().apply {
            statusSnapshot.forEach { put(it.toJson()) }
        })
    }
}

private data class NativeCapabilityPolicy(
    val availability: NativeCapabilityAvailability,
    val permission: NativeCapabilityPermission,
    val authorization: NativeCapabilityAuthorization,
    val failureCode: NativeCapabilityFailureCode,
)

/**
 * Closed-world admission for the existing MainActivity WebMessage bridge.
 *
 * MainActivity remains responsible for the exact shell origin, main-frame,
 * per-activity nonce, and shell-ready gates. This class only admits the
 * allowlisted method after those gates; it is not a second WebView authority.
 */
class NativeCapabilityBoundary(
    private val auditLog: NativeCapabilityAuditLog = NativeCapabilityAuditLog(),
) {
    private val disabledCapabilities = Collections.synchronizedSet(mutableSetOf<NativeCapabilityKind>())

    private val policies: Map<NativeCapabilityKind, NativeCapabilityPolicy> = mapOf(
        NativeCapabilityKind.SERVICE_CONTROL to availablePolicy(),
        NativeCapabilityKind.PREFERENCES to availablePolicy(),
        NativeCapabilityKind.BATTERY_OPTIMIZATION to availablePolicy(),
        NativeCapabilityKind.APP_SETTINGS to availablePolicy(),
        NativeCapabilityKind.EXTERNAL_LINK to availablePolicy(),
        NativeCapabilityKind.CLIPBOARD to availablePolicy(),
        NativeCapabilityKind.SHARING to availablePolicy(),
        NativeCapabilityKind.SHARED_TEXT to availablePolicy(),
        NativeCapabilityKind.USER_FEEDBACK to availablePolicy(),
        NativeCapabilityKind.DEVICE_INFO to availablePolicy(),
        NativeCapabilityKind.AGENT_JOBS to availablePolicy(),
        NativeCapabilityKind.MEDIA to unavailablePermissionPolicy(),
        NativeCapabilityKind.CAMERA to unavailablePermissionPolicy(),
        NativeCapabilityKind.MICROPHONE to unavailablePermissionPolicy(),
    )

    fun admit(methodName: String): NativeCapabilityAdmission {
        val method = NativeBridgeMethod.fromWireName(methodName)
        if (method == null) {
            auditLog.record(
                NativeCapabilityAuditEvent(
                    timestampMillis = System.currentTimeMillis(),
                    method = null,
                    capability = null,
                    outcome = NativeCapabilityAuditOutcome.REJECTED,
                    availability = null,
                    permission = null,
                    authorization = null,
                    failureCode = NativeCapabilityFailureCode.UNKNOWN_METHOD,
                ),
            )
            return NativeCapabilityAdmission(
                method = null,
                status = null,
                admitted = false,
                failureCode = NativeCapabilityFailureCode.UNKNOWN_METHOD,
            )
        }

        val status = statusFor(method.capability)
        val failure = admissionFailure(status)
        val admitted = failure == NativeCapabilityFailureCode.NONE
        auditLog.record(
            NativeCapabilityAuditEvent(
                timestampMillis = System.currentTimeMillis(),
                method = method,
                capability = method.capability,
                outcome = if (admitted) {
                    NativeCapabilityAuditOutcome.ADMITTED
                } else {
                    NativeCapabilityAuditOutcome.REJECTED
                },
                availability = status.availability,
                permission = status.permission,
                authorization = status.authorization,
                failureCode = failure,
            ),
        )
        return NativeCapabilityAdmission(
            method = method,
            status = status,
            admitted = admitted,
            failureCode = failure,
        )
    }

    fun statusFor(capability: NativeCapabilityKind): NativeCapabilityStatus {
        val policy = requireNotNull(policies[capability]) { "native capability policy is incomplete" }
        if (!isDisabled(capability)) {
            return NativeCapabilityStatus(
                capability = capability,
                availability = policy.availability,
                permission = policy.permission,
                authorization = policy.authorization,
                failureCode = policy.failureCode,
            )
        }
        return NativeCapabilityStatus(
            capability = capability,
            availability = policy.availability,
            permission = policy.permission,
            authorization = NativeCapabilityAuthorization.DISABLED,
            failureCode = NativeCapabilityFailureCode.NATIVE_DISABLED,
        )
    }

    fun snapshot(): NativeCapabilitySnapshot = NativeCapabilitySnapshot(
        NativeCapabilityKind.entries.map(::statusFor),
    )

    /**
     * Disable is deliberately internal and has no WebMessage method. Only
     * native Kotlin callers can invoke it; there is no JavaScript re-enable.
     */
    internal fun disableNative(capability: NativeCapabilityKind) {
        val changed = synchronized(disabledCapabilities) {
            disabledCapabilities.add(capability)
        }
        if (changed) {
            val status = statusFor(capability)
            auditLog.record(
                NativeCapabilityAuditEvent(
                    timestampMillis = System.currentTimeMillis(),
                    method = null,
                    capability = capability,
                    outcome = NativeCapabilityAuditOutcome.DISABLED,
                    availability = status.availability,
                    permission = status.permission,
                    authorization = status.authorization,
                    failureCode = NativeCapabilityFailureCode.NATIVE_DISABLED,
                ),
            )
        }
    }

    internal fun auditSnapshot(): List<NativeCapabilityAuditEvent> = auditLog.snapshot()

    private fun isDisabled(capability: NativeCapabilityKind): Boolean =
        synchronized(disabledCapabilities) { capability in disabledCapabilities }

    private fun admissionFailure(status: NativeCapabilityStatus): NativeCapabilityFailureCode {
        if (status.failureCode != NativeCapabilityFailureCode.NONE) return status.failureCode
        if (status.availability != NativeCapabilityAvailability.AVAILABLE) {
            return NativeCapabilityFailureCode.CAPABILITY_UNAVAILABLE
        }
        return when (status.permission) {
            NativeCapabilityPermission.NOT_DECLARED -> NativeCapabilityFailureCode.PERMISSION_NOT_DECLARED
            NativeCapabilityPermission.DENIED -> NativeCapabilityFailureCode.PERMISSION_DENIED
            NativeCapabilityPermission.NOT_REQUIRED,
            NativeCapabilityPermission.GRANTED,
            -> when (status.authorization) {
                NativeCapabilityAuthorization.AUTHORIZED -> NativeCapabilityFailureCode.NONE
                NativeCapabilityAuthorization.DISABLED -> NativeCapabilityFailureCode.NATIVE_DISABLED
                NativeCapabilityAuthorization.NOT_AUTHORIZED -> NativeCapabilityFailureCode.NOT_AUTHORIZED
            }
        }
    }

    private fun availablePolicy(): NativeCapabilityPolicy = NativeCapabilityPolicy(
        availability = NativeCapabilityAvailability.AVAILABLE,
        permission = NativeCapabilityPermission.NOT_REQUIRED,
        authorization = NativeCapabilityAuthorization.AUTHORIZED,
        failureCode = NativeCapabilityFailureCode.NONE,
    )

    private fun unavailablePermissionPolicy(): NativeCapabilityPolicy = NativeCapabilityPolicy(
        availability = NativeCapabilityAvailability.UNAVAILABLE,
        permission = NativeCapabilityPermission.NOT_DECLARED,
        authorization = NativeCapabilityAuthorization.NOT_AUTHORIZED,
        failureCode = NativeCapabilityFailureCode.PERMISSION_NOT_DECLARED,
    )

    companion object {
        /** One process-local boundary is shared by MainActivity and statusJson. */
        val shared: NativeCapabilityBoundary = NativeCapabilityBoundary()
    }
}
