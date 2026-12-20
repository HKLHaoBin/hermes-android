"""Source/SQLite regressions for the twelve PR #15 scheduler findings.

These tests inspect production Kotlin and exercise its actual DDL/CAS predicates
with Python SQLite. They do not compile or execute Kotlin/Android, and the SQLite
fixtures are not device/process-death evidence.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import subprocess
import unittest
from urllib.parse import urlsplit

from android_gateway_bridge import _admission_matches_session, _recovered_owner

ROOT = Path(__file__).resolve().parents[1]
JAVA = "android/app/src/main/java/io/github/hermesandroid/"


def source(name: str) -> str:
    relative = JAVA + name + ".kt"
    ref = os.environ.get("ISSUE10_BASELINE_REF")
    if ref:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), "show", f"{ref}:{relative}"], text=True,
        ).replace("\r\n", "\n")
    return (ROOT / relative).read_text(encoding="utf-8")


def operation(text: str, name: str) -> str:
    """Bound to a class-level operation; a missing boundary is a test error."""
    match = re.search(r"^    (?:private )?fun " + re.escape(name) + r"\(", text, re.M)
    if match is None:
        raise AssertionError(f"missing production operation: {name}")
    following = re.search(r"^    (?:@Synchronized|(?:private )?fun |companion object)", text[match.end():], re.M)
    if following is None:
        raise AssertionError(f"missing end of production operation: {name}")
    return text[match.start():match.end() + following.start()]


LEDGER = source("JobLedger")
COORDINATOR = source("AgentJobCoordinator")
JOB_LEDGER = source("JobLedger")
PAYLOAD = source("AgentJobPayloadStore")
SERVICE = source("HermesService")
ACTIVITY = source("MainActivity")
ASSETS = source("AssetServer")
CLIENT = source("AgentJobClient")
RUNTIME_LEDGER = source("RuntimeJobLedger")


class Issue10RecoveryRegressionTests(unittest.TestCase):
    def test_notification_resume_defers_until_runtime_is_ready_instead_of_cancelling_early(self):
        start = SERVICE.index("override fun onStartCommand")
        controls = SERVICE[start:SERVICE.index("override fun onDestroy", start)]
        self.assertIn("ACTION_RESUME_JOB", controls)
        self.assertIn("HermesRuntime.Phase.RUNNING", controls)
        self.assertIn("launch()", controls)
        self.assertIn("deferJobControlUntilRuntimeReady", controls)
        self.assertLess(controls.index("deferJobControlUntilRuntimeReady"), controls.index("ACTION_RESUME_JOB ->"))
        replay = SERVICE[SERVICE.index("private fun replayDeferredJobControls") :]
        self.assertIn("HermesRuntime.snapshot.phase != HermesRuntime.Phase.RUNNING", replay)
        self.assertLess(replay.index("HermesRuntime.snapshot.phase != HermesRuntime.Phase.RUNNING"), replay.index("when (control.action)"))

    def test_payload_delete_is_declared_validated_and_idempotent(self):
        delete = operation(PAYLOAD, "delete")
        self.assertIn("requireValidRef(payloadRef)", delete)
        self.assertIn("!target.exists() || target.delete()", delete)
        self.assertIn('.tmp', delete)
        self.assertIn("payloadStore?.delete", COORDINATOR)

    def test_create_is_one_transaction_and_payload_survives_post_commit_side_effects(self):
        create = operation(LEDGER, "createWithSchedule")
        begin = create.index("db.beginTransaction()")
        job = create.index("insertWithOnConflict(TABLE")
        schedule = create.index("insertWithOnConflict(\n                    SCHEDULE_TABLE")
        commit = create.rindex("db.setTransactionSuccessful()")
        self.assertLess(begin, job)
        self.assertLess(job, schedule)
        self.assertLess(schedule, commit)
        self.assertIn("finally {\n            db.endTransaction()", create)
        publish = operation(COORDINATOR, "createJob")
        self.assertIn("jobLedger.createWithSchedule", publish)
        self.assertLess(publish.index("throw error"), publish.index("publishJobLocked(created.job)"))

    def test_recovery_is_not_the_newest_200_ui_window(self):
        recovery = operation(LEDGER, "recoveryJobs")
        self.assertNotIn("safeLimit", recovery)
        self.assertNotIn("MAX_LIMIT", recovery)
        reconcile = operation(COORDINATOR, "reconcileSchedules")
        self.assertIn("jobLedger.recoveryJobs(AGENT_PROFILE)", reconcile)
        self.assertIn("loadPayloadLocked(record, it)", reconcile)
        self.assertNotIn("jobLedger.list(", reconcile)
        self.assertIn("store.references()", reconcile)
        self.assertIn("jobLedger.payloadOwner(ref)", reconcile)
        restore = operation(COORDINATOR, "restoreAfterProcessStart")
        self.assertIn("AgentJobNotification.show(context, record)", restore)
        self.assertIn("publishAgentSummary()", restore)
        self.assertIn("runCatching {\n            ledger?.recoveryJobs(AGENT_PROFILE)", restore)
        self.assertIn("runCatching {\n            if (wakeIfDue", restore)
        self.assertIn('put("recovery_needed", 1)', LEDGER)
        self.assertIn("record.recoveryNeeded", reconcile)
        self.assertIn("requeueRecovery", reconcile)

    def test_process_death_recovery_wakes_service_after_reconciling_due_schedules(self):
        restore = operation(COORDINATOR, "restoreAfterProcessStart")
        recover = operation(COORDINATOR, "recoverAfterProcessDeath")
        self.assertIn("restoreAfterProcessStart(context, wakeIfDue = true)", recover)
        self.assertIn("reconcileSchedules()", restore)
        self.assertIn("if (wakeIfDue && ledger?.dueSchedules()?.isNotEmpty() == true) wakeService()", restore)
        self.assertLess(restore.index("reconcileSchedules()"), restore.index("if (wakeIfDue"))

    def test_periodic_recovery_precedes_terminal_disable_and_uses_atomic_successor(self):
        recovery = operation(COORDINATOR, "reconcileSchedules")
        periodic = recovery.index("record.state == JobState.SUCCEEDED")
        terminal = recovery.index("record.state.isTerminal")
        self.assertLess(periodic, terminal)
        self.assertIn("advanceCompletedLocked(record, schedule, payload)", recovery)
        advance = operation(COORDINATOR, "advanceCompletedLocked")
        self.assertIn("UUID.nameUUIDFromBytes", advance)
        self.assertIn("ledger!!.advanceScheduleWithJob", advance)
        self.assertLess(advance.index("if (next != null)"), advance.index("payloadStore!!.delete(current.jobId)"))
        transaction = operation(LEDGER, "advanceScheduleWithJob")
        self.assertLess(transaction.index("db.beginTransaction()"), transaction.index("db.insertOrThrow(TABLE"))
        self.assertIn("if (changed != 1) return null", transaction)
        self.assertLess(transaction.index("if (changed != 1)"), transaction.index("db.setTransactionSuccessful()"))

    def test_resume_schedule_and_retry_are_one_transaction(self):
        resume = operation(LEDGER, "resumeWithSchedule")
        self.assertLess(resume.index("db.beginTransaction()"), resume.index("resume(profileId, jobId, now)"))
        self.assertLess(resume.index("setScheduleDue("), resume.index("db.setTransactionSuccessful()"))
        self.assertIn("db.endTransaction()", resume)
        public = operation(COORDINATOR, "resumeJob")
        self.assertIn("mode = AgentJobMode.NATIVE,", public)
        self.assertIn("streamId = null", public)
        self.assertIn("jobLedger.resumeWithSchedule", public)

    def test_stream_binding_never_adopts_the_latest_unrelated_stream(self):
        execute = operation(COORDINATOR, "execute")
        self.assertIn("client.streamStatus(binding.sessionId, expected)", execute)
        self.assertIn("status.active || status.terminal", execute)
        self.assertIn("client.streamStatus(boundPayload.sessionId, runIdentity)", execute)
        self.assertNotIn("latest unrelated", execute)
        self.assertIn("persistIdentity", execute)

        self.assertIn("client.cancel(runIdentity)", execute)
        self.assertIn("CancelResult.CONFIRMED", execute)
        self.assertIn("CancelResult.NOT_ACTIVE", execute)
        self.assertIn("pendingAction", execute)
        self.assertIn("pendingAction = \"cancel\"", COORDINATOR)
        self.assertIn("cancel delivery uncertain; journal recovery required", execute)
        self.assertIn('"Agent execution unavailable", honorActions = false', execute)
        self.assertIn('check(!session.running && !session.journalNonterminal)', operation(CLIENT, "start"))
        self.assertIn('put("goal_continuation_id", payload.goalContinuationId ?: "")', operation(CLIENT, "start"))
        self.assertIn('optBoolean("cancelled", false)', CLIENT)

    def test_bound_handoff_can_claim_an_already_terminal_exact_stream(self):
        execute = operation(COORDINATOR, "execute")
        binding = execute[execute.index("val expected = binding.runIdentity()"):execute.index("if (identity == null)")]
        self.assertIn("client.streamStatus(binding.sessionId, expected)", binding)
        self.assertIn("status.active || status.terminal", binding)
        self.assertNotIn("sessionStatus", binding)
        self.assertNotIn("status.running", binding)

    def test_agent_outcome_comes_from_the_bound_journal_not_session_idleness(self):
        for value in ('/api/chat/stream/status?stream_id=', 'if (observedStreamId != null)',
                      'observedRunId = journal?.nonBlank("run_id")',
                      'observedSessionId = journal?.nonBlank("session_id")',
                      'journal?.optBoolean("terminal", false)', 'journal?.nonBlank("terminal_state")',
                      'Agent journal run identity changed'):
            self.assertIn(value, CLIENT)
        execute = operation(COORDINATOR, "execute")
        self.assertNotIn("if (!status.running)", execute)
        self.assertIn("terminalOutcome(status)", execute)
        self.assertIn("Agent outcome unavailable", execute)
        terminal = operation(COORDINATOR, "terminalOutcome")
        self.assertIn("if (!status.terminal) return null", terminal)
        for state, target in (("completed", "SUCCEEDED"), ("interrupted-by-user", "CANCELLED"),
                              ("errored", "FAILED"), ("interrupted-by-crash", "FAILED"),
                              ("tool_limit_reached", "FAILED")):
            self.assertRegex(terminal, '"' + state + r'"\s*-> JobState\.' + target)

    def test_agent_admission_is_blocked_by_a_nonterminal_journal_even_when_session_is_idle(self):
        start = operation(CLIENT, "start")
        self.assertIn("journalNonterminal", CLIENT)
        self.assertIn("check(!session.running && !session.journalNonterminal)", start)

    def test_resume_proves_ui_owner_release_before_rewriting_custody(self):
        resume = operation(COORDINATOR, "resumeJob")
        self.assertIn("val remoteIdentity = payload.runIdentity()", resume)
        self.assertIn("val client = AgentJobClient { candidate.runtime }", resume)
        self.assertIn("client.cancel(remoteIdentity)", resume)
        self.assertIn("client.streamStatus(candidate.payload.sessionId, remoteIdentity)", resume)
        self.assertIn("if (!remoteSettled) return false", resume)
        self.assertLess(resume.index("client.cancel(remoteIdentity)"), resume.index("mode = AgentJobMode.NATIVE"))
        self.assertLess(
            resume.index("client.streamStatus(candidate.payload.sessionId, remoteIdentity)"),
            resume.index("mode = AgentJobMode.NATIVE"),
        )
        self.assertIn("latest.updatedAt != candidate.record.updatedAt", resume)
        self.assertIn("restorePayloadLocked", resume)

    def test_resume_does_not_turn_native_admission_uncertainty_into_a_fresh_start(self):
        resume = operation(COORDINATOR, "resumeJob")
        self.assertIn("payload.admissionPending && remoteIdentity == null", resume)
        self.assertIn("val remoteIdentity = candidate.remoteIdentity\n", resume)
        self.assertNotIn("candidate.remoteIdentity.takeIf", resume)
        self.assertIn("remoteIdentity != null && !remoteIdentity.hasSafeOwnerTuple", resume)
        self.assertIn("if (!remoteSettled) return false", resume)
        self.assertIn("preAdmissionSnapshot = null", resume)

    def test_native_admission_persists_an_idle_snapshot_before_start_and_requires_it_for_recovery(self):
        execute = operation(COORDINATOR, "execute")
        self.assertIn("val preAdmission = client.sessionStatus(boundPayload.sessionId)", execute)
        self.assertIn("preAdmissionSnapshot", execute)
        self.assertIn("client.start(boundPayload, preAdmission)", execute)
        native = operation(COORDINATOR, "recoverNativeAdmissionIdentity")
        self.assertIn("admission.preAdmissionSnapshot ?: return null", native)
        self.assertIn("snapshot.isIdle()", native)
        self.assertIn("admission.operationToken", native)
        self.assertIn("recoveredOperationToken != admission.operationToken", native)
        self.assertNotIn("recoveredOperationToken != null &&", native)
        store = PAYLOAD
        self.assertIn("preAdmissionSnapshot", store)
        self.assertIn("JSONObject", store)

    def test_ui_recovery_never_persists_a_stream_only_owner(self):
        execute = operation(COORDINATOR, "execute")
        self.assertIn("status.identity.hasSafeOwnerTuple", execute)
        handoff = operation(COORDINATOR, "recoverUiHandoffIdentity")
        self.assertIn("if (!identity.hasSafeOwnerTuple) return null", handoff)
        persist = operation(COORDINATOR, "persistIdentity")
        self.assertIn("if (!identity.hasSafeOwnerTuple) return@synchronized null", persist)

    def test_recovery_rejects_a_journal_owner_from_a_different_active_stream(self):
        for name in ("recoverNativeAdmissionIdentity", "recoverUiHandoffIdentity"):
            recovery = operation(COORDINATOR, name)
            self.assertIn("session.streamId != null && session.journalStreamId != null", recovery)
            self.assertIn("session.streamId != session.journalStreamId", recovery)

    def test_uncertain_ui_handoff_keeps_durable_custody_past_the_initial_wait(self):
        execute = operation(COORDINATOR, "execute")
        self.assertIn("mode == AgentJobMode.UI_HANDOFF", execute)
        self.assertIn("admissionPending = true", execute)
        retain = operation(COORDINATOR, "retainLateUiBinding")
        self.assertIn("payload.admissionPending", retain)
        self.assertNotIn("System.currentTimeMillis() - payload.createdAt", retain)

    def test_late_bound_ui_owner_is_retained_until_exact_cancel_proof(self):
        retain = operation(COORDINATOR, "retainLateUiBinding")
        self.assertIn('payload.pendingAction == "cancel"', retain)
        self.assertIn("payload.admissionPending", retain)
        self.assertIn("requestLateBoundCancellationLocked", COORDINATOR)

    def test_late_bound_cancel_uses_the_actual_state_revision_and_settles_after_proof(self):
        late_cancel = operation(COORDINATOR, "requestLateBoundCancellationLocked")
        self.assertIn("latest.state,", late_cancel)
        self.assertIn("latest.updatedAt,", late_cancel)
        self.assertIn("JobState.CANCELLED", late_cancel)
        self.assertNotIn(
            "JobState.CANCELLED,\n                        latest.updatedAt,\n                        \"late bind cancellation delivery uncertain",
            late_cancel,
        )
        self.assertIn("payloadStore?.delete", late_cancel)
        self.assertIn("disableScheduleLocked", late_cancel)

    def test_exact_remote_cancel_clears_the_pending_marker_before_terminal_cleanup(self):
        self.assertIn("clearPendingCancellationLocked", COORDINATOR)
        execute = operation(COORDINATOR, "execute")
        control = operation(COORDINATOR, "requestQueuedBoundActionLocked")
        self.assertIn("clearCancellationMarker", execute)
        self.assertIn("clearPendingCancellationLocked", control)
        self.assertIn("pendingAction = null", COORDINATOR)

    def test_terminal_cancel_cleanup_is_not_job_recovery_or_requeue(self):
        reconcile = operation(COORDINATOR, "reconcileSchedules")
        self.assertIn("record.recoveryNeeded", reconcile)
        self.assertIn("record.state != JobState.SUCCEEDED", reconcile)
        self.assertIn("record.state != JobState.CANCELLED", reconcile)
        self.assertIn("record.state == JobState.CANCELLED", reconcile)
        self.assertIn("requestLateBoundCancellationLocked", reconcile)
        self.assertIn('payload.pendingAction == "cancel"', reconcile)
        late_cancel = operation(COORDINATOR, "requestLateBoundCancellationLocked")
        cleanup = late_cancel[late_cancel.index("if (!cleanupReady)"):late_cancel.index("} else {", late_cancel.index("if (!cleanupReady)"))]
        self.assertNotIn("markRecoveryNeeded", cleanup)
        requeue = operation(LEDGER, "requeueRecovery")
        self.assertIn("if (current.state.isTerminal) return current", requeue)
        mark_recovery = operation(LEDGER, "markRecoveryNeeded")
        self.assertIn("if (expected.isTerminal) return null", mark_recovery)

    def test_not_active_completed_journal_wins_over_cancel_and_resume_branches(self):
        resume = operation(COORDINATOR, "resumeJob")
        self.assertIn("val cancellation = client.cancel(remoteIdentity)", resume)
        self.assertIn("CancelResult.NOT_ACTIVE", resume)
        self.assertIn(
            "terminalOutcome(client.streamStatus(candidate.payload.sessionId, remoteIdentity))",
            resume,
        )
        self.assertIn("settleTerminalOutcomeLocked", resume)
        self.assertLess(resume.index("settleTerminalOutcomeLocked"), resume.index("mode = AgentJobMode.NATIVE"))

        control = operation(COORDINATOR, "requestQueuedBoundActionLocked")
        self.assertIn("terminalOutcome(client.streamStatus(payload.sessionId, expectedIdentity))", control)
        self.assertIn("settleTerminalOutcomeLocked", control)
        self.assertLess(control.index("if (settled != null)"), control.index("else if (cancellation == AgentJobClient.CancelResult.CONFIRMED)"))

        execute = operation(COORDINATOR, "execute")
        self.assertIn("terminalOutcome(client.streamStatus(boundPayload.sessionId, runIdentity))", execute)
        self.assertIn("settleTerminalOutcomeLocked", execute)
        self.assertLess(execute.index("val settled"), execute.index("else if (cancellation == AgentJobClient.CancelResult.CONFIRMED)"))

    def test_terminal_journal_settlement_uses_the_expected_state_revision(self):
        settle = operation(LEDGER, "settleTerminal")
        self.assertIn("expectedUpdatedAt: Long", settle)
        self.assertIn("findVersion(profileId, jobId, expected, expectedUpdatedAt)", settle)
        self.assertIn("expectedUpdatedAt.toString()", settle)
        self.assertIn("settleTerminal", COORDINATOR)

    def test_late_bound_cancel_retry_key_is_released_even_when_cleanup_throws(self):
        late_cancel = operation(COORDINATOR, "requestLateBoundCancellationLocked")
        finally_start = late_cancel.rfind("finally {")
        self.assertGreater(finally_start, late_cancel.index("Thread({"))
        self.assertIn("controlJobs.remove(controlId)", late_cancel[finally_start:])
        catch_start = late_cancel.index("} catch (_: Throwable)")
        self.assertIn("enableScheduleLocked", late_cancel[catch_start:finally_start])
        self.assertIn("wakeService()", late_cancel[catch_start:finally_start])
        self.assertNotIn("controlJobs.remove(controlId)", late_cancel[late_cancel.index("val result"):catch_start])

    def test_bound_queued_controls_cancel_the_exact_stream_off_the_shared_mutation_gate(self):
        for name in ("cancelJob", "pauseJob"):
            self.assertIn("requestQueuedBoundActionLocked(current, JobAction.", operation(COORDINATOR, name))
        control = operation(COORDINATOR, "requestQueuedBoundActionLocked")
        self.assertIn("record.state != JobState.QUEUED", control)
        self.assertIn("payload.runIdentity()", control)
        self.assertIn("val snapshot = runtime", control)
        self.assertIn("val generation = workerGeneration", control)
        self.assertIn("Thread({", control)
        self.assertLess(control.index("client.cancel(expectedIdentity)"), control.index("synchronized(lock)"))
        self.assertIn("isGenerationActive(generation)", control)
        self.assertIn("controlJobs.remove(record.jobId)", control)
        self.assertIn("controlJobs.clear()", operation(COORDINATOR, "invalidateWorkerLocked"))
        self.assertIn("if (record.jobId in controlJobs) continue", operation(COORDINATOR, "tick"))

    def test_ui_handoff_cancel_before_admission_marker_retains_custody(self):
        activate = operation(COORDINATOR, "activateJob")
        self.assertIn("enableScheduleLocked", activate)
        self.assertIn("wakeService()", activate)
        execute = operation(COORDINATOR, "execute")
        self.assertLess(
            execute.index("val marked = boundPayload.copy(admissionPending = true)"),
            execute.index("val recovered = recoverUiHandoffIdentity(client, binding)"),
        )
        control = operation(COORDINATOR, "requestQueuedBoundActionLocked")
        self.assertIn("payload.mode == AgentJobMode.UI_HANDOFF", control)
        self.assertIn("payload.admissionPending || payload.mode == AgentJobMode.UI_HANDOFF", control)
        self.assertIn('payload.copy(pendingAction = "cancel", admissionPending = true)', control)
        self.assertIn("markRecoveryNeeded", control)
        custody_branch = control[control.index("if (expectedIdentity == null && action == JobAction.CANCEL"):control.index("if (expectedIdentity == null) return null")]
        self.assertNotIn("finishLocked", custody_branch)
        cancel = operation(COORDINATOR, "cancelJob")
        self.assertLess(
            cancel.index("requestQueuedBoundActionLocked(current, JobAction.CANCEL)"),
            cancel.index("finishLocked(current, JobState.CANCELLED"),
        )
        binding = operation(COORDINATOR, "bindUiStream")
        self.assertIn('pendingAction = if (payload.pendingAction == "pause") "pause" else "cancel"', binding)
        self.assertIn("payloadStore!!.save(schedule.payloadRef, boundPayload)", binding)
        self.assertIn("requestLateBoundCancellationLocked", binding)

    def test_unbound_ui_handoff_pause_or_failure_cannot_drop_remote_custody(self):
        create = operation(COORDINATOR, "createJob")
        self.assertIn("admissionPending = mode == AgentJobMode.UI_HANDOFF", create)
        uncertain = operation(COORDINATOR, "admissionOutcomeUncertain")
        self.assertIn("payload.runIdentity()?.hasSafeOwnerTuple != true", uncertain)
        self.assertIn("payload.admissionPending ||", uncertain)
        self.assertIn('payload.pendingAction == "cancel"', uncertain)
        finish = operation(COORDINATOR, "finishLocked")
        self.assertIn("if (next == JobState.CANCELLED && admissionOutcomeUncertain(currentPayload))", finish)
        self.assertIn("retainAdmissionRecoveryLocked", finish)
        pause = operation(COORDINATOR, "pauseJob")
        self.assertIn("finishLocked(current, JobState.PAUSED", pause)
        cancel = operation(COORDINATOR, "cancelJob")
        self.assertIn("admissionOutcomeUncertain(payload)", cancel)
        reconcile = operation(COORDINATOR, "reconcileSchedules")
        self.assertIn("admissionOutcomeUncertain(payload)", reconcile)

    def test_ownerless_ui_cancel_from_app_handoff_cannot_enter_prompt_recovery(self):
        ui = (ROOT / "android/app/src/main/assets/ui/app.js").read_text(encoding="utf-8")
        self.assertIn("native('cancelAgentJob', localJobId)", ui)
        self.assertIn("await discardLocalTracking()", ui)
        execute = operation(COORDINATOR, "execute")
        self.assertIn("if (expected != null && !expected.hasSafeOwnerTuple)", execute)
        self.assertIn("markRecovery(generation, current, \"UI handoff identity unavailable\")", execute)
        self.assertIn("if (boundPayload.pendingAction == \"cancel\" && identity == null)", execute)
        self.assertLess(
            execute.index("if (expected != null && !expected.hasSafeOwnerTuple)"),
            execute.index("val recovered = recoverUiHandoffIdentity(client, binding)"),
        )
        self.assertIn("markRecovery(generation, current, \"cancel requested before exact stream identity was recovered\")", execute)

    def test_ui_recovery_rechecks_cancel_and_owner_before_atomic_adoption(self):
        execute = operation(COORDINATOR, "execute")
        persist = operation(COORDINATOR, "persistIdentity")
        recovery = operation(COORDINATOR, "recoverUiHandoffIdentity")
        adopt = operation(COORDINATOR, "adoptUiHandoffIdentityLocked")
        self.assertIn("recoverUiHandoffIdentity(client, binding)", execute)
        self.assertIn("adoptUiHandoffIdentityLocked", execute)
        self.assertIn("persistIdentity(current, schedule, boundPayload, identity)", execute)
        self.assertIn("val latestPayload = loadPayloadLocked", persist)
        self.assertIn("pendingActionSurvivesRecovery(latestPayload)", persist)
        self.assertIn("latestPayload.runIdentity()", persist)
        self.assertIn("latestPayload.operationToken != payload.operationToken", persist)
        self.assertLess(
            persist.index("pendingActionSurvivesRecovery(latestPayload)"),
            persist.index("payloadStore?.save(schedule.payloadRef, updated)"),
        )
        self.assertIn("pendingActionSurvivesRecovery(latestPayload)", adopt)
        self.assertIn("latestPayload.runIdentity()", adopt)
        self.assertIn("latestPayload.operationToken != binding.operationToken", adopt)
        self.assertIn("session.journalExecutionGeneration", recovery)

    def test_admission_uncertain_terminal_cancel_keeps_durable_recovery_custody(self):
        finish = operation(COORDINATOR, "finishLocked")
        reconcile = operation(COORDINATOR, "reconcileSchedules")
        cancel = operation(COORDINATOR, "cancelJob")
        bind = operation(COORDINATOR, "bindUiStream")
        retain = operation(COORDINATOR, "retainAdmissionRecoveryLocked")
        self.assertIn("admissionOutcomeUncertain", finish)
        self.assertIn("next == JobState.CANCELLED", finish)
        self.assertIn("retainAdmissionRecoveryLocked", finish)
        self.assertIn("pendingAction: String = \"cancel\"", retain)
        self.assertIn("pendingAction = pendingAction", retain)
        self.assertIn("admissionPending = true", retain)
        self.assertIn("markRecoveryNeeded", retain)
        self.assertIn("enableScheduleLocked", retain)
        self.assertIn("wakeService()", retain)
        self.assertIn("admissionOutcomeUncertain(payload)", cancel)
        self.assertIn("requestLateBoundCancellationLocked", bind)
        self.assertIn("admissionOutcomeUncertain(payload)", reconcile)
        self.assertIn("requestLateBoundCancellationLocked", reconcile)
        self.assertIn("enableScheduleLocked", reconcile)
        self.assertLess(
            finish.index("retainAdmissionRecoveryLocked"),
            finish.index("ledger?.transition"),
        )

    def test_admission_uncertain_rows_reenter_exact_ui_recovery_on_reconcile(self):
        reconcile = operation(COORDINATOR, "reconcileSchedules")
        ledger = source("JobLedger")
        self.assertIn("requeueAdmissionRecovery", reconcile)
        self.assertIn("payload?.admissionPending", reconcile)
        self.assertIn("payload?.pendingAction", reconcile)
        self.assertIn("enableScheduleLocked", reconcile)
        self.assertIn("wakeService()", reconcile)
        self.assertIn("fun requeueAdmissionRecovery", ledger)
        self.assertIn("JobState.PAUSED, JobState.FAILED", ledger)
        self.assertIn("JobState.QUEUED", ledger)
        self.assertNotIn(
            "if (record.recoveryNeeded &&\n                            (payload?.admissionPending == true || payload?.pendingAction == \"cancel\")",
            reconcile,
        )
        admission = operation(ledger, "requeueAdmissionRecovery")
        self.assertNotIn("if (!current.recoveryNeeded) return current", admission)
        self.assertNotIn("AND recovery_needed = 1", admission)

    def test_ui_recovery_requires_exact_submission_token_before_adopting_journal_owner(self):
        recovery = operation(COORDINATOR, "recoverUiHandoffIdentity")
        self.assertIn("binding.operationToken", recovery)
        self.assertIn("recoveredOperationToken", recovery)
        self.assertIn("recoveredOperationToken != null", recovery)
        self.assertIn("recoveredOperationToken == binding.operationToken", recovery)
        self.assertNotIn("recoveredOperationToken == null ||", recovery)
        self.assertNotIn("binding.operationToken == null ||", recovery)
        adopt = operation(COORDINATOR, "adoptUiHandoffIdentityLocked")
        self.assertIn("latestPayload.operationToken != binding.operationToken", adopt)
        self.assertIn("pendingActionSurvivesRecovery(latestPayload)", adopt)

    def test_notification_pending_intents_fence_adversarial_job_hash_collisions(self):
        notification = source("AgentJobNotification")
        self.assertIn("pendingIntentData(\"open\", record.jobId)", notification)
        self.assertIn("pendingIntentData(\"action\", jobId, action)", notification)
        self.assertIn("Uri.encode(jobId)", notification)
        self.assertIn("Uri.encode(it)", notification)
        self.assertIn("PendingIntent.FLAG_UPDATE_CURRENT or pendingFlags()", notification)

        def java_hash(value):
            result = 0
            for char in value:
                result = (31 * result + ord(char)) & 0xFFFFFFFF
            return result - 0x100000000 if result & 0x80000000 else result

        self.assertEqual(java_hash("Aa"), java_hash("BB"))
        self.assertIn("hermes://agent-job/", notification)
        self.assertIn("namespace", notification)

        control = operation(COORDINATOR, "requestQueuedBoundActionLocked")
        settled = control[control.index("if (settled != null)"):]
        self.assertIn("settleTerminalOutcomeLocked", settled)
        self.assertIn("CancelResult.NOT_ACTIVE", control)
        self.assertNotIn("JobState.QUEUED, latest.updatedAt, JobState.RUNNING", settled)
        ledger = operation(LEDGER, "settleTerminal")
        self.assertIn("expectedUpdatedAt", ledger)
        self.assertIn("job_id = ? AND profile_id = ? AND state = ? AND updated_at = ?", ledger)

    def test_alarm_receiver_guards_nullable_intent_before_reading_extras(self):
        receiver = source("AgentJobAlarmReceiver")
        self.assertIn("val signal = intent ?: return", receiver)
        self.assertNotIn("intent.getStringExtra", receiver)
        self.assertIn("signal.getStringExtra(EXTRA_JOB_ID)", receiver)
        self.assertIn("signal.getStringExtra(EXTRA_PROFILE)", receiver)

    def test_generation_gate_covers_mutations_and_clears_pending_actions(self):
        invalidation = operation(COORDINATOR, "invalidateWorkerLocked")
        for token in ("workerGeneration += 1L", "shutdownNow()", "actions.clear()", "activeJobId = null"):
            self.assertIn(token, invalidation)
        for name in ("onRuntimeUnavailable", "tick", "finish"):
            self.assertIn("synchronized(lock)", operation(COORDINATOR, name))
        execute = operation(COORDINATOR, "execute")
        self.assertIn("val client = AgentJobClient {", execute)
        self.assertIn("snapshot\n        }", execute)
        self.assertNotIn("AgentJobClient { runtime }", execute)
        self.assertIn("workerGeneration == generation && activeJobId == record.jobId", operation(COORDINATOR, "tick"))

    def test_uncertain_admission_requires_prompt_match_and_runtime_recovery_cancels_queued_rows(self):
        execute = operation(COORDINATOR, "execute")
        self.assertIn("recoverNativeAdmissionIdentity(client, boundPayload)", execute)
        self.assertIn("Agent admission identity unavailable; refusing duplicate start", execute)
        self.assertIn("recoverUiHandoffIdentity(client, binding)", execute)
        native = operation(COORDINATOR, "recoverNativeAdmissionIdentity")
        self.assertIn("pendingUserMessage", native)
        self.assertIn("journalStreamId", native)
        self.assertIn("operationToken", native)
        self.assertIn("admission.operationToken.isNullOrBlank()", native)
        self.assertIn("recoveredOperationToken != admission.operationToken", native)
        handoff = operation(COORDINATOR, "recoverUiHandoffIdentity")
        self.assertIn("promptMatches", handoff)
        self.assertIn("session.composerDraftGoalContinuationId", handoff)
        self.assertIn("continuationMatches", handoff)
        self.assertIn("recoveredOperationToken != null", handoff)
        self.assertIn("operationMatches", handoff)

        self.assertIn("pendingGoalContinuationId", CLIENT)
        self.assertIn("composerDraftGoalContinuationId", CLIENT)
        self.assertIn("journalMirrorToken", CLIENT)
        self.assertIn("journalExecutionGeneration", CLIENT)
        self.assertIn("runtime_journal", CLIENT)
        self.assertIn('snapshot?.optJSONObject("anchor_activity_scene")?.optJSONObject("identity")', CLIENT)
        self.assertIn('journal?.nonBlank("stream_id")', CLIENT)
        self.assertIn('journal?.nonBlank("run_id")', CLIENT)
        self.assertIn("hasCompleteOwnerTuple", CLIENT)
        self.assertIn('require(expected.streamId.isNotBlank())', CLIENT)
        self.assertIn("!identity.hasSafeOwnerTuple", CLIENT)
        self.assertIn("observedMirrorToken", CLIENT)
        self.assertIn('snapshot?.nonBlank("run_id")', CLIENT)
        stream_start = CLIENT.index("fun streamStatus(sessionId: String, expected: RunIdentity)")
        stream_end = CLIENT.index("    fun cancel(", stream_start)
        stream_status = CLIENT[stream_start:stream_end]
        self.assertIn('expected.mirrorToken', stream_status)
        self.assertIn('observedMirrorToken == expected.mirrorToken', stream_status)
        self.assertIn("fun recover(", RUNTIME_LEDGER)
        recover = operation(RUNTIME_LEDGER, "recover")
        self.assertIn("JobState.QUEUED", recover)
        self.assertIn("JobState.CANCELLED", recover)

    def test_uncertain_admission_uses_exact_owner_or_pinned_idle_fallback(self):
        session = {
            "active_stream_id": "stream-1",
            "pending_user_message": "same text",
            "composer_draft": {"text": "same text", "goal_continuation_id": "goal-1"},
            "runtime_journal": {"identity": {
                "run_id": "run-1", "mirror_token": "mirror-1",
                "stream_id": "stream-1", "execution_generation": "generation-1",
            }},
        }
        pre_admission_idle = {
            "session_id": "sid-1",
            "active_stream_id": None,
            "pending_user_message": None,
            "message_count": 2,
            "visible_message_count": 2,
            "transcript_generation": 2,
            "composer_draft": {},
        }
        self.assertTrue(_admission_matches_session(session, {
            "message": "same text", "goal_continuation_id": "goal-1",
        }, pre_admission_idle))
        expected_owner = {
            "message": "same text", "goal_continuation_id": "goal-1",
            "run_id": "run-1", "mirror_token": "mirror-1",
            "stream_id": "stream-1", "execution_generation": "generation-1",
        }
        self.assertTrue(_admission_matches_session(session, expected_owner))
        self.assertFalse(_admission_matches_session(session, {
            **expected_owner, "run_id": "run-2",
        }))
        self.assertTrue(_admission_matches_session(session, {
            **expected_owner, "mirror_token": None,
        }))
        self.assertFalse(_admission_matches_session(session, {
            "message": "same text", "goal_continuation_id": "goal-1",
        }, {**pre_admission_idle, "active_stream_id": "older-stream"}))
        recovered = _recovered_owner(session, "stream-1")
        self.assertEqual(recovered["run_id"], "run-1")
        self.assertEqual(recovered["execution_generation"], "generation-1")

        pinned_session = {
            "active_stream_id": "run-pinned",
            "pending_user_message": "pinned response",
            "runtime_journal": {
                "session_id": "sid-pinned",
                "run_id": "run-pinned",
                "stream_id": "run-pinned",
            },
        }
        self.assertTrue(_admission_matches_session(pinned_session, {
            "message": "pinned response",
            "goal_continuation_id": "",
        }, {
            "session_id": "sid-pinned",
            "active_stream_id": None,
            "pending_user_message": None,
            "message_count": 0,
            "visible_message_count": 0,
            "transcript_generation": 0,
            "composer_draft": {},
        }))
        recovered_pinned = _recovered_owner(pinned_session, "run-pinned")
        self.assertEqual(recovered_pinned["stream_id"], "run-pinned")
        self.assertEqual(recovered_pinned["run_id"], "run-pinned")
        self.assertIsNone(recovered_pinned["mirror_token"])
        self.assertIsNone(recovered_pinned["execution_generation"])

    def test_agent_client_accepts_stream_only_start_response_until_status_fills_owner_tuple(self):
        start = operation(CLIENT, "start")
        self.assertIn("streamStatus(payload.sessionId, responseIdentity)", start)
        self.assertIn("status?.identity", start)
        self.assertIn("hasSafeOwnerTuple", start)
        stream_start = CLIENT.index("fun streamStatus(sessionId: String, expected: RunIdentity)")
        stream_end = CLIENT.index("    fun cancel(", stream_start)
        stream = CLIENT[stream_start:stream_end]
        self.assertIn('require(expected.streamId.isNotBlank())', stream)
        self.assertNotIn('require(expected.hasCompleteOwnerTuple)', stream)
        self.assertIn('val observedStreamId = result.nonBlank("stream_id")', stream)
        self.assertIn('if (observedStreamId != null', stream)
        self.assertIn("observedRunId != null", stream)
        self.assertIn("expected.runId != null", stream)
        self.assertIn('result.optBoolean("terminal", false)', stream)

    def test_native_admission_pending_is_cleared_for_an_explicit_resume_retry(self):
        resume = operation(COORDINATOR, "resumeJob")
        self.assertIn("admissionPending = false", resume)
        self.assertIn("pendingAction = null", resume)

    def test_terminal_bind_validates_the_payload_owner_before_short_circuiting(self):
        bind = operation(COORDINATOR, "bindUiStream")
        self.assertLess(bind.index("val schedule ="), bind.index("if (record.state in setOf"))
        self.assertLess(bind.index("val payload ="), bind.index("if (record.state in setOf"))
        self.assertIn("boundIdentity.hasSafeOwnerTuple", bind)
        self.assertIn("payload.runId", bind)
        self.assertIn("payload.mirrorToken", bind)

    def test_agent_client_identity_parser_preserves_numeric_zero(self):
        start = CLIENT.index("private fun JSONObject.nonBlank")
        end = CLIENT.index("    private fun request(", start)
        parser = CLIENT[start:end]
        self.assertIn("is String", parser)
        self.assertIn("is Number", parser)
        self.assertIn("value.toString()", parser)

    def test_lost_worker_pause_keeps_remote_action_recoverable(self):
        pause = operation(COORDINATOR, "pauseJob")
        running = pause[pause.index("if (current.state == JobState.RUNNING)"):pause.index(
            "if (current.state !in setOf(JobState.QUEUED, JobState.RUNNING))"
        )]
        self.assertIn("payloadStore!!.save", running)
        self.assertIn("pendingAction = durableAction", running)
        self.assertIn("markRecoveryNeeded", running)
        self.assertNotIn("finishLocked(current, JobState.PAUSED", running)

    def test_missing_runtime_payload_reaches_failed_state_with_reason(self):
        run = operation(SERVICE, "runRuntime")
        missing = run[run.index("if (!installer.hasPayload())"):run.index("val manifest", run.index("if (!installer.hasPayload())"))]
        self.assertNotIn("runtimeJobs.cancel()", missing)
        self.assertIn("fail(\"这个安装包没有内置 Hermes 运行时（构建时缺少 payload）\")", missing)
        failure = operation(SERVICE, "fail")
        self.assertIn("runtimeJobs.markFailed", failure)

    def test_pause_persists_remote_action_before_local_recovery(self):
        pause = operation(COORDINATOR, "pauseJob")
        self.assertIn('payload.copy(pendingAction = durableAction)', pause)
        self.assertIn('"pause requested; exact remote outcome pending"', pause)
        self.assertIn("markRecoveryNeeded", pause)

    def test_resume_clears_durable_recovery_marker(self):
        resume = operation(LEDGER, "resume")
        self.assertIn('put("recovery_needed", 0)', resume)
        transition = operation(LEDGER, "transition")
        self.assertIn("next == JobState.PAUSED || next == JobState.FAILED || next.isTerminal", transition)

    def test_resume_keeps_ui_owner_until_the_ledger_transition_is_confirmed(self):
        resume = operation(COORDINATOR, "resumeJob")
        self.assertLess(resume.index("payloadStore!!.save"), resume.index("resumeWithSchedule"))
        self.assertIn("restorePayload", resume)
        self.assertIn("if (resumed.job.state != JobState.QUEUED)", resume)

    def test_late_bind_on_failed_or_paused_handoff_keeps_owner_for_exact_cancel(self):
        bind = operation(COORDINATOR, "bindUiStream")
        self.assertIn(
            "record.state in setOf(JobState.CANCELLED, JobState.PAUSED, JobState.FAILED)",
            bind,
        )
        self.assertIn('pendingAction = if (payload.pendingAction == "pause") "pause" else "cancel"', bind)
        self.assertIn("requestLateBoundCancellationLocked", bind)
        cancel = operation(COORDINATOR, "cancelJob")
        self.assertIn("payload?.runIdentity()", cancel)
        self.assertIn("identity?.hasSafeOwnerTuple == true", cancel)
        self.assertIn("requestLateBoundCancellationLocked(current, schedule, payload, identity)", cancel)
        late_cancel = operation(COORDINATOR, "requestLateBoundCancellationLocked")
        self.assertIn("client.cancel(identity)", late_cancel)
        self.assertIn("terminalOutcome(client.streamStatus(payload.sessionId, identity))", late_cancel)
        self.assertIn("CancelResult.CONFIRMED", late_cancel)
        self.assertIn("CancelResult.NOT_ACTIVE", late_cancel)
        self.assertIn("pendingAction = \"cancel\"", late_cancel)
        self.assertIn("enableScheduleLocked", late_cancel)

    def test_service_commands_and_destroy_share_process_wide_serialization(self):
        self.assertIn("private val lifecycleCommands = Executors.newSingleThreadExecutor()", SERVICE)
        self.assertIn("candidate !in 1024..65535", SERVICE)
        start = SERVICE[SERVICE.index("override fun onStartCommand"):SERVICE.index("private val notifier:")]
        self.assertIn("lifecycleCommands.execute", start)
        self.assertIn("if (generation != lifecycleGeneration) return@execute", start)
        self.assertIn("if (stopping) stopRuntime()", start)
        destroy = start[start.index("override fun onDestroy"):]
        self.assertLess(destroy.index("lifecycleCommands.execute"), destroy.index("stopRuntime()"))
        self.assertLess(destroy.index("isCurrentProcessGeneration()"), destroy.index("onServiceDestroyed()"))
        create = SERVICE[SERVICE.index("override fun onCreate"):SERVICE.index("private fun launch")]
        self.assertLess(create.index("previous.stopRuntime()"), create.index("ACTIVE_PROCESS_LIFECYCLE = serviceGeneration"))
        stop = operation(SERVICE, "stopRuntime")
        self.assertIn("worker?.join()", stop)
        self.assertNotIn("join(5000)", stop)
        self.assertLess(stop.index("worker?.join()"), stop.index("ProcUtil.sweep"))
        self.assertIn("finishStop(startId, generation)", operation(SERVICE, "requestTeardown"))

    def test_passive_job_wake_cannot_supersede_an_explicit_stop_or_restart(self):
        start = SERVICE[SERVICE.index("override fun onStartCommand"):SERVICE.index("override fun onDestroy")]
        self.assertIn("val runtimeCommand = action == ACTION_START || action == ACTION_STOP || action == ACTION_RESTART", start)
        self.assertIn("if (runtimeCommand) lifecycleGeneration += 1L", start)
        self.assertIn("if (!runtimeCommand && stopping)", start)
        self.assertLess(start.index("if (!runtimeCommand && stopping)"), start.index("if (stopping) stopRuntime()"))
        self.assertIn("latestStartId = startId", start)
        finish = operation(SERVICE, "finishStop")
        self.assertIn("generation == lifecycleGeneration", finish)
        self.assertIn("!teardownInProgress", finish)
        self.assertIn("worker?.isAlive != true", finish)
        self.assertIn("stopSelfResult(maxOf(startId, latestStartId))", finish)

    def test_process_teardown_cancels_persisted_runtime_rows_even_without_a_current_job(self):
        cancel = operation(RUNTIME_LEDGER, "cancelOutstanding")
        self.assertIn("ledger.recoveryJobs(PROFILE)", cancel)
        self.assertIn("if (record.state.isTerminal) continue", cancel)
        self.assertIn("expectedUpdatedAt = record.updatedAt", cancel)
        self.assertIn("next = JobState.CANCELLED", cancel)
        self.assertNotIn("current ?: return", cancel)
        stop = operation(SERVICE, "stopRuntime")
        self.assertLess(stop.index("ProcUtil.sweep"), stop.index("runtimeJobs.cancelOutstanding()"))
        self.assertIn("runCatching { runtimeJobs.cancelOutstanding()", stop)

    def test_activity_recovery_entry_point_exists_and_skips_live_service_ownership(self):
        self.assertIn("HermesService.recoverPersistedRuntimeJobs(this, autoStart)", ACTIVITY)
        signature = "fun recoverPersistedRuntimeJobs(context: Context, autoStart: Boolean)"
        self.assertIn(signature, SERVICE)
        recovery = SERVICE[SERVICE.index(signature):]
        self.assertIn("lifecycleCommands.execute", recovery)
        owner = recovery[:recovery.index("ProcUtil.sweep")]
        self.assertIn("val owner = activeService", owner)
        self.assertLess(owner.index("if (owner != null)"), owner.index("return@execute"))
        self.assertNotRegex(owner, r"RuntimeJobLedger|jobs\.recover\(|restoreAfterProcessStart")
        self.assertLess(recovery.index("ProcUtil.sweep"), recovery.index("jobs.recover()"))
        self.assertIn("jobs.latest()", recovery)
        self.assertIn("runtimeJobState = record?.state?.value", recovery)
        self.assertIn("activeService = null", SERVICE)

    def test_manual_start_takes_over_a_crash_delay_instead_of_dropping_start(self):
        start = SERVICE[SERVICE.index("override fun onStartCommand"):SERVICE.index("override fun onDestroy")]
        self.assertIn("action == ACTION_START && restartPending", start)
        self.assertIn("restartPending = true", SERVICE)
        self.assertLess(SERVICE.index("restartPending = true"), SERVICE.index("val failedGeneration = lifecycleGeneration"))
        launch = operation(SERVICE, "launch")
        self.assertIn("restartPending = false", launch)
        stop = operation(SERVICE, "stopRuntime")
        self.assertLess(stop.index("worker?.join()"), stop.index("restartPending = false"))

    def test_runtime_admission_failure_cleans_the_child_without_relying_on_the_ledger(self):
        run = operation(SERVICE, "runRuntime")
        self.assertIn('runtimeJobs.markRunning() ?: error("runtime ledger admission failed")', run)
        self.assertLess(run.index('runtimeJobs.markRunning() ?: error'), run.index('phase = HermesRuntime.Phase.RUNNING'))
        failure = operation(SERVICE, "fail")
        self.assertIn("runCatching { terminateRuntimeProcess() }", failure)
        self.assertIn("runCatching { ProcUtil.sweep", failure)
        self.assertIn("runCatching { runtimeJobs.markFailed", failure)
        self.assertLess(failure.index("terminateRuntimeProcess()"), failure.index("runtimeJobs.markFailed"))
        self.assertLess(failure.index("runtimeJobs.markFailed"), failure.index("phase = HermesRuntime.Phase.ERROR"))

    def test_malformed_payload_fails_and_disables_instead_of_remains_due(self):
        failure = operation(COORDINATOR, "failMalformedLocked")
        self.assertIn("JobState.FAILED", failure)
        self.assertIn("payloadStore?.delete(record.jobId)", failure)
        self.assertIn("disableScheduleLocked", operation(COORDINATOR, "finishLocked"))
        self.assertIn('AgentJobMode.fromValue(json.getString("mode"))', PAYLOAD)
        self.assertIn('?: error("unknown Agent job mode:', PAYLOAD)
        self.assertIn("schedule.payloadRef != record.jobId", operation(COORDINATOR, "loadPayloadLocked"))

    def test_last_actual_heartbeat_survives_non_running_recovery(self):
        transition = operation(LEDGER, "transition")
        branch = transition[transition.index('} else {\n                putNull("worker_id")'):]
        self.assertIn('putNullableLong("heartbeat_at", current.heartbeatAt)', branch)
        self.assertNotIn('put("heartbeat_at", effectiveNow)', branch)
        for name in ("resume", "markStale"):
            value = operation(LEDGER, name)
            self.assertNotIn('put("heartbeat_at", effectiveNow)', value)
            self.assertRegex(value, r'putNullableLong\("heartbeat_at", (?:current|job)\.heartbeatAt\)')

    def test_alarm_creation_and_cancellation_share_full_identity(self):
        identity = operation(COORDINATOR, "alarmIntent")
        self.assertIn('setData(Uri.parse("hermes://agent-job/${Uri.encode(profileId)}/${Uri.encode(jobId)}"))', identity)
        self.assertIn("alarmIntent(context, schedule.jobId, schedule.profileId)", operation(COORDINATOR, "scheduleAlarm"))
        self.assertIn("alarmIntent(context, jobId, profileId)", operation(COORDINATOR, "cancelAlarm"))
        self.assertNotIn("% 100_000", COORDINATOR)

    def test_privileged_bridge_and_metadata_need_shell_authority(self):
        self.assertIn("WebViewCompat.addWebMessageListener", ACTIVITY)
        self.assertIn("WebViewCompat.removeWebMessageListener", ACTIVITY)
        self.assertIn("if (!isMainFrame || sourceOrigin.toString()", ACTIVITY)
        self.assertIn('if (id.isBlank() || nonce != bridgeNonce) return', ACTIVITY)
        self.assertIn("AssetServer.handle(this@MainActivity, request.url, loadedShellPort, request.requestHeaders)", ACTIVITY)
        self.assertIn("if (!request.isForMainFrame && isShellOrigin(url)) return true", ACTIVITY)
        self.assertIn("if (request.isForMainFrame && !isTrustedShellUrl(url.toString()))", ACTIVITY)
        self.assertIn('if (!shellReferer(requestHeaders)) return forbidden()', ASSETS)
        self.assertIn('if (profile != AgentJobCoordinator.AGENT_PROFILE) forbidden()', ASSETS)
        self.assertIn("frame-ancestors 'none'", ASSETS)
        self.assertIn('"Referrer-Policy" to "same-origin"', ASSETS)
        self.assertIn('"Content-Security-Policy"', ASSETS)
        self.assertNotIn('addJavascriptInterface', ACTIVITY)
        ui = (ROOT / "android/app/src/main/assets/ui/app.js").read_text(encoding="utf-8")
        self.assertNotIn("/api/ws?token=", ui)
        self.assertIn("new URLSearchParams(location.search).get('bridge')", ui)
        self.assertIn("ws://hermes.localhost:' + status.port + '/api/ws", ui)
        self.assertIn("X-Hermes-Session-Token", ui)
        origin_match = re.search(r'val origin = "http://\$\{AssetServer\.SHELL_HOST\}:\$\{AssetServer\.SHELL_PORT\}/"', ACTIVITY)
        prefix_match = re.search(r'const val PREFIX = "([^\"]+)"', ASSETS)
        assert origin_match is not None and prefix_match is not None
        shell = "http://hermes.localhost:19123" + prefix_match.group(1) + "?bridge=test"
        self.assertEqual(urlsplit(shell).path, "/__android/")


class Issue10SQLiteTransactionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys = ON")
        for table in ("jobs", "job_schedules"):
            pattern = r"CREATE TABLE (?:IF NOT EXISTS )?" + table + r"\s*\([\s\S]*?\n\s*\)"
            match = re.search(pattern, LEDGER)
            self.assertIsNotNone(match, f"missing canonical DDL: {table}")
            assert match is not None
            self.db.execute(match.group(0))

    def insert_job(self, job_id):
        self.db.execute("INSERT INTO jobs(job_id, profile_id, state, created_at, updated_at) VALUES(?, 'default', 'queued', 1, 1)", (job_id,))

    def insert_late_bound_job(self, job_id, state, updated_at=10):
        self.db.execute(
            "INSERT INTO jobs(job_id, profile_id, state, created_at, updated_at, session_id) "
            "VALUES(?, 'default', ?, 1, ?, 'sid-1')",
            (job_id, state, updated_at),
        )

    def test_late_cancel_transition_uses_the_real_paused_failed_revision(self):
        transition = operation(LEDGER, "transition")
        predicate = re.search(
            r'"(job_id = \? AND profile_id = \? AND state = \? AND updated_at = \?)"',
            transition,
        )
        self.assertIsNotNone(predicate)
        assert predicate is not None
        for state in ("paused", "failed"):
            with self.subTest(state=state):
                job_id = "late-" + state
                self.insert_late_bound_job(job_id, state)
                with self.db:
                    changed = self.db.execute(
                        "UPDATE jobs SET state=?, updated_at=?, finished_at=?, worker_id=NULL, "
                        "last_error=NULL, recovery_needed=0 WHERE " + predicate.group(1),
                        ("cancelled", 20, 20, job_id, "default", state, 10),
                    ).rowcount
                self.assertEqual(changed, 1)
                self.assertEqual(
                    self.db.execute(
                        "SELECT state, updated_at, recovery_needed FROM jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone(),
                    ("cancelled", 20, 0),
                )

    def test_completed_journal_settlement_preserves_retry_count_and_rejects_stale_revision(self):
        settle = operation(LEDGER, "settleTerminal")
        predicate = re.search(
            r'"(job_id = \? AND profile_id = \? AND state = \? AND updated_at = \?)"',
            settle,
        )
        self.assertIsNotNone(predicate)
        assert predicate is not None
        for state in ("queued", "paused", "failed"):
            with self.subTest(state=state):
                job_id = "journal-complete-" + state
                self.insert_late_bound_job(job_id, state)
                with self.db:
                    changed = self.db.execute(
                        "UPDATE jobs SET state='succeeded', started_at=20, updated_at=20, "
                        "finished_at=20, worker_id=NULL, recovery_needed=0 WHERE " + predicate.group(1),
                        (job_id, "default", state, 10),
                    ).rowcount
                self.assertEqual(changed, 1)
                self.assertEqual(
                    self.db.execute(
                        "SELECT state, retry_count, started_at, finished_at, recovery_needed FROM jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone(),
                    ("succeeded", 0, 20, 20, 0),
                )
                with self.db:
                    stale = self.db.execute(
                        "UPDATE jobs SET state='cancelled', updated_at=30 WHERE " + predicate.group(1),
                        (job_id, "default", state, 10),
                    ).rowcount
                self.assertEqual(stale, 0)

    def test_late_cancel_uncertainty_marks_the_actual_state_not_cancelled(self):
        recovery = operation(LEDGER, "markRecoveryNeeded")
        predicate = re.search(
            r'"(profile_id = \? AND job_id = \? AND state = \? AND updated_at = \?)"',
            recovery,
        )
        self.assertIsNotNone(predicate)
        assert predicate is not None
        for state in ("paused", "failed"):
            with self.subTest(state=state):
                job_id = "uncertain-" + state
                self.insert_late_bound_job(job_id, state)
                with self.db:
                    changed = self.db.execute(
                        "UPDATE jobs SET updated_at=?, last_error=?, recovery_needed=1, worker_id=NULL "
                        "WHERE " + predicate.group(1),
                        (20, "late bind cancellation delivery uncertain; journal recovery required",
                         "default", job_id, state, 10),
                    ).rowcount
                self.assertEqual(changed, 1)
                self.assertEqual(
                    self.db.execute(
                        "SELECT state, updated_at, recovery_needed FROM jobs WHERE job_id=?",
                        (job_id,),
                    ).fetchone(),
                    (state, 20, 1),
                )
                self.assertEqual(
                    self.db.execute(
                        "UPDATE jobs SET recovery_needed=1 WHERE " + predicate.group(1),
                        ("default", job_id, "cancelled", 10),
                    ).rowcount,
                    0,
                )

    def test_cancelled_recovery_marker_cannot_resurrect_the_terminal_row(self):
        requeue = operation(LEDGER, "requeueRecovery")
        guard = requeue.index("if (current.state.isTerminal) return current")
        mutation = requeue.index('put("state", nextState.value)')
        self.assertLess(guard, mutation)

        job_id = "cancelled-recovery"
        self.insert_late_bound_job(job_id, "cancelled")
        with self.db:
            self.db.execute(
                "UPDATE jobs SET recovery_needed=1 WHERE job_id=? AND state=? AND updated_at=?",
                (job_id, "cancelled", 10),
            )
        state, recovery_needed = self.db.execute(
            "SELECT state, recovery_needed FROM jobs WHERE job_id=?",
            (job_id,),
        ).fetchone()
        # This is the source-level requeueRecovery contract: terminal rows are
        # returned unchanged, so cleanup can retry without creating work.
        if state in {"succeeded", "cancelled"}:
            recovered_state = state
        else:
            recovered_state = "queued"
        self.assertEqual(recovered_state, "cancelled")
        self.assertEqual(recovery_needed, 1)

    def test_schedule_insert_fault_rolls_back_job_in_the_shared_schema(self):
        self.db.execute("CREATE TRIGGER fail_schedule BEFORE INSERT ON job_schedules BEGIN SELECT RAISE(ABORT, 'injected schedule failure'); END")
        self.db.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected schedule failure"):
            with self.db:
                self.insert_job("created")
                self.db.execute("INSERT INTO job_schedules VALUES('schedule', 'default', 'created', 'created', 10, NULL, 1, 1, 1)")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_periodic_cas_failure_rolls_back_successor_without_advancing_schedule(self):
        self.insert_job("finished")
        self.db.execute("UPDATE jobs SET state='succeeded', finished_at=2 WHERE job_id='finished'")
        self.db.execute("INSERT INTO job_schedules VALUES('schedule', 'default', 'finished', 'finished', 10, 60000, 1, 1, 2)")
        self.db.commit()
        advance = operation(LEDGER, "advanceScheduleWithJob")
        predicate = re.search(r'"(schedule_id = \? AND profile_id = \? AND job_id = \? AND updated_at = \?)"', advance)
        self.assertIsNotNone(predicate)
        assert predicate is not None
        with self.assertRaisesRegex(RuntimeError, "CAS miss"):
            with self.db:
                self.insert_job("successor")
                changed = self.db.execute("UPDATE job_schedules SET job_id=?, payload_ref=?, updated_at=3 WHERE " + predicate.group(1),
                    ("successor", "successor", "schedule", "default", "finished", "stale-revision")).rowcount
                if changed != 1:
                    raise RuntimeError("CAS miss")
        self.assertIsNone(self.db.execute("SELECT job_id FROM jobs WHERE job_id='successor'").fetchone())
        self.assertEqual(self.db.execute("SELECT job_id, payload_ref FROM job_schedules").fetchone(), ("finished", "finished"))
        # Positive control with the exact same production predicate and schema.
        with self.db:
            self.insert_job("successor")
            self.assertEqual(self.db.execute("UPDATE job_schedules SET job_id=?, payload_ref=?, updated_at=3 WHERE " + predicate.group(1),
                ("successor", "successor", "schedule", "default", "finished", 2)).rowcount, 1)
        self.assertEqual(self.db.execute("SELECT job_id, payload_ref FROM job_schedules").fetchone(), ("successor", "successor"))


if __name__ == "__main__":
    unittest.main()
