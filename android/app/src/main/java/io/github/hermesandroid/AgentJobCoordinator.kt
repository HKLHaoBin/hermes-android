package io.github.hermesandroid

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/** Agent jobs share the canonical JobLedger, not the runtime lifecycle profile. */
object AgentJobCoordinator {
    const val AGENT_PROFILE = "default"
    private const val HEARTBEAT_INTERVAL_MS = 5_000L
    private const val TICK_INTERVAL_MS = 2_000L
    private const val UI_HANDOFF_TIMEOUT_MS = 60_000L
    private const val ALARM_MAX = Long.MAX_VALUE

    // All local mutations, including teardown, payloads and alarms, share this gate.
    // HTTP never holds it and always uses a captured runtime, never its successor.
    private val lock = Any()
    private val actions = HashMap<String, JobAction>()
    private val controlJobs = HashSet<String>()
    private var appContext: Context? = null
    private var ledger: JobLedger? = null
    private var payloadStore: AgentJobPayloadStore? = null
    private var executor: ScheduledExecutorService? = null
    private var workerId = ""
    private var workerGeneration = 0L
    private var runtime = HermesRuntime.Snapshot()
    private var activeJobId: String? = null
    private var activeHeartbeatAt: Long? = null
    private var lastRecoveryAt = 0L

    private data class ResumeCandidate(
        val record: JobRecord,
        val schedule: JobSchedule,
        val payload: AgentJobPayload,
        val runtime: HermesRuntime.Snapshot,
        val remoteIdentity: AgentJobClient.RunIdentity?,
    )

    fun initialize(context: Context) = synchronized(lock) {
        if (appContext == null) {
            appContext = context.applicationContext
            ledger = JobLedger(context.applicationContext)
            payloadStore = AgentJobPayloadStore(context.applicationContext)
        }
    }

    fun onRuntimeReady(snapshot: HermesRuntime.Snapshot) = synchronized(lock) {
        if (executor != null && runtime.startedAt == snapshot.startedAt && runtime.port == snapshot.port) return@synchronized
        invalidateWorkerLocked()
        runtime = snapshot
        val generation = workerGeneration
        val owner = "agent-worker-${UUID.randomUUID()}"
        workerId = owner
        val service = Executors.newSingleThreadScheduledExecutor { task ->
            Thread(task, "hermes-agent-worker").apply { isDaemon = true }
        }
        executor = service
        service.scheduleWithFixedDelay({ runCatching { tick(generation, owner, snapshot) } },
            0L, TICK_INTERVAL_MS, TimeUnit.MILLISECONDS)
    }

    fun onRuntimeUnavailable(snapshot: HermesRuntime.Snapshot = HermesRuntime.snapshot) = synchronized(lock) {
        val currentId = activeJobId
        invalidateWorkerLocked()
        runtime = snapshot.copy(phase = HermesRuntime.Phase.STOPPED)
        val current = currentId?.let { ledger?.get(AGENT_PROFILE, it) }
        if (current != null && current.state in setOf(JobState.QUEUED, JobState.RUNNING)) {
            ledger?.markRecoveryNeeded(
                current.profileId,
                current.jobId,
                current.state,
                current.updatedAt,
                "runtime unavailable; journal recovery required",
            )?.let { publishJobLocked(it) }
        }
    }

    fun onServiceDestroyed() { onRuntimeUnavailable() }


    private fun invalidateWorkerLocked() {
        workerGeneration += 1L
        executor?.shutdownNow()
        executor = null
        workerId = ""
        actions.clear()
        controlJobs.clear()
        activeJobId = null
        activeHeartbeatAt = null
    }

    fun registerUiJob(
        sessionId: String,
        prompt: String,
        goalContinuationId: String? = null,
        operationToken: String? = null,
        profileId: String = AGENT_PROFILE,
    ): String {
        // Without the exact server-visible token this handoff could never be bound
        // or cancelled after a reconnect. Fail closed instead of creating an
        // admission row that recovery can never resolve.
        require(!operationToken.isNullOrBlank()) {
            "Agent UI handoff requires the exact operation token"
        }
        return createJob(
            profileId = profileId,
            sessionId = sessionId,
            prompt = prompt,
            mode = AgentJobMode.UI_HANDOFF,
            nextRunAt = ALARM_MAX,
            intervalMs = null,
            jobIdOverride = operationToken?.takeIf { it.isNotBlank() }?.let {
                UUID.nameUUIDFromBytes("ui:$it".toByteArray(Charsets.UTF_8)).toString()
            },
            goalContinuationId = goalContinuationId?.takeIf { it.isNotBlank() },
            operationToken = operationToken?.takeIf { it.isNotBlank() },
        )
    }

    fun activateJob(jobId: String, profileId: String = AGENT_PROFILE): Boolean = synchronized(lock) {
        val record = ledger?.get(profileId, jobId) ?: return@synchronized false
        if (record.state == JobState.RUNNING) return@synchronized true
        if (record.state != JobState.QUEUED) return@synchronized false
        val schedule = enableScheduleLocked(profileId, jobId, System.currentTimeMillis()) ?: return@synchronized false
        runCatching { scheduleAlarm(schedule) }
        wakeService()
        true
    }

    /** Read back the deterministic UI job created for a caller operation token. */
    fun reconcileUiJob(operationToken: String, profileId: String = AGENT_PROFILE): String = synchronized(lock) {
        if (operationToken.isBlank()) return@synchronized ""
        val candidates = ledger?.recoveryJobs(profileId).orEmpty()
        for (record in candidates) {
            val schedule = ledger?.scheduleForJob(profileId, record.jobId) ?: continue
            val payload = loadPayloadLocked(record, schedule) ?: continue
            if (payload.operationToken == operationToken && payload.mode == AgentJobMode.UI_HANDOFF) {
                return@synchronized record.jobId
            }
        }
        ""
    }

    fun bindUiStream(
        jobId: String,
        streamId: String,
        runId: String? = null,
        mirrorToken: String? = null,
        executionGeneration: String? = null,
        profileId: String = AGENT_PROFILE,
    ): Boolean = synchronized(lock) {
        if (streamId.isBlank() || streamId == "null") return@synchronized false
        val record = ledger?.get(profileId, jobId) ?: return@synchronized false
        val schedule = ledger?.scheduleForJob(profileId, jobId) ?: return@synchronized false
        val payload = loadPayloadLocked(record, schedule) ?: return@synchronized false
        if (payload.mode != AgentJobMode.UI_HANDOFF || (payload.streamId != null && payload.streamId != streamId)) return@synchronized false
        val normalizedRunId = runId?.takeIf { it.isNotBlank() }
        val normalizedMirror = mirrorToken?.takeIf { it.isNotBlank() }
        val normalizedGeneration = executionGeneration?.takeIf { it.isNotBlank() }
        val boundRunId = normalizedRunId ?: payload.runId
        val boundMirror = normalizedMirror ?: payload.mirrorToken
        val boundGeneration = normalizedGeneration ?: payload.executionGeneration
        val boundIdentity = AgentJobClient.RunIdentity(
            streamId, boundRunId, boundMirror, boundGeneration,
        )
        if (!boundIdentity.hasSafeOwnerTuple) return@synchronized false
        if (payload.runId != null && boundRunId != payload.runId) return@synchronized false
        if (payload.mirrorToken != null && boundMirror != payload.mirrorToken) return@synchronized false
        if (payload.executionGeneration != null && boundGeneration != payload.executionGeneration) return@synchronized false
        if (record.state in setOf(JobState.CANCELLED, JobState.PAUSED, JobState.FAILED)) {
            // A local cancel/pause/failure may race an admitted UI turn. Keep
            // the exact owner long enough to deliver the original durable action;
            // never turn a pause marker into cancellation merely because the
            // stream bound after the local row settled.
            val boundPayload = payload.copy(
                streamId = streamId,
                runId = boundRunId,
                mirrorToken = boundMirror,
                executionGeneration = boundGeneration,
                pendingAction = if (payload.pendingAction == "pause") "pause" else "cancel",
                admissionPending = false,
            )
            payloadStore!!.save(schedule.payloadRef, boundPayload)
            if (boundPayload.pendingAction == "pause") {
                val rebound = ledger?.requeueAdmissionRecovery(
                    profileId, jobId, record.state, record.updatedAt,
                )
                if (rebound != null) {
                    publishJobLocked(rebound)
                    enableScheduleLocked(profileId, jobId, System.currentTimeMillis())
                } else {
                    enableScheduleLocked(profileId, jobId, System.currentTimeMillis())
                }
                wakeService()
                return@synchronized false
            }
            requestLateBoundCancellationLocked(record, schedule, boundPayload, boundIdentity)
            return@synchronized false
        }
        if (record.state == JobState.SUCCEEDED) {
            return@synchronized true
        }
        if (record.state != JobState.QUEUED && record.state != JobState.RUNNING) return@synchronized false
        val boundPayload = payload.copy(
            streamId = streamId,
            runId = boundRunId,
            mirrorToken = boundMirror,
            executionGeneration = boundGeneration,
            admissionPending = false,
        )
        payloadStore!!.save(schedule.payloadRef, boundPayload)
        if (record.state == JobState.RUNNING) return@synchronized true
        // Binding is durable first; reconcile a later schedule-write failure.
        runCatching { enableScheduleLocked(profileId, jobId, System.currentTimeMillis())?.let { scheduleAlarm(it) } }
        wakeService()
        true
    }

