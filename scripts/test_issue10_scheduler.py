"""Static contract tests for Issue #10 durable Agent jobs.

Android/Kotlin execution is validated by the Actions build; these checks keep the
cross-component scheduler, ledger, notification, and UI seams explicit locally.
"""
from __future__ import annotations

import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
LEDGER = (JAVA / "JobLedger.kt").read_text(encoding="utf-8")
SERVICE = (JAVA / "HermesService.kt").read_text(encoding="utf-8")
RUNTIME = (JAVA / "HermesRuntime.kt").read_text(encoding="utf-8")
APP = (JAVA / "HermesApp.kt").read_text(encoding="utf-8")
MANIFEST = (ROOT / "android/app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
ASSET_SERVER = (JAVA / "AssetServer.kt").read_text(encoding="utf-8")
ACTIVITY = (JAVA / "MainActivity.kt").read_text(encoding="utf-8")
COORDINATOR = (JAVA / "AgentJobCoordinator.kt").read_text(encoding="utf-8")
INDEX = (ROOT / "android/app/src/main/assets/ui/index.html").read_text(encoding="utf-8")
UI = (ROOT / "android/app/src/main/assets/ui/app.js").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github/workflows/build-apk.yml").read_text(encoding="utf-8")


class Issue10SchedulerContractTests(unittest.TestCase):
    def test_ledger_persists_worker_heartbeat_and_schedule_metadata(self):
        self.assertIn("private const val DATABASE_VERSION = 4", LEDGER)
        self.assertIn("worker_id TEXT", LEDGER)
        self.assertIn("heartbeat_at INTEGER", LEDGER)
        self.assertIn("recovery_needed INTEGER", LEDGER)
        self.assertIn("fun markRecoveryNeeded(", LEDGER)
        self.assertIn("fun requeueRecovery(", LEDGER)
        self.assertIn("current.retryCount >= MAX_RETRIES", LEDGER)
        self.assertIn("nextState = if (exhausted) JobState.FAILED else JobState.QUEUED", LEDGER)
        self.assertIn('"updated_at DESC, created_at DESC, job_id DESC"', LEDGER)
        self.assertIn('"profile_id = ? AND state = ?"', LEDGER)
        self.assertIn("CREATE TABLE IF NOT EXISTS job_schedules", LEDGER)
        self.assertIn("fun heartbeat(", LEDGER)
        self.assertIn("fun dueSchedules(", LEDGER)
        self.assertIn("fun advanceSchedule(", LEDGER)
        self.assertIn("fun scheduleForJob(", LEDGER)
        self.assertIn("fun createWithSchedule(", LEDGER)
        self.assertIn("fun advanceScheduleWithJob(", LEDGER)
        self.assertIn('putNullableLong("heartbeat_at", current.heartbeatAt)', LEDGER)

    def test_scheduler_components_are_real_and_service_owned(self):
        for name in (
            "AgentJobCoordinator.kt",
            "AgentJobClient.kt",
            "AgentJobPayloadStore.kt",
            "AgentJobNotification.kt",
            "AgentJobAlarmReceiver.kt",
            "AgentJobBootReceiver.kt",
        ):
            self.assertTrue((JAVA / name).is_file(), name)
        coordinator = (JAVA / "AgentJobCoordinator.kt").read_text(encoding="utf-8") if (JAVA / "AgentJobCoordinator.kt").is_file() else ""
        client = (JAVA / "AgentJobClient.kt").read_text(encoding="utf-8") if (JAVA / "AgentJobClient.kt").is_file() else ""
        payload = (JAVA / "AgentJobPayloadStore.kt").read_text(encoding="utf-8") if (JAVA / "AgentJobPayloadStore.kt").is_file() else ""
        self.assertIn("object AgentJobCoordinator", coordinator)
        self.assertIn("workerId", coordinator)
        self.assertIn("jobLedger.heartbeat", coordinator)
        self.assertIn("JobState.SUCCEEDED", coordinator)
        self.assertIn("JobState.PAUSED", coordinator)
        self.assertIn("JobState.CANCELLED", coordinator)
        self.assertIn("bindUiStream", coordinator)
        self.assertIn("reconcileUiJob", coordinator)
        self.assertIn("UUID.nameUUIDFromBytes(\"ui:$it\"", coordinator)
        self.assertIn("reconcileSchedules", coordinator)
        self.assertIn("workerGeneration", coordinator)
        self.assertIn("isGenerationActive", coordinator)
        self.assertIn("payloadStore?.delete", coordinator)
        self.assertIn("payloadStore!!.delete", coordinator)
        self.assertIn("streamId", coordinator)
        self.assertIn("client.streamStatus(binding.sessionId, expected)", coordinator)
        self.assertIn("status.active || status.terminal", coordinator)
        self.assertIn("if (record.state == JobState.RUNNING)", coordinator)
        self.assertIn("if (record.state.isTerminal)", coordinator)
        self.assertIn("data class RunIdentity", client)
        self.assertIn('observedRunId = journal?.nonBlank("run_id")', client)
        self.assertIn('observedMirrorToken = journal?.nonBlank("mirror_token")', client)
        self.assertIn("Agent journal run identity changed", client)
        self.assertIn("CancelResult", client)
        self.assertIn("goalContinuationId", payload)
        self.assertIn("pendingAction", payload)
        self.assertIn("Terminal rows intentionally outlive their payload", coordinator)
        self.assertIn("return@synchronized jobId", coordinator)
        self.assertIn("storage payload missing or malformed", coordinator)
        self.assertIn("fun delete(", payload)
        self.assertIn("/api/chat/start", client)
        self.assertIn("/api/session?session_id=", client)
        self.assertIn("/api/chat/cancel?stream_id=", client)
        self.assertIn("X-Hermes-CSRF-Token", client)

    def test_periodic_schedule_reuse_validates_the_existing_successor(self):
        self.assertIn("check(it.state == JobState.QUEUED)", LEDGER)
        self.assertIn("check(it.sessionId == sessionId && it.notificationId == notificationId)", LEDGER)

    def test_runtime_and_agent_jobs_are_separate(self):
        self.assertIn('private const val RUNTIME_PROFILE = "android-runtime"', SERVICE)
        self.assertIn('const val AGENT_PROFILE = "default"', (JAVA / "AgentJobCoordinator.kt").read_text(encoding="utf-8"))
        self.assertIn("runtimeJobId", RUNTIME)
        self.assertIn("runtimeJobState", RUNTIME)
        self.assertIn("agentJobs", RUNTIME)
        self.assertIn("appVisible", RUNTIME)
        self.assertIn("hermesAgentJob", UI)
        self.assertIn("AgentJobCoordinator.onRuntimeReady", SERVICE)
        self.assertIn("AgentJobCoordinator.onRuntimeUnavailable", SERVICE)
        self.assertIn("AgentJobCoordinator.onServiceDestroyed", SERVICE)
        self.assertIn("teardownInProgress", SERVICE)
        self.assertIn("lifecycleGeneration", SERVICE)
        self.assertIn("requestTeardown", SERVICE)
        self.assertIn("lifecycleCommands.execute", SERVICE)
        self.assertIn("if (generation != lifecycleGeneration) return@execute", SERVICE)
        self.assertIn("if (stopping) stopRuntime()", SERVICE)
        self.assertIn("stopSelfResult", SERVICE)
        self.assertIn("isCurrentProcessGeneration", SERVICE)

    def test_foreground_service_and_process_recovery_hooks_exist(self):
        self.assertIn("ACTION_RUN_JOBS", SERVICE)
        self.assertIn("ACTION_RESUME_JOB", SERVICE)
        self.assertIn("ACTION_PAUSE_JOB", SERVICE)
        self.assertIn("ACTION_CANCEL_JOB", SERVICE)
        self.assertIn("startForeground", SERVICE)
        self.assertIn("AgentJobCoordinator.recoverAfterProcessDeath", SERVICE)
        self.assertIn("RECEIVE_BOOT_COMPLETED", MANIFEST)
        self.assertIn("AgentJobBootReceiver", MANIFEST)
        self.assertIn("AgentJobAlarmReceiver", MANIFEST)
        boot = (JAVA / "AgentJobBootReceiver.kt").read_text(encoding="utf-8")
        self.assertIn("ACTION_BOOT_COMPLETED", boot)
        self.assertIn("ACTION_MY_PACKAGE_REPLACED", boot)

    def test_task_notifications_and_diagnostics_are_exposed(self):
        notification = (JAVA / "AgentJobNotification.kt").read_text(encoding="utf-8") if (JAVA / "AgentJobNotification.kt").is_file() else ""
        self.assertIn("ACTION_RESUME_JOB", notification)
        self.assertIn("ACTION_PAUSE_JOB", notification)
        self.assertIn("ACTION_CANCEL_JOB", notification)
        self.assertIn("notificationId", notification)
        self.assertIn("areNotificationsEnabled", notification)
        self.assertIn("batteryOptimized", notification)
        self.assertIn('"jobs.json"', ASSET_SERVER)
        self.assertIn("jobDiagnosticsJson", ASSET_SERVER)
        self.assertIn('const val SHELL_HOST = "hermes.localhost"', ASSET_SERVER)
        self.assertIn('const val SHELL_PORT = 19123', ASSET_SERVER)
        self.assertIn("shellReferer(requestHeaders)", ASSET_SERVER)
        self.assertIn("agentJobs", INDEX)
        self.assertIn("jobs.json", UI)
        self.assertIn("resumeAgentJob", ACTIVITY)
        self.assertIn("cancelAgentJob", ACTIVITY)
        self.assertIn("EXTRA_JOB_ID", ACTIVITY)
        self.assertIn("requestNotificationPermission", ACTIVITY)
        self.assertIn("if (record.state == JobState.RUNNING) return@synchronized true", COORDINATOR)
        self.assertIn("WebViewCompat.addWebMessageListener", ACTIVITY)
        self.assertNotIn("addJavascriptInterface", ACTIVITY)
        self.assertIn("AssetServer.handle", ACTIVITY)
        self.assertIn("bindAgentJob", ACTIVITY)
        self.assertIn("bridgeNonce", ACTIVITY)
        self.assertIn("bridgeAuthorized(nonce", ACTIVITY)
        self.assertIn("AssetServer.SHELL_HOST}:$port", ACTIVITY)
        self.assertIn('"http://${AssetServer.SHELL_HOST}:${AssetServer.SHELL_PORT}/"', ACTIVITY)
        self.assertIn('"Referrer-Policy" to "same-origin"', ASSET_SERVER)
        self.assertIn("frame-ancestors 'none'", ASSET_SERVER)
        self.assertIn("stream_id", UI)
        self.assertIn("new URLSearchParams(location.search).get('bridge')", UI)
        self.assertIn("http://hermes.localhost:' + status.port", UI)
        self.assertIn("assets.open(\"ui/console-i18n.js\")", ACTIVITY)
        self.assertIn("window.installConsoleI18n", ACTIVITY)
        self.assertIn("hermes-dashboard-set-locale", ACTIVITY)
        self.assertNotIn('<script src="console-i18n.js"></script>', INDEX)
        self.assertIn("本次不接管其他任务", UI)
        self.assertIn("setData(Uri.parse", COORDINATOR)
        self.assertNotIn("% 100_000", COORDINATOR)
        self.assertLess(UI.index("activateAgentJob"), UI.index("gw.request('prompt.submit'"))

    def test_ci_runs_issue10_static_contract(self):
        self.assertIn("Issue #10 scheduler contract regressions", WORKFLOW)
        self.assertIn("scripts/test_issue10_scheduler.py", WORKFLOW)
        self.assertIn("scripts/test_issue10_recovery.py", WORKFLOW)
        self.assertIn("scripts/test_issue10_handoff.js", WORKFLOW)
        self.assertIn("scripts/test_issue10_native_controls.js", WORKFLOW)


if __name__ == "__main__":
    unittest.main()