    fun scheduleNativeJob(sessionId: String, prompt: String, delayMs: Long = 0L,
        intervalMs: Long? = null, profileId: String = AGENT_PROFILE): String =
        createJob(profileId, sessionId, prompt, AgentJobMode.NATIVE,
            System.currentTimeMillis() + delayMs.coerceAtLeast(0L), intervalMs)

    fun resumeJob(jobId: String, profileId: String = AGENT_PROFILE): Boolean {
        val candidate = synchronized(lock) {
            val jobLedger = ledger ?: return@synchronized null
            val record = jobLedger.get(profileId, jobId) ?: return@synchronized null
            if (record.state !in setOf(JobState.PAUSED, JobState.FAILED)) return@synchronized null
            val schedule = jobLedger.scheduleForJob(profileId, jobId) ?: return@synchronized null
            val payload = loadPayloadLocked(record, schedule) ?: return@synchronized null
            val remoteIdentity = payload.runIdentity()
            // Every persisted attempt, including native ones, remains in
            // custody until its exact owner can be safely retired.
            if (payload.admissionPending && remoteIdentity == null) {
                return@synchronized null
            }
            if (remoteIdentity != null && !remoteIdentity.hasSafeOwnerTuple) {
                return@synchronized null
            }
            ResumeCandidate(record, schedule, payload, runtime, remoteIdentity)
        } ?: return false

        // HTTP must not hold the shared mutation gate. Keep the original owner
        // in durable custody until cancel or an exact terminal journal proves it
        // is safe to release.
        val remoteIdentity = candidate.remoteIdentity
        val remoteCancellation = if (remoteIdentity == null) {
            null
        } else {
            val client = AgentJobClient { candidate.runtime }
            val cancellation = client.cancel(remoteIdentity)
            val terminal = when (cancellation) {
                AgentJobClient.CancelResult.CONFIRMED -> null
                AgentJobClient.CancelResult.NOT_ACTIVE,
                AgentJobClient.CancelResult.DELIVERY_UNCERTAIN -> runCatching {
                    terminalOutcome(client.streamStatus(candidate.payload.sessionId, remoteIdentity))
                }.getOrNull()
            }
            cancellation to terminal
        }
        val remoteSettled = remoteIdentity == null ||
            remoteCancellation?.second != null ||
            remoteCancellation?.first == AgentJobClient.CancelResult.CONFIRMED
        if (!remoteSettled) return false

        return synchronized(lock) {
            val jobLedger = ledger ?: return@synchronized false
            val latest = jobLedger.get(profileId, jobId) ?: return@synchronized false
            if (latest.state != candidate.record.state || latest.updatedAt != candidate.record.updatedAt) {
                return@synchronized false
            }
            val latestSchedule = jobLedger.scheduleForJob(profileId, jobId) ?: return@synchronized false
            val latestPayload = loadPayloadLocked(latest, latestSchedule) ?: return@synchronized false
            if (latestPayload != candidate.payload) {
                return@synchronized false
            }
            // A completed attempt wins over retry. UI reconciliation also
            // settles its original admission; explicit native retry may replace
            // a proven failed/cancelled attempt, never an uncertain owner.
            if (remoteCancellation?.second == JobState.SUCCEEDED || latestPayload.mode == AgentJobMode.UI_HANDOFF) {
                remoteCancellation?.second?.let { outcome ->
                    return@synchronized settleTerminalOutcomeLocked(
                        latest,
                        outcome,
                        if (outcome == JobState.FAILED) "Agent execution failed" else null,
                        latestSchedule,
                        latestPayload,
                    )
                }
            }
            val resetPayload = latestPayload.copy(
                mode = AgentJobMode.NATIVE,
                streamId = null,
                runId = null,
                mirrorToken = null,
                executionGeneration = null,
                pendingAction = null,
                admissionPending = false,
                preAdmissionSnapshot = null,
            )
            runCatching { payloadStore!!.save(latestSchedule.payloadRef, resetPayload) }
                .getOrElse { return@synchronized false }
            val resumed = runCatching { jobLedger.resumeWithSchedule(profileId, jobId) }.getOrNull()
            if (resumed == null) {
                restorePayloadLocked(latestSchedule.payloadRef, latestPayload)
                return@synchronized false
            }
            if (resumed.job.state != JobState.QUEUED) {
                restorePayloadLocked(latestSchedule.payloadRef, latestPayload)
                return@synchronized false
            }
            actions.remove(jobId)
            publishJobLocked(resumed.job)
            runCatching { scheduleAlarm(resumed.schedule) }
            wakeService()
            true
        }
    }

    fun pauseJob(jobId: String, profileId: String = AGENT_PROFILE): Boolean = synchronized(lock) {
        val current = ledger?.get(profileId, jobId) ?: return@synchronized false
        requestQueuedBoundActionLocked(current, JobAction.PAUSE)?.let { return@synchronized it }
        if (current.state == JobState.RUNNING) {
            val schedule = ledger?.scheduleForJob(profileId, jobId) ?: return@synchronized false
            val payload = loadPayloadLocked(current, schedule) ?: return@synchronized false
            val durableAction = if (actions[jobId] == JobAction.CANCEL) "cancel" else "pause"
            runCatching {
                payloadStore!!.save(schedule.payloadRef, payload.copy(pendingAction = durableAction))
            }.getOrElse { return@synchronized false }
            if (activeJobId == jobId && executor != null) {
                if (actions[jobId] != JobAction.CANCEL) actions[jobId] = JobAction.PAUSE
                return@synchronized true
            }
            ledger?.markRecoveryNeeded(
                profileId, jobId, JobState.RUNNING, current.updatedAt,
                "pause requested; exact remote outcome pending",
            )?.also { publishJobLocked(it) }
            enableScheduleLocked(profileId, jobId, System.currentTimeMillis())
            wakeService()
            return@synchronized true
        }
        if (current.state == JobState.QUEUED) {
            val schedule = ledger?.scheduleForJob(profileId, jobId) ?: return@synchronized false
            val payload = loadPayloadLocked(current, schedule) ?: return@synchronized false
            // An ownerless admission must stay a pause: a plain local PAUSED row is
            // requeued by admission recovery, which then runs the very turn the user
            // paused. Keep it queued with a durable pause marker so the recovered
            // exact owner receives the pause.
            if (payload.pendingAction == null && admissionOutcomeUncertain(payload)) {
                runCatching {
                    payloadStore!!.save(schedule.payloadRef, payload.copy(pendingAction = "pause"))
                }.getOrElse { return@synchronized false }
                ledger?.markRecoveryNeeded(
                    profileId, jobId, JobState.QUEUED, current.updatedAt,
                    "pause requested; exact remote outcome pending",
                )?.also { publishJobLocked(it) }
                enableScheduleLocked(profileId, jobId, System.currentTimeMillis())
                wakeService()
                return@synchronized true
            }
        }
        if (current.state !in setOf(JobState.QUEUED, JobState.RUNNING)) return@synchronized false
        finishLocked(current, JobState.PAUSED, "worker paused") != null
    }

    fun cancelJob(jobId: String, profileId: String = AGENT_PROFILE): Boolean = synchronized(lock) {
        val current = ledger?.get(profileId, jobId) ?: return@synchronized false
        requestQueuedBoundActionLocked(current, JobAction.CANCEL)?.let { return@synchronized it }
        if (current.state == JobState.RUNNING && activeJobId == jobId && executor != null) {
            val schedule = ledger?.scheduleForJob(profileId, jobId) ?: return@synchronized false
            val payload = loadPayloadLocked(current, schedule) ?: return@synchronized false
            payloadStore!!.save(schedule.payloadRef, payload.copy(pendingAction = "cancel"))
            actions[jobId] = JobAction.CANCEL
            return@synchronized true
        }
        if (current.state == JobState.RUNNING) {
            val schedule = ledger?.scheduleForJob(profileId, jobId) ?: return@synchronized false
            val payload = loadPayloadLocked(current, schedule) ?: return@synchronized false
            // A process-death/runtime-loss row can still own a remote stream
            // even though this generation has no worker. Persist the cancel
            // intent and let the next generation prove the exact stream's
            // outcome; never delete its identity on a local-only transition.
            payloadStore!!.save(schedule.payloadRef, payload.copy(pendingAction = "cancel"))
            ledger?.markRecoveryNeeded(
                profileId, jobId, JobState.RUNNING, current.updatedAt,
                "cancel requested; exact remote outcome pending",
            )?.also { publishJobLocked(it) }
            enableScheduleLocked(profileId, jobId, System.currentTimeMillis())
            wakeService()
            return@synchronized true
        }
        if (current.state in setOf(JobState.PAUSED, JobState.FAILED)) {
            val schedule = ledger?.scheduleForJob(profileId, jobId)
            val payload = schedule?.let { loadPayloadLocked(current, it) }
            val identity = payload?.runIdentity()
            if (schedule != null && payload != null && admissionOutcomeUncertain(payload)) {
                val retained = retainAdmissionRecoveryLocked(
                    current,
                    schedule,
                    payload,
                    "cancel requested before admission identity recovery; exact remote outcome pending",
                ) ?: return@synchronized false
                publishJobLocked(retained)
                return@synchronized true
            }
            if (schedule != null && payload != null && identity?.hasSafeOwnerTuple == true) {
                runCatching {
                    payloadStore!!.save(schedule.payloadRef, payload.copy(pendingAction = "cancel"))
                }.getOrElse { return@synchronized false }
                requestLateBoundCancellationLocked(current, schedule, payload, identity)
                return@synchronized true
            }
        }
        if (!JobLedger.canTransition(current.state, JobState.CANCELLED)) return@synchronized false
        finishLocked(current, JobState.CANCELLED, null) != null
    }

    private fun clearPendingCancellationLocked(
        record: JobRecord,
        schedule: JobSchedule,
        payload: AgentJobPayload,
    ): Boolean {
        if (payload.pendingAction != "cancel" && payload.pendingAction != "pause") return true
        val store = payloadStore ?: return false
        val latest = ledger?.get(record.profileId, record.jobId) ?: return false
        if (latest.state != record.state || latest.updatedAt != record.updatedAt) return false
        return runCatching {
            store.save(
                schedule.payloadRef,
                payload.copy(
                    pendingAction = null,
                    admissionPending = false,
                    preAdmissionSnapshot = null,
                ),
            )
        }.isSuccess
    }

    /** Finish a late local-state bind by cancelling its exact admitted stream. */
    private fun requestLateBoundCancellationLocked(
        record: JobRecord,
        schedule: JobSchedule,
        payload: AgentJobPayload,
        identity: AgentJobClient.RunIdentity,
    ) {
        val controlId = "late-bind-cancel:${record.jobId}"
        if (!controlJobs.add(controlId)) return
        val snapshot = runtime
        Thread({
            try {
                val client = AgentJobClient { snapshot }
                val result = runCatching { client.cancel(identity) }
                    .getOrDefault(AgentJobClient.CancelResult.DELIVERY_UNCERTAIN)
                val inspectJournal = result == AgentJobClient.CancelResult.NOT_ACTIVE ||
                    result == AgentJobClient.CancelResult.DELIVERY_UNCERTAIN
                val settled = if (!inspectJournal) {
                    null
                } else {
                    runCatching {
                        terminalOutcome(client.streamStatus(payload.sessionId, identity))
                    }.getOrNull()
                }
                synchronized(lock) {
                    val latest = ledger?.get(record.profileId, record.jobId)
                    if (latest == null || latest.state !in setOf(JobState.CANCELLED, JobState.PAUSED, JobState.FAILED) ||
                        latest.updatedAt != record.updatedAt) return@synchronized
                    val currentSchedule = ledger?.scheduleForJob(latest.profileId, latest.jobId) ?: return@synchronized
                    val currentPayload = loadPayloadLocked(latest, currentSchedule) ?: return@synchronized
                    if (currentPayload.runIdentity()?.ownerTuple != identity.ownerTuple) return@synchronized
                    if (settled != null) {
                        settleTerminalOutcomeLocked(
                            latest,
                            settled,
                            if (settled == JobState.FAILED) "Agent execution failed" else null,
                            currentSchedule,
                            currentPayload,
                        )
                    } else if (result == AgentJobClient.CancelResult.CONFIRMED) {
                        val settled = if (latest.state == JobState.CANCELLED) {
                            latest
                        } else {
                            ledger?.transition(
                                latest.profileId,
                                latest.jobId,
                                latest.state,
                                latest.updatedAt,
                                JobState.CANCELLED,
                            ) ?: return@synchronized
                        }
                        val cleanupReady = clearPendingCancellationLocked(settled, currentSchedule, currentPayload)
                        if (!cleanupReady) {
                            // The payload's pending cancel marker is the retry
                            // record. A terminal job is not recoverable work.
                            enableScheduleLocked(settled.profileId, settled.jobId, System.currentTimeMillis())
                            wakeService()
                            return@synchronized
                        }
                        payloadStore?.delete(currentSchedule.payloadRef)
                        disableScheduleLocked(settled.profileId, settled.jobId)
                        publishJobLocked(settled)
                    } else {
                        payloadStore?.save(currentSchedule.payloadRef, currentPayload.copy(pendingAction = "cancel"))
                        if (!latest.state.isTerminal) {
                            ledger?.markRecoveryNeeded(
                                latest.profileId,
                                latest.jobId,
                                latest.state,
                                latest.updatedAt,
                                "late bind cancellation delivery uncertain; journal recovery required",
                            )?.also { publishJobLocked(it) }
                        }
                        enableScheduleLocked(latest.profileId, latest.jobId, System.currentTimeMillis())
                        wakeService()
                    }
                }
            } catch (_: Throwable) {
                runCatching {
                    synchronized(lock) {
                        val latest = ledger?.get(record.profileId, record.jobId)
                        if (latest != null) {
                            enableScheduleLocked(latest.profileId, latest.jobId, System.currentTimeMillis())
                            wakeService()
                        }
                    }
                }
            } finally {
                synchronized(lock) { controlJobs.remove(controlId) }
            }
        }, "hermes-agent-terminal-cancel").apply { isDaemon = true; start() }
    }

    /** Bound jobs own a server run; admission-pending jobs retain custody until identity recovery. */
    private fun requestQueuedBoundActionLocked(record: JobRecord, action: JobAction): Boolean? {
        if (record.state != JobState.QUEUED) return null
        val schedule = ledger?.scheduleForJob(record.profileId, record.jobId) ?: return null
        val payload = loadPayloadLocked(record, schedule) ?: return null
        val expectedIdentity = payload.runIdentity()
        if (expectedIdentity == null && action == JobAction.CANCEL &&
            (payload.admissionPending || payload.mode == AgentJobMode.UI_HANDOFF)
        ) {
            // A lost chat/start response or a UI handoff cancellation race can
            // leave an admitted run without its owner tuple. Persist cancellation
            // custody instead of deleting the payload or settling locally.
            val persistedCancellation = runCatching {
                payloadStore!!.save(
                    schedule.payloadRef,
                    payload.copy(pendingAction = "cancel", admissionPending = true),
                )
            }.isSuccess
            if (!persistedCancellation) return false
            ledger?.markRecoveryNeeded(
                record.profileId,
                record.jobId,
                record.state,
                record.updatedAt,
                "cancel requested before exact stream identity was recovered",
            )?.also { publishJobLocked(it) }
            enableScheduleLocked(record.profileId, record.jobId, System.currentTimeMillis())
            wakeService()
            return true
        }
        if (expectedIdentity == null) return null
        if (actions[record.jobId] != JobAction.CANCEL) actions[record.jobId] = action
        val durableAction = actions[record.jobId] ?: action
        val persistedAction = runCatching {
            payloadStore!!.save(
                schedule.payloadRef,
                payload.copy(pendingAction = if (durableAction == JobAction.CANCEL) "cancel" else "pause"),
            )
        }.isSuccess
        if (!persistedAction) {
            if (actions[record.jobId] == action) actions.remove(record.jobId)
            return false
        }
        if (executor == null || runtime.phase != HermesRuntime.Phase.RUNNING) {
            ledger?.markRecoveryNeeded(
                record.profileId, record.jobId, record.state, record.updatedAt,
                "${durableAction.name.lowercase()} requested; exact remote outcome pending",
            )?.also { publishJobLocked(it) }
            enableScheduleLocked(record.profileId, record.jobId, System.currentTimeMillis())
            wakeService()
            return true
        }
        if (!controlJobs.add(record.jobId)) return true
        val generation = workerGeneration
        val snapshot = runtime
        Thread({
            try {
                val client = AgentJobClient {
                    check(isGenerationActive(generation)) { "worker generation expired" }
                    snapshot
                }
                val cancellation = client.cancel(expectedIdentity)
                val inspectJournal = cancellation == AgentJobClient.CancelResult.NOT_ACTIVE ||
                    cancellation == AgentJobClient.CancelResult.DELIVERY_UNCERTAIN
                val settled = if (!inspectJournal) {
                    null
                } else {
                    runCatching {
                        terminalOutcome(client.streamStatus(payload.sessionId, expectedIdentity))
                    }.getOrNull()
                }
                synchronized(lock) {
                    if (!isGenerationActive(generation)) return@synchronized
                    val latest = ledger?.get(record.profileId, record.jobId) ?: return@synchronized
                    if (latest.state != JobState.QUEUED || latest.updatedAt != record.updatedAt) return@synchronized
                    if (settled != null) {
                        val currentSchedule = ledger?.scheduleForJob(latest.profileId, latest.jobId)
                        val currentPayload = currentSchedule?.let { loadPayloadLocked(latest, it) }
                        settleTerminalOutcomeLocked(
                            latest,
                            settled,
                            if (settled == JobState.FAILED) "Agent execution failed" else null,
                            currentSchedule,
                            currentPayload,
                        )
                    } else if (cancellation == AgentJobClient.CancelResult.CONFIRMED) {
                        val requested = actions[record.jobId] ?: action
                        val cleanupReady = if (requested == JobAction.CANCEL) {
                            val currentSchedule = ledger?.scheduleForJob(latest.profileId, latest.jobId)
                            val currentPayload = currentSchedule?.let { loadPayloadLocked(latest, it) }
                            currentSchedule == null || currentPayload == null ||
                                clearPendingCancellationLocked(latest, currentSchedule, currentPayload)
                        } else true
                        if (cleanupReady) {
                            finish(
                                generation,
                                latest,
                                if (requested == JobAction.CANCEL) JobState.CANCELLED else JobState.PAUSED,
                                null,
                                honorActions = false,
                            )
                        } else {
                            ledger?.markRecoveryNeeded(
                                latest.profileId,
                                latest.jobId,
                                latest.state,
                                latest.updatedAt,
                                "remote cancellation confirmed; local payload cleanup pending",
                            )?.also { publishJobLocked(it) }
                            enableScheduleLocked(latest.profileId, latest.jobId, System.currentTimeMillis())
                        }
                    } else {
                        ledger?.markRecoveryNeeded(
                            latest.profileId,
                            latest.jobId,
                            JobState.QUEUED,
                            latest.updatedAt,
                            "cancel delivery uncertain; journal recovery required",
                        )?.also { publishJobLocked(it) }
                        enableScheduleLocked(latest.profileId, latest.jobId, System.currentTimeMillis())
                    }
                }
            } catch (_: Throwable) {
                // Keep the action/payload for the worker; uncertainty is not cancellation.
            } finally {
                synchronized(lock) {
                    if (isGenerationActive(generation)) controlJobs.remove(record.jobId)
                }
            }
        }, "hermes-agent-control").apply { isDaemon = true; start() }
        return true
    }

    fun onAlarm(context: Context, jobId: String, profileId: String = AGENT_PROFILE) = synchronized(lock) {
        initialize(context)
        val schedule = ledger?.scheduleForJob(profileId, jobId) ?: return@synchronized
        if (!schedule.enabled) return@synchronized
        if (schedule.nextRunAt > System.currentTimeMillis()) scheduleAlarm(schedule) else wakeService()
    }

    fun restoreAfterProcessStart(context: Context, wakeIfDue: Boolean = true) = synchronized(lock) {
        initialize(context)
        if (executor != null) return@synchronized
        lastRecoveryAt = System.currentTimeMillis()
        runCatching { ledger?.markStale(AGENT_PROFILE, emptySet(), lastRecoveryAt) }
        runCatching { reconcileSchedules() }
        runCatching {
            ledger?.recoveryJobs(AGENT_PROFILE)?.forEach { record ->
                ledger?.scheduleForJob(AGENT_PROFILE, record.jobId)?.let { runCatching { scheduleAlarm(it) } }
                if (!record.state.isTerminal) runCatching { AgentJobNotification.show(context, record) }
            }
        }
        runCatching { publishAgentSummary() }
        runCatching {
            if (wakeIfDue && ledger?.dueSchedules()?.isNotEmpty() == true) wakeService()
        }
    }

    fun recoverAfterProcessDeath(context: Context) = restoreAfterProcessStart(context, wakeIfDue = true)

    private fun createJob(profileId: String, sessionId: String, prompt: String, mode: AgentJobMode,
        nextRunAt: Long, intervalMs: Long?, jobIdOverride: String? = null,
        goalContinuationId: String? = null, operationToken: String? = null): String = synchronized(lock) {
        require(profileId == AGENT_PROFILE) { "unsupported Agent job profile" }
        require(sessionId.isNotBlank() && prompt.isNotBlank()) { "Agent payload must not be blank" }
        val jobLedger = ledger ?: error("AgentJobCoordinator is not initialized")
        val store = payloadStore!!
        var jobId = jobIdOverride ?: UUID.randomUUID().toString()
        val admissionToken = operationToken?.takeIf { it.isNotBlank() }
            ?: if (mode == AgentJobMode.NATIVE) "agent:$jobId" else null
        var existing = jobLedger.get(profileId, jobId)
        if (existing != null) {
            val existingSchedule = jobLedger.scheduleForJob(profileId, jobId)
            val existingPayload = existingSchedule?.let { loadPayloadLocked(existing!!, it) }
            if (existing.state.isTerminal && existingPayload == null) {
                // Terminal rows intentionally outlive their payload for history.
                // The deterministic operation id is still the idempotency
                // receipt; never create a second remote admission for it.
                return@synchronized jobId
            } else {
                require(existingSchedule != null && existingPayload != null) {
                    "idempotent Agent job is missing its schedule or payload"
                }
                require(existingPayload.sessionId == sessionId && existingPayload.prompt == prompt &&
                    existingPayload.mode == mode && existingPayload.goalContinuationId == goalContinuationId &&
                    existingPayload.operationToken == admissionToken) {
                    "operation token already belongs to another Agent job"
                }
                return@synchronized jobId
            }
        }
        store.save(jobId, AgentJobPayload(
            profileId = profileId,
            sessionId = sessionId,
            prompt = prompt,
            mode = mode,
            createdAt = System.currentTimeMillis(),
            goalContinuationId = goalContinuationId,
            operationToken = admissionToken,
            admissionPending = mode == AgentJobMode.UI_HANDOFF,
        ))
        val created = try {
            jobLedger.createWithSchedule(profileId = profileId, jobId = jobId, sessionId = sessionId,
                notificationId = "agent:$jobId", payloadRef = jobId, nextRunAt = nextRunAt, intervalMs = intervalMs)
        } catch (error: Throwable) {
            store.delete(jobId)
            throw error
        }
        // Side-effect failure after commit must never delete a committed payload.
        publishJobLocked(created.job)
        runCatching { scheduleAlarm(created.schedule) }
        if (nextRunAt <= System.currentTimeMillis()) wakeService()
        jobId
    }

    private fun enableScheduleLocked(profileId: String, jobId: String, at: Long): JobSchedule? {
        val jobLedger = ledger ?: return null
        val schedule = jobLedger.scheduleForJob(profileId, jobId) ?: return null
        return jobLedger.setScheduleDue(profileId, schedule.scheduleId, schedule.updatedAt, at)
    }

    private fun disableScheduleLocked(profileId: String, jobId: String) {
        val jobLedger = ledger ?: return
        val schedule = jobLedger.scheduleForJob(profileId, jobId) ?: return
        if (schedule.enabled) check(jobLedger.setScheduleDue(profileId, schedule.scheduleId,
            schedule.updatedAt, ALARM_MAX, enabled = false) != null) { "schedule revision changed" }
        runCatching { cancelAlarm(jobId, profileId) }
    }

    private fun loadPayloadLocked(record: JobRecord, schedule: JobSchedule): AgentJobPayload? {
        if (schedule.payloadRef != record.jobId || schedule.profileId != record.profileId) return null
        return runCatching { payloadStore?.load(schedule.payloadRef) }.getOrNull()?.takeIf {
            it.profileId == record.profileId && it.sessionId == record.sessionId
        }
    }

    /** Restore the pre-resume payload when the SQLite transition did not commit. */
    private fun restorePayloadLocked(payloadRef: String, payload: AgentJobPayload) {
        runCatching { payloadStore?.save(payloadRef, payload) }
    }

    private fun retainLateUiBinding(
        record: JobRecord,
        schedule: JobSchedule,
        payload: AgentJobPayload,
    ): Boolean = record.state in setOf(JobState.CANCELLED, JobState.PAUSED, JobState.FAILED) &&
        schedule.payloadRef == record.jobId &&
        payload.mode == AgentJobMode.UI_HANDOFF &&
        (payload.admissionPending ||
            payload.pendingAction == "cancel" ||
            payload.pendingAction == "pause")

    private fun admissionOutcomeUncertain(payload: AgentJobPayload?): Boolean =
        payload != null &&
            payload.runIdentity()?.hasSafeOwnerTuple != true &&
            (payload.admissionPending ||
                (payload.mode == AgentJobMode.UI_HANDOFF && payload.pendingAction == "cancel"))

    private fun retainAdmissionRecoveryLocked(
        record: JobRecord,
        schedule: JobSchedule,
        payload: AgentJobPayload,
        reason: String,
        pendingAction: String = "cancel",
    ): JobRecord? {
        val stored = runCatching {
            payloadStore!!.save(
                schedule.payloadRef,
                payload.copy(pendingAction = pendingAction, admissionPending = true),
            )
        }.isSuccess
        if (!stored) return null
        val marked = ledger?.markRecoveryNeeded(
            record.profileId,
            record.jobId,
            record.state,
            record.updatedAt,
            reason,
        ) ?: ledger?.get(record.profileId, record.jobId)
        enableScheduleLocked(record.profileId, record.jobId, System.currentTimeMillis())
        wakeService()
        return marked
    }

    private fun tick(generation: Long, owner: String, snapshot: HermesRuntime.Snapshot) = synchronized(lock) {
        if (!isGenerationActive(generation) || activeJobId != null) return@synchronized
        val jobLedger = ledger ?: return@synchronized
        // Reconcile success + enabled periodic schedule before disabling terminal schedules.
        reconcileSchedules()
        for (schedule in jobLedger.dueSchedules(limit = 20)) {
            if (schedule.profileId != AGENT_PROFILE) continue
            val record = jobLedger.get(schedule.profileId, schedule.jobId) ?: continue
            if (record.state != JobState.QUEUED) continue
            if (record.jobId in controlJobs) continue
            val payload = loadPayloadLocked(record, schedule)
            if (payload == null) {
                failMalformedLocked(record)
                continue
            }
            activeJobId = record.jobId
            executor?.execute {
                try {
                    execute(schedule, record, payload, generation, owner, snapshot)
                } finally {
                    synchronized(lock) {
                        if (workerGeneration == generation && activeJobId == record.jobId) {
                            activeJobId = null
                            activeHeartbeatAt = null
                            if (record.jobId !in controlJobs) actions.remove(record.jobId)
                        }
                    }
                }
            }
            break
        }
    }

    /** Caller holds lock; teardown and every recovery mutation share the same gate. */
    private fun reconcileSchedules() {
        val jobLedger = ledger ?: return
        val store = payloadStore ?: return
        jobLedger.recoveryJobs(AGENT_PROFILE).forEach { record ->
            val schedule = ledger?.scheduleForJob(record.profileId, record.jobId)
            if (record.state == JobState.RUNNING && activeJobId != record.jobId) {
                val flagged = jobLedger.markRecoveryNeeded(
                    record.profileId,
                    record.jobId,
                    JobState.RUNNING,
                    record.updatedAt,
                    "worker missing; journal recovery required",
                ) ?: jobLedger.get(record.profileId, record.jobId)
                if (flagged?.recoveryNeeded == true) {
                    jobLedger.requeueRecovery(
                        flagged.profileId,
                        flagged.jobId,
                        JobState.RUNNING,
                        flagged.updatedAt,
                    )?.also { updated ->
                        publishJobLocked(updated)
                        if (updated.state == JobState.QUEUED) {
                            enableScheduleLocked(updated.profileId, updated.jobId, System.currentTimeMillis())
                        } else {
                            disableScheduleLocked(updated.profileId, updated.jobId)
                        }
                    }
                }
                return@forEach
            }
            if (record.state in setOf(JobState.PAUSED, JobState.FAILED) && schedule != null) {
                val payload = loadPayloadLocked(record, schedule)
                val admissionRecovery = payload?.admissionPending == true ||
                    payload?.pendingAction == "cancel" ||
                    payload?.pendingAction == "pause" || admissionOutcomeUncertain(payload)
                if (admissionRecovery) {
                    val identity = payload?.runIdentity()
                    // A durable pause is delivered by the worker's own action loop
                    // (cancel the exact remote turn, then settle PAUSED), so it must
                    // re-enter that path even when a safe owner is already known.
                    // Late-bound cancellation would settle the row as CANCELLED.
                    if (payload?.pendingAction != "pause" && identity?.hasSafeOwnerTuple == true) {
                        requestLateBoundCancellationLocked(record, schedule, payload, identity)
                    } else if (payload?.pendingAction == "pause" && identity?.hasSafeOwnerTuple == true) {
                        val requeued = jobLedger.requeueAdmissionRecovery(
                            record.profileId, record.jobId, record.state, record.updatedAt,
                        )
                        if (requeued != null) {
                            publishJobLocked(requeued)
                            enableScheduleLocked(requeued.profileId, requeued.jobId, System.currentTimeMillis())
                        } else {
                            enableScheduleLocked(record.profileId, record.jobId, System.currentTimeMillis())
                        }
                        wakeService()
                    } else {
                        // An ownerless admission row must re-enter the queued
                        // UI-recovery path. Merely waking the service leaves
                        // PAUSED/FAILED rows invisible to tick(), stranding the
                        // remote turn and its durable cancel custody.
                        // The durable payload marker is the admission-custody
                        // predicate. recoveryNeeded may be cleared when the
                        // generic retry ceiling exhausts, but this is still an
                        // already-admitted operation that must re-enter UI
                        // recovery rather than remain stranded in FAILED.
                        val requeued = jobLedger.requeueAdmissionRecovery(
                            record.profileId,
                            record.jobId,
                            record.state,
                            record.updatedAt,
                        )
                        if (requeued != null) {
                            publishJobLocked(requeued)
                            enableScheduleLocked(requeued.profileId, requeued.jobId, System.currentTimeMillis())
                        } else {
                            // Keep reconciliation alive if the CAS lost a race
                            // or the payload is not yet eligible for requeue.
                            enableScheduleLocked(record.profileId, record.jobId, System.currentTimeMillis())
                        }
                        wakeService()
                    }
                    return@forEach
                }
            }
            if (record.recoveryNeeded &&
                record.state != JobState.RUNNING &&
                record.state != JobState.SUCCEEDED &&
                record.state != JobState.CANCELLED) {
                jobLedger.requeueRecovery(record.profileId, record.jobId, record.state, record.updatedAt)
                    ?.also { updated ->
                        publishJobLocked(updated)
                        if (updated.state == JobState.QUEUED) {
                            enableScheduleLocked(updated.profileId, updated.jobId, System.currentTimeMillis())
                        } else {
                            disableScheduleLocked(updated.profileId, updated.jobId)
                        }
                    }
                return@forEach
            }
            when {
                record.state == JobState.SUCCEEDED && schedule?.enabled == true && schedule.intervalMs != null -> {
                    val payload = loadPayloadLocked(record, schedule)
                    if (payload == null) {
                        disableScheduleLocked(record.profileId, record.jobId)
                        store.delete(record.jobId)
                    } else advanceCompletedLocked(record, schedule, payload)
                }
                record.state.isTerminal -> {
                    val payload = schedule?.let { loadPayloadLocked(record, it) }
                    val lateBinding = schedule?.let { currentSchedule ->
                        payload?.let { currentPayload ->
                            retainLateUiBinding(record, currentSchedule, currentPayload)
                        }
                    } == true
                    if (record.state == JobState.CANCELLED && lateBinding &&
                        payload != null && payload.pendingAction == "cancel" && schedule != null) {
                        val identity = payload.runIdentity()
                        if (identity?.hasSafeOwnerTuple == true) {
                            // Re-prove the exact remote cancellation, then
                            // retry payload cleanup without requeueing the row.
                            requestLateBoundCancellationLocked(record, schedule, payload, identity)
                        }
                    } else if (!lateBinding) {
                        disableScheduleLocked(record.profileId, record.jobId)
                        store.delete(record.jobId)
                    }
                }
                record.state == JobState.PAUSED || record.state == JobState.FAILED -> disableScheduleLocked(record.profileId, record.jobId)
                record.state == JobState.QUEUED -> {
                    val payload = schedule?.let { loadPayloadLocked(record, it) }
                    if (schedule == null || payload == null) failMalformedLocked(record)
                    else if (payload.mode == AgentJobMode.UI_HANDOFF && payload.streamId == null &&
                        System.currentTimeMillis() - payload.createdAt >= UI_HANDOFF_TIMEOUT_MS) {
                        finishLocked(record, JobState.FAILED, "UI handoff identity unavailable")
                    } else if (!schedule.enabled || (schedule.nextRunAt == ALARM_MAX && payload.streamId != null)) {
                        enableScheduleLocked(record.profileId, record.jobId, System.currentTimeMillis())
                    }
                }
            }
        }
        // File publication precedes SQLite commit. Sweep process-death orphans too.
        store.references().forEach { ref ->
            val record = jobLedger.payloadOwner(ref)
            if (record == null) {
                store.delete(ref)
            } else if (record.state.isTerminal) {
                val currentSchedule = jobLedger.scheduleForJob(record.profileId, record.jobId)
                val payload = currentSchedule?.let { loadPayloadLocked(record, it) }
                if (currentSchedule == null || currentSchedule.enabled != true &&
                    (payload == null || !retainLateUiBinding(record, currentSchedule, payload))) {
                    store.delete(ref)
                }
            }
        }
    }

    private fun failMalformedLocked(record: JobRecord) {
        finishLocked(record, JobState.FAILED, "storage payload missing or malformed")
        payloadStore?.delete(record.jobId)
    }

    private fun advanceCompletedLocked(current: JobRecord, schedule: JobSchedule, payload: AgentJobPayload) {
        val interval = schedule.intervalMs ?: return
        val nextJobId = UUID.nameUUIDFromBytes("${schedule.scheduleId}:${current.jobId}".toByteArray(Charsets.UTF_8)).toString()
        payloadStore!!.save(nextJobId, payload.copy(
            mode = AgentJobMode.NATIVE,
            streamId = null,
            runId = null,
            mirrorToken = null,
            executionGeneration = null,
            operationToken = "agent:$nextJobId",
            preAdmissionSnapshot = null,
            pendingAction = null,
            admissionPending = false,
            createdAt = System.currentTimeMillis(),
        ))
        val next = ledger!!.advanceScheduleWithJob(profileId = current.profileId, scheduleId = schedule.scheduleId,
            expectedUpdatedAt = schedule.updatedAt, expectedJobId = current.jobId, nextJobId = nextJobId,
            sessionId = payload.sessionId, notificationId = "agent:$nextJobId", payloadRef = nextJobId,
            nextRunAt = maxOf(current.updatedAt + interval, System.currentTimeMillis()))
        if (next != null) {
            payloadStore!!.delete(current.jobId)
            publishJobLocked(next.job)
            runCatching { scheduleAlarm(next.schedule) }
        }
        // Failed transaction retains success + enabled schedule. Retry the same successor.
    }

    private fun execute(schedule: JobSchedule, initial: JobRecord, payload: AgentJobPayload,
        generation: Long, owner: String, snapshot: HermesRuntime.Snapshot) {
        val jobLedger = ledger ?: return
        val client = AgentJobClient {
            check(isGenerationActive(generation)) { "worker generation expired" }
            snapshot
        }
        var current = initial
        var boundPayload = payload
        var identity = payload.runIdentity()
        var admissionMarked = payload.admissionPending
        try {
            if (payload.mode == AgentJobMode.UI_HANDOFF && payload.streamId == null && !admissionMarked) {
                boundPayload = synchronized(lock) {
                    val latest = jobLedger.get(initial.profileId, initial.jobId) ?: return
                    if (latest.state != JobState.QUEUED || latest.updatedAt != initial.updatedAt) return
                    val marked = boundPayload.copy(admissionPending = true)
                    payloadStore?.save(schedule.payloadRef, marked)
                    admissionMarked = true
                    marked
                }
            }
            if (payload.mode == AgentJobMode.UI_HANDOFF) {
                val deadline = System.currentTimeMillis() + UI_HANDOFF_TIMEOUT_MS
                while (System.currentTimeMillis() < deadline) {
                    val binding = synchronized(lock) {
                        if (!isGenerationActive(generation)) return
                        val latest = jobLedger.get(initial.profileId, initial.jobId) ?: return
                        if (latest.state != JobState.QUEUED || latest.updatedAt != initial.updatedAt) return
                        loadPayloadLocked(latest, schedule)
                    } ?: throw IllegalStateException("storage payload malformed")
                    val expected = binding.runIdentity()
                    if (expected != null && !expected.hasSafeOwnerTuple) {
                        // A stream id without the durable run owner is not a
                        // binding. Do not let a later status lookup complete it
                        // from the session's currently active turn.
                        markRecovery(generation, current, "UI handoff identity unavailable")
                        return
                    }
                    if (expected != null) {
                        val status = runCatching { client.streamStatus(binding.sessionId, expected) }.getOrNull()
                        if (status != null && (status.active || status.terminal) &&
                            status.identity.hasSafeOwnerTuple) {
                            identity = status.identity
                            boundPayload = binding.withIdentity(identity)
                            break
                        }
                    } else {
                        val recovered = recoverUiHandoffIdentity(client, binding)
                        if (recovered != null) {
                            val adopted = synchronized(lock) {
                                adoptUiHandoffIdentityLocked(initial, schedule, binding, recovered)
                            } ?: return
                            boundPayload = adopted.first
                            identity = adopted.second
                            break
                        }
                    }
                    Thread.sleep(1_000L)
                }
                if (identity == null) {
                    markRecovery(generation, current, "UI handoff identity unavailable")
                    return
                }
            }
            current = synchronized(lock) {
                if (!isGenerationActive(generation)) return
                if (current.jobId in controlJobs) return
                jobLedger.transition(current.profileId, current.jobId, JobState.QUEUED, current.updatedAt,
                    JobState.RUNNING, workerId = owner)?.also { publishJobLocked(it) } ?: return
            }
            if (boundPayload.mode == AgentJobMode.NATIVE && boundPayload.admissionPending && identity == null) {
                val recovered = recoverNativeAdmissionIdentity(client, boundPayload)
                if (recovered != null) {
                    boundPayload = recovered.first
                    identity = recovered.second
                } else {
                    // Never clear this marker on a mere prompt match: an
                    // ordinary turn may reuse the same text. Explicit resume
                    // is the only path that authorizes a fresh admission.
                    markRecovery(generation, current, "Agent admission identity unavailable; refusing duplicate start")
                    return
                }
            }
            if (boundPayload.pendingAction == "cancel" && identity == null) {
                markRecovery(generation, current, "cancel requested before exact stream identity was recovered")
                return
            }
            if (boundPayload.mode == AgentJobMode.NATIVE && identity == null) {
                val preAdmission = client.sessionStatus(boundPayload.sessionId)
                val preAdmissionSnapshot = client.admissionSnapshot(preAdmission)
                if (!preAdmissionSnapshot.isIdle()) {
                    markRecovery(generation, current, "Agent admission precondition is not idle; refusing duplicate start")
                    return
                }
                boundPayload = synchronized(lock) {
                    val latest = jobLedger.get(current.profileId, current.jobId) ?: return@synchronized boundPayload
                    if (latest.state != JobState.RUNNING || latest.updatedAt != current.updatedAt) return@synchronized boundPayload
                    admissionMarked = true
                    boundPayload.copy(
                        admissionPending = true,
                        preAdmissionSnapshot = preAdmissionSnapshot,
                    ).also {
                        payloadStore?.save(schedule.payloadRef, it)
                    }
                }
                val admitted = client.start(boundPayload, preAdmission)
                    ?: throw IllegalStateException("Agent submission identity unavailable")
                identity = admitted
                boundPayload = persistIdentity(current, schedule, boundPayload, identity) ?: return
            } else if (identity != null) {
                boundPayload = persistIdentity(current, schedule, boundPayload, identity) ?: return
            }
            val runIdentity = identity ?: throw IllegalStateException("Agent stream identity unavailable")
            var lastHeartbeat = System.currentTimeMillis()
            while (isGenerationActive(generation)) {
                val action = synchronized(lock) {
                    if (!isGenerationActive(generation)) return
                    actions.remove(current.jobId)
                } ?: when (boundPayload.pendingAction) {
                    "cancel" -> JobAction.CANCEL
                    "pause" -> JobAction.PAUSE
                    else -> null
                }
                if (action != null) {
                    val cancellation = client.cancel(runIdentity)
                    val inspectJournal = cancellation == AgentJobClient.CancelResult.NOT_ACTIVE ||
                        cancellation == AgentJobClient.CancelResult.DELIVERY_UNCERTAIN
                    val settled = if (!inspectJournal) {
                        null
                    } else {
                        runCatching {
                            terminalOutcome(client.streamStatus(boundPayload.sessionId, runIdentity))
                        }.getOrNull()
                    }
                    if (settled != null) {
                        synchronized(lock) {
                            if (!isGenerationActive(generation)) return@synchronized
                            settleTerminalOutcomeLocked(
                                current,
                                settled,
                                if (settled == JobState.FAILED) "Agent execution failed" else null,
                                schedule,
                                boundPayload,
                            )
                        }
                    } else if (cancellation == AgentJobClient.CancelResult.CONFIRMED) {
                        finish(
                            generation,
                            current,
                            if (action == JobAction.CANCEL) JobState.CANCELLED else JobState.PAUSED,
                            "worker paused",
                            schedule,
                            boundPayload,
                            honorActions = false,
                            clearCancellationMarker = true,
                        )
                    } else {
                        markRecovery(generation, current, "cancel delivery uncertain; journal recovery required")
                    }
                    return
                }
                val status = client.streamStatus(boundPayload.sessionId, runIdentity)
                if (!isGenerationActive(generation)) return
                val outcome = terminalOutcome(status)
                if (outcome != null) {
                    finish(
                        generation,
                        current,
                        outcome,
                        if (outcome == JobState.FAILED) "Agent execution failed" else null,
                        schedule,
                        boundPayload,
                        honorActions = false,
                        clearCancellationMarker = outcome == JobState.CANCELLED,
                    )
                    return
                }
                val now = System.currentTimeMillis()
                if (!status.active && now - lastHeartbeat >= UI_HANDOFF_TIMEOUT_MS) {
                    markRecovery(generation, current, "Agent outcome unavailable; journal recovery required")
                    return
                }
                if (now - lastHeartbeat >= HEARTBEAT_INTERVAL_MS) {
                    current = synchronized(lock) {
                        if (!isGenerationActive(generation)) return
                        jobLedger.heartbeat(current.profileId, current.jobId, current.updatedAt, owner, now)
                            ?.also { activeHeartbeatAt = it.heartbeatAt } ?: return
                    }
                    lastHeartbeat = now
                }
                Thread.sleep(1_000L)
            }
        } catch (_: Throwable) {
            if (identity != null || admissionMarked) {
                markRecovery(generation, current, "Agent execution delivery uncertain; journal recovery required")
            } else {
                finish(generation, current, JobState.FAILED, "Agent execution unavailable", honorActions = false)
            }
        }
    }

    private fun recoverNativeAdmissionIdentity(
        client: AgentJobClient,
        admission: AgentJobPayload,
    ): Pair<AgentJobPayload, AgentJobClient.RunIdentity>? {
        val snapshot = admission.preAdmissionSnapshot ?: return null
        if (!snapshot.isIdle()) return null
        val session = runCatching { client.sessionStatus(admission.sessionId) }.getOrNull() ?: return null
        if (session.streamId != null && session.journalStreamId != null &&
            session.streamId != session.journalStreamId) return null
        val recoveredStream = session.streamId ?: session.journalStreamId ?: return null
        val recoveredGoal = session.pendingGoalContinuationId ?:
            session.composerDraftGoalContinuationId.takeIf { session.composerDraftText == admission.prompt }
        val promptMatches = session.pendingUserMessage == admission.prompt &&
            recoveredGoal == admission.goalContinuationId
        val recoveredOperationToken = session.pendingOperationToken ?:
            session.composerDraftOperationToken.takeIf { session.composerDraftText == admission.prompt }
        // The pinned WebUI does not carry the Android-local admission token in
        // /api/chat/start. Without an exact server-visible echo there is no
        // causal proof that this stream belongs to this admission rather than
        // a later identical turn. Fail closed and retain custody.
        if (!promptMatches || admission.operationToken.isNullOrBlank() ||
            recoveredOperationToken != admission.operationToken) return null
        val expected = AgentJobClient.RunIdentity(
            streamId = recoveredStream,
            runId = session.journalRunId,
            mirrorToken = session.journalMirrorToken,
            executionGeneration = session.journalExecutionGeneration,
        )
        if (!expected.hasSafeOwnerTuple) return null
        val recovered = runCatching { client.streamStatus(admission.sessionId, expected) }.getOrNull() ?: return null
        if (!recovered.active && !recovered.terminal) return null
        val identity = recovered.identity
        if (!identity.hasSafeOwnerTuple) return null
        return admission.withIdentity(identity) to identity
    }

    /** A durable cancel or pause may be delivered once the exact owner is proven. */
    private fun pendingActionSurvivesRecovery(payload: AgentJobPayload): Boolean =
        payload.pendingAction == null ||
            payload.pendingAction == "cancel" ||
            payload.pendingAction == "pause"

    private fun adoptUiHandoffIdentityLocked(
        original: JobRecord,
        schedule: JobSchedule,
        binding: AgentJobPayload,
        recovered: Pair<AgentJobPayload, AgentJobClient.RunIdentity>,
    ): Pair<AgentJobPayload, AgentJobClient.RunIdentity>? {
        val identity = recovered.second
        if (!identity.hasSafeOwnerTuple) return null
        val latest = ledger?.get(original.profileId, original.jobId) ?: return null
        if (latest.state != JobState.QUEUED || latest.updatedAt != original.updatedAt) return null
        val latestSchedule = ledger?.scheduleForJob(original.profileId, original.jobId) ?: return null
        if (latestSchedule.scheduleId != schedule.scheduleId) return null
        val latestPayload = loadPayloadLocked(latest, latestSchedule) ?: return null
        if (latestPayload.mode != AgentJobMode.UI_HANDOFF ||
            latestPayload.sessionId != binding.sessionId ||
            latestPayload.prompt != binding.prompt ||
            latestPayload.goalContinuationId != binding.goalContinuationId ||
            latestPayload.operationToken != binding.operationToken
        ) return null
        val existing = latestPayload.runIdentity()
        if (existing != null) {
            if (!existing.hasSafeOwnerTuple || existing.ownerTuple != identity.ownerTuple) return null
            return latestPayload to existing
        }
        // A durable cancel or pause may proceed only after this exact owner is
        // proven; the action itself is then delivered to that recovered stream.
        if (!pendingActionSurvivesRecovery(latestPayload)) return null
        val updated = latestPayload.withIdentity(identity)
        val store = payloadStore ?: return null
        runCatching { store.save(latestSchedule.payloadRef, updated) }.getOrElse { return null }
        return updated to identity
    }

    private fun recoverUiHandoffIdentity(
        client: AgentJobClient,
        binding: AgentJobPayload,
    ): Pair<AgentJobPayload, AgentJobClient.RunIdentity>? {
        val session = runCatching { client.sessionStatus(binding.sessionId) }.getOrNull() ?: return null
        if (session.streamId != null && session.journalStreamId != null &&
            session.streamId != session.journalStreamId) return null
        val recoveredStream = session.streamId ?: session.journalStreamId ?: return null
        val recoveredGoal = session.pendingGoalContinuationId ?:
            session.composerDraftGoalContinuationId.takeIf { session.composerDraftText == binding.prompt }
        val continuationMatches = recoveredGoal == binding.goalContinuationId
        val promptMatches = session.pendingUserMessage == binding.prompt &&
            continuationMatches
        val recoveredOperationToken = session.pendingOperationToken ?:
            session.composerDraftOperationToken.takeIf { session.composerDraftText == binding.prompt }
        // Prompt text and continuation are not enough to identify a
        // cancellation-capable handoff. The server-side token must be present
        // and exactly equal to the durable Android submission token.
        val operationMatches = recoveredOperationToken != null &&
            binding.operationToken != null && recoveredOperationToken == binding.operationToken
        // A terminal journal without the authoritative prompt/draft proof is
        // not enough to bind a UI handoff: it may belong to a later turn.
        // Leave the durable row recoverable instead of adopting the wrong run.
        if (!promptMatches || !operationMatches) return null
        val recovered = runCatching {
            client.streamStatus(
                binding.sessionId,
                AgentJobClient.RunIdentity(
                    streamId = recoveredStream,
                    runId = session.journalRunId,
                    mirrorToken = session.journalMirrorToken,
                    executionGeneration = session.journalExecutionGeneration,
                ),
            )
        }.getOrNull() ?: return null
        if (!recovered.active && !recovered.terminal) return null
        val identity = recovered.identity
        if (!identity.hasSafeOwnerTuple) return null
        return binding.withIdentity(identity) to identity
    }

    private fun AgentJobPayload.runIdentity(): AgentJobClient.RunIdentity? =
        streamId?.takeIf { it.isNotBlank() }?.let {
            AgentJobClient.RunIdentity(it, runId, mirrorToken, executionGeneration)
        }

    private fun AgentJobPayload.withIdentity(identity: AgentJobClient.RunIdentity): AgentJobPayload = copy(
        streamId = identity.streamId,
        runId = identity.runId ?: runId,
        mirrorToken = identity.mirrorToken ?: mirrorToken,
        executionGeneration = identity.executionGeneration ?: executionGeneration,
        preAdmissionSnapshot = null,
        admissionPending = false,
    )

    private fun persistIdentity(
        current: JobRecord,
        schedule: JobSchedule,
        payload: AgentJobPayload,
        identity: AgentJobClient.RunIdentity,
    ): AgentJobPayload? = synchronized(lock) {
        if (!identity.hasSafeOwnerTuple) return@synchronized null
        val latest = ledger?.get(current.profileId, current.jobId) ?: return@synchronized null
        if (latest.state != JobState.RUNNING || latest.updatedAt != current.updatedAt) return@synchronized null
        val latestPayload = loadPayloadLocked(latest, schedule) ?: return@synchronized null
        if (latestPayload.mode != payload.mode ||
            latestPayload.sessionId != payload.sessionId ||
            latestPayload.prompt != payload.prompt ||
            latestPayload.goalContinuationId != payload.goalContinuationId ||
            latestPayload.operationToken != payload.operationToken
        ) return@synchronized null
        val existing = latestPayload.runIdentity()
        if (existing != null) {
            if (!existing.hasSafeOwnerTuple || existing.ownerTuple != identity.ownerTuple) return@synchronized null
            return@synchronized latestPayload
        }
        // A pending cancel or pause may proceed only after this exact owner is
        // proven; other markers remain fail-closed until their owner is known.
        if (!pendingActionSurvivesRecovery(latestPayload)) {
            return@synchronized null
        }
        val updated = latestPayload.withIdentity(identity)
        payloadStore?.save(schedule.payloadRef, updated)
        updated
    }

    private fun markRecovery(generation: Long, current: JobRecord, error: String) = synchronized(lock) {
        if (!isGenerationActive(generation)) return@synchronized
        ledger?.markRecoveryNeeded(current.profileId, current.jobId, current.state, current.updatedAt, error)
            ?.also { publishJobLocked(it) }
    }

    private fun terminalOutcome(status: AgentJobClient.StreamStatus): JobState? {
        if (!status.terminal) return null
        return when (status.terminalState) {
            "completed" -> JobState.SUCCEEDED
            "interrupted-by-user" -> JobState.CANCELLED
            "errored" -> JobState.FAILED
            "interrupted-by-crash" -> JobState.FAILED
            "tool_limit_reached" -> JobState.FAILED
            else -> null
        }
    }

    /** Apply an exact remote journal outcome with one local revision check. */
    private fun settleTerminalOutcomeLocked(
        current: JobRecord,
        outcome: JobState,
        error: String? = null,
        schedule: JobSchedule? = null,
        payload: AgentJobPayload? = null,
    ): Boolean {
        val latest = ledger?.get(current.profileId, current.jobId) ?: return false
        if (latest.state != current.state || latest.updatedAt != current.updatedAt) return false
        val markerSchedule = schedule ?: ledger?.scheduleForJob(latest.profileId, latest.jobId)
        val markerPayload = markerSchedule?.let { loadPayloadLocked(latest, it) } ?: payload
        if (markerSchedule != null &&
            (markerPayload?.pendingAction == "cancel" || markerPayload?.pendingAction == "pause") &&
            !clearPendingCancellationLocked(latest, markerSchedule, markerPayload)) {
            enableScheduleLocked(latest.profileId, latest.jobId, System.currentTimeMillis())
            wakeService()
            return false
        }
        actions.remove(latest.jobId)
        // An already terminal local cancellation is immutable history. Exact
        // remote terminal proof still releases its marker, payload and alarm.
        val target = if (latest.state.isTerminal) latest.state else outcome
        val settled = finishLocked(latest, target, error, allowTerminalOutcome = true) ?: return false
        if (target == JobState.SUCCEEDED && markerSchedule?.intervalMs != null && markerPayload != null) {
            runCatching { advanceCompletedLocked(settled, markerSchedule, markerPayload) }
        }
        return true
    }

    private fun isGenerationActive(generation: Long): Boolean = synchronized(lock) {
        workerGeneration == generation && executor?.isShutdown == false && workerId.isNotBlank()
    }

    private fun finish(generation: Long, current: JobRecord, next: JobState, error: String?,
        schedule: JobSchedule? = null, payload: AgentJobPayload? = null,
        honorActions: Boolean = true,
        clearCancellationMarker: Boolean = false) = synchronized(lock) {
        if (!isGenerationActive(generation)) return@synchronized
        val action = actions.remove(current.jobId)
        val target = if (!honorActions) next else when (action) {
            JobAction.CANCEL -> JobState.CANCELLED
            JobAction.PAUSE -> JobState.PAUSED
            null -> next
        }
        if (clearCancellationMarker && (target == JobState.CANCELLED || target == JobState.PAUSED)) {
            val markerSchedule = schedule ?: ledger?.scheduleForJob(current.profileId, current.jobId)
            val markerPayload = markerSchedule?.let { loadPayloadLocked(current, it) } ?: payload
            val cleanupReady = when {
                markerSchedule == null -> markerPayload == null
                markerPayload == null -> true
                else -> clearPendingCancellationLocked(current, markerSchedule, markerPayload)
            }
            if (!cleanupReady) {
                if (!current.state.isTerminal) {
                    ledger?.markRecoveryNeeded(
                        current.profileId,
                        current.jobId,
                        current.state,
                        current.updatedAt,
                        "remote cancellation confirmed; local payload cleanup pending",
                    )?.also { publishJobLocked(it) }
                }
                enableScheduleLocked(current.profileId, current.jobId, System.currentTimeMillis())
                wakeService()
                return@synchronized
            }
        }
        val finished = finishLocked(current, target, error) ?: return@synchronized
        if (target == JobState.SUCCEEDED && schedule?.intervalMs != null && payload != null) {
            runCatching { advanceCompletedLocked(finished, schedule, payload) }
        }
    }

    private fun finishLocked(
        current: JobRecord,
        next: JobState,
        error: String?,
        allowTerminalOutcome: Boolean = false,
    ): JobRecord? {
        val currentSchedule = ledger?.scheduleForJob(current.profileId, current.jobId)
        val currentPayload = currentSchedule?.let { loadPayloadLocked(current, it) }
        if (next == JobState.CANCELLED && admissionOutcomeUncertain(currentPayload)) {
            val retained = if (currentSchedule != null && currentPayload != null) {
                retainAdmissionRecoveryLocked(
                    current,
                    currentSchedule,
                    currentPayload,
                    "cancel requested before admission identity recovery; exact remote outcome pending",
                )
            } else {
                null
            }
            if (retained == null) return null
            publishJobLocked(retained)
            return retained
        }
        val finished = if (allowTerminalOutcome) {
            ledger?.settleTerminal(
                current.profileId,
                current.jobId,
                current.state,
                current.updatedAt,
                next,
                error = error,
            )
        } else {
            ledger?.transition(current.profileId, current.jobId, current.state, current.updatedAt, next, error = error)
        } ?: return null
        val finishedSchedule = ledger?.scheduleForJob(current.profileId, current.jobId)
        val finishedPayload = finishedSchedule?.let { loadPayloadLocked(finished, it) }
        val periodic = next == JobState.SUCCEEDED && finishedSchedule?.intervalMs != null
        val admissionUncertain = admissionOutcomeUncertain(finishedPayload)
        val retainLateBinding = finishedSchedule != null && finishedPayload != null &&
            retainLateUiBinding(finished, finishedSchedule, finishedPayload)
        if (!periodic && !admissionUncertain) disableScheduleLocked(current.profileId, current.jobId)
        if (admissionUncertain && finishedSchedule != null && finishedPayload != null) {
            // Preserve the action the caller actually requested: a repeated pause
            // must not be rewritten into a cancel by admission recovery.
            val retained = retainAdmissionRecoveryLocked(
                finished,
                finishedSchedule,
                finishedPayload,
                "terminal local state reached before admission identity recovery; exact remote outcome pending",
                pendingAction = finishedPayload.pendingAction ?: "cancel",
            )
            if (retained != null) {
                publishJobLocked(retained)
                return retained
            }
            // Keep the existing payload and an active schedule even if writing
            // the cancel marker failed; reconciliation can retry the durable
            // intent instead of deleting uncertain custody.
            enableScheduleLocked(current.profileId, current.jobId, System.currentTimeMillis())
            wakeService()
        }
        if (finished.state.isTerminal && !periodic && !retainLateBinding && !admissionUncertain) {
            payloadStore?.delete(current.jobId)
        }
        publishJobLocked(finished)
        return finished
    }

    private fun alarmIntent(context: Context, jobId: String, profileId: String): Intent =
        Intent(context, AgentJobAlarmReceiver::class.java).setAction(AgentJobAlarmReceiver.ACTION)
            .setData(Uri.parse("hermes://agent-job/${Uri.encode(profileId)}/${Uri.encode(jobId)}"))
            .putExtra(AgentJobAlarmReceiver.EXTRA_JOB_ID, jobId)
            .putExtra(AgentJobAlarmReceiver.EXTRA_PROFILE, profileId)

    private fun scheduleAlarm(schedule: JobSchedule) {
        val context = appContext ?: return
        if (!schedule.enabled || schedule.nextRunAt == ALARM_MAX || schedule.nextRunAt <= System.currentTimeMillis()) return
        val pending = PendingIntent.getBroadcast(context, 0, alarmIntent(context, schedule.jobId, schedule.profileId),
            PendingIntent.FLAG_UPDATE_CURRENT or pendingFlags())
        val manager = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        manager.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, schedule.nextRunAt, pending)
    }

    private fun cancelAlarm(jobId: String, profileId: String) {
        val context = appContext ?: return
        val pending = PendingIntent.getBroadcast(context, 0, alarmIntent(context, jobId, profileId),
            PendingIntent.FLAG_NO_CREATE or pendingFlags()) ?: return
        (context.getSystemService(Context.ALARM_SERVICE) as AlarmManager).cancel(pending)
        pending.cancel()
    }

    private fun wakeService() {
        appContext?.let { context -> runCatching { HermesService.send(context, HermesService.ACTION_RUN_JOBS) } }
    }

    private fun publishJobLocked(record: JobRecord) {
        appContext?.let { context -> runCatching { AgentJobNotification.show(context, record) } }
        runCatching { publishAgentSummary() }
    }

    private fun publishAgentSummary() {
        val active = ledger?.recoveryJobs(AGENT_PROFILE)?.count { !it.state.isTerminal } ?: 0
        HermesRuntime.update { it.copy(agentJobs = active) }
    }

    fun jobsJson(profileId: String = AGENT_PROFILE): String = synchronized(lock) {
        val jobs = JSONArray()
        ledger?.list(profileId, 200)?.forEach { jobs.put(jobJson(it, ledger?.scheduleForJob(profileId, it.jobId))) }
        JSONObject().put("profile", profileId).put("jobs", jobs).toString()
    }

    fun jobDiagnosticsJson(): String = synchronized(lock) {
        val context = appContext ?: return@synchronized JSONObject().put("initialized", false).toString()
        val records = ledger?.recoveryJobs(AGENT_PROFILE).orEmpty()
        val schedules = records.mapNotNull { ledger?.scheduleForJob(AGENT_PROFILE, it.jobId) }
        val active = activeJobId?.let { ledger?.get(AGENT_PROFILE, it) }
        JSONObject().apply {
            put("initialized", true)
            put("workerAlive", executor?.isShutdown == false)
            put("workerId", workerId)
            put("activeJobId", activeJobId ?: JSONObject.NULL)
            put("heartbeatAt", activeHeartbeatAt ?: JSONObject.NULL)
            put("appVisible", HermesRuntime.snapshot.appVisible)
            put("runtimePhase", runtime.phase.name.lowercase())
            put("runtimeJobId", HermesRuntime.snapshot.runtimeJobId)
            put("runtimeJobState", HermesRuntime.snapshot.runtimeJobState)
            put("nextRunAt", schedules.filter { it.enabled && it.nextRunAt != ALARM_MAX }.minOfOrNull { it.nextRunAt } ?: JSONObject.NULL)
            put("dueSchedules", schedules.count { it.enabled && it.nextRunAt <= System.currentTimeMillis() })
            put("lastRecoveryAt", lastRecoveryAt)
            put("activeJobState", active?.state?.value ?: JSONObject.NULL)
            put("activeJobWorkerId", active?.workerId ?: JSONObject.NULL)
            put("notification", AgentJobNotification.channelDiagnostics(context))
        }.toString()
    }

    private fun jobJson(record: JobRecord, schedule: JobSchedule?): JSONObject = JSONObject().apply {
        put("jobId", record.jobId)
        put("profileId", record.profileId)
        put("kind", "agent")
        put("state", record.state.value)
        put("createdAt", record.createdAt)
        put("updatedAt", record.updatedAt)
        put("startedAt", record.startedAt ?: JSONObject.NULL)
        put("finishedAt", record.finishedAt ?: JSONObject.NULL)
        put("retryCount", record.retryCount)
        put("lastError", record.lastError ?: JSONObject.NULL)
        put("sessionId", record.sessionId ?: JSONObject.NULL)
        put("workerId", record.workerId ?: JSONObject.NULL)
        put("heartbeatAt", record.heartbeatAt ?: JSONObject.NULL)
        put("nextRunAt", schedule?.nextRunAt ?: JSONObject.NULL)
        put("intervalMs", schedule?.intervalMs ?: JSONObject.NULL)
        put("scheduleEnabled", schedule?.enabled ?: false)
    }

    private fun pendingFlags(): Int = if (Build.VERSION.SDK_INT >= 23) PendingIntent.FLAG_IMMUTABLE else 0
    private enum class JobAction { PAUSE, CANCEL }
}
