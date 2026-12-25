"""Source contracts for the pre-admission chat route, not launch-time evidence."""
from pathlib import Path
import unittest


JAVA = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid"


def source(name):
    return (JAVA / name).read_text(encoding="utf-8")


class StartupFeedbackTest(unittest.TestCase):
    def test_auto_start_and_recovery_use_one_decision_without_a_transient_stop(self):
        activity = source("MainActivity.kt").split("override fun onCreate(", 1)[1].split("\n    }", 1)[0]
        self.assertIn("val autoStart = Prefs.autoStart(this) HermesService.recoverPersistedRuntimeJobs(this, autoStart) "
                      "if (autoStart) { HermesService.send(this, HermesService.ACTION_START)", " ".join(activity.split()))
        service = source("HermesService.kt")
        recovery = service.split("fun recoverPersistedRuntimeJobs(", 1)[1].split("fun send(", 1)[0]
        self.assertIn("HermesRuntime.update { it.afterRuntimeRecovery(autoStart, record) }", recovery)
        self.assertNotIn("Phase.STOPPED", recovery)
        projection = service.split("fun HermesRuntime.Snapshot.afterRuntimeRecovery(", 1)[1].split("\n}", 1)[0]
        self.assertIn("if (phase != HermesRuntime.Phase.IDLE) return this", projection)
        self.assertIn("return recovered.resolveIdleRuntime(launchPending = autoStart)", projection)
        idle = service.split("fun HermesRuntime.Snapshot.resolveIdleRuntime(", 1)[1].split("\n}", 1)[0]
        self.assertIn("if (phase != HermesRuntime.Phase.IDLE || launchPending) return this", idle)
        self.assertIn("phase = HermesRuntime.Phase.STOPPED", idle)
        self.assertNotIn("Phase.RUNNING", idle)
        self.assertNotIn("Phase.RUNNING", projection)

    def test_notification_only_service_resolves_idle_without_recovering_or_launching(self):
        service = source("HermesService.kt")
        commands = service.split("override fun onStartCommand(", 1)[1].split("private fun deferJobControl", 1)[0]
        no_launch = ("if ((action == ACTION_PAUSE_JOB || action == ACTION_CANCEL_JOB) "
                     "&& HermesRuntime.snapshot.phase != HermesRuntime.Phase.RUNNING) return@execute")
        ordered = " ".join(commands.split())
        self.assertLess(ordered.index("AgentJobCoordinator.cancelJob(it)"), ordered.index(no_launch))
        self.assertLess(ordered.index("AgentJobCoordinator.pauseJob(it)"), ordered.index(no_launch))
        self.assertLess(ordered.index(no_launch), ordered.index("launch()"))
        recovery = service.split("fun recoverPersistedRuntimeJobs(", 1)[1].split("fun send(", 1)[0]
        active = recovery.split("ProcUtil.sweep", 1)[0]
        self.assertIn("val owner = activeService", active)
        self.assertIn("if (owner != null)", active)
        self.assertIn("HermesRuntime.update", active)
        self.assertIn("owner.isWorkerActive()", active)
        self.assertIn("owner.initialLaunch.resolve(", active)
        self.assertIn("workerAlive = owner.worker?.isAlive == true", active)
        self.assertLess(active.index("lifecycleCommands.execute"), active.index("val owner = activeService"))
        self.assertLess(active.index("owner.initialLaunch.resolve("), active.index("return@execute"))
        self.assertNotRegex(active, r"launch\(\)|RuntimeJobLedger|jobs\.recover|AgentJobCoordinator|ACTION_START")

    def test_pending_launch_is_recorded_before_dispatch_and_controls_cannot_clear_it(self):
        service = source("HermesService.kt")
        commands = service.split("override fun onStartCommand(", 1)[1].split("lifecycleCommands.execute", 1)[0]
        self.assertIn("initialLaunch.record(action, jobId)", commands)
        self.assertIn("private val initialLaunch = InitialRuntimeLaunch()", service.split("companion object {", 1)[0])
        tracker = service.split("internal class InitialRuntimeLaunch {", 1)[1].split("\n}", 1)[0]
        self.assertIn("@Volatile private var requested = false", tracker)
        record = tracker.split("fun record(", 1)[1].split("fun resolve(", 1)[0]
        self.assertNotRegex(record, "ACTION_CANCEL_JOB|ACTION_PAUSE_JOB|ACTION_STOP|requested = false")
        for action in ("ACTION_START", "ACTION_RESTART", "ACTION_RUN_JOBS", "ACTION_RESUME_JOB"):
            self.assertIn(action, record)
        self.assertIn("!jobId.isNullOrBlank()", record)
        self.assertIn("resolveIdleRuntime(launchPending = autoStart || workerAlive || requested)", tracker)

    def test_only_a_live_worker_can_leave_a_previous_stop_or_failure_for_preparation(self):
        run = source("HermesService.kt").split("private fun runRuntime()", 1)[1].split("runtimeJobs.begin()", 1)[0]
        self.assertIn("HermesRuntime.update { if (isWorkerActive()) it.forRuntimeLaunch() else it }", run)
        launch = source("HermesService.kt").split("fun HermesRuntime.Snapshot.forRuntimeLaunch()", 1)[1].split("\n}", 1)[0]
        self.assertIn("if (phase != HermesRuntime.Phase.STOPPED && phase != HermesRuntime.Phase.ERROR) return this", launch)
        self.assertIn("phase = HermesRuntime.Phase.STARTING", launch)
        self.assertIn("exitCode = null", launch)

    def test_generic_failure_guidance_needs_no_notification_or_raw_diagnostics(self):
        status = source("NativeChatConnection.kt").split("HermesRuntime.Phase.ERROR -> ChatStartupStatus(", 1)[1].split("\n}", 1)[0]
        self.assertNotIn("notification", status.lower())
        generic = status.rsplit("else ->", 1)[1]
        self.assertIn("Android Settings", generic)
        self.assertIn("Hermes and Android versions", generic)
        self.assertIn("Do not clear app data", generic)
        self.assertNotRegex(status, r"\$\{?message|->\s*message\b|\b(?:token|webCookie|payloadId|runtimeJobId)\b")

    def test_startup_errors_do_not_assume_reopening_requests_a_launch(self):
        status = source("NativeChatConnection.kt").split("HermesRuntime.Phase.ERROR -> ChatStartupStatus(", 1)[1].split("\n}", 1)[0]
        self.assertNotRegex(status, r"(?i)\b(?:recents|reopen|relaunch|restart|retry|try again)\b")
        self.assertNotRegex(status, r"HermesService|ACTION_(?:RE)?START|Prefs\.")
        storage = status.split('"ENOSPC" in message ->', 1)[1].split("message.startsWith", 1)[0]
        self.assertIn("not enough storage", storage)
        self.assertIn("outside Hermes", storage)
        self.assertIn("Do not clear app data", storage)

    def test_unadmitted_chat_has_an_accessible_fallback_not_an_editor(self):
        host = source("ui/chat/HermesChatHost.kt")
        connected = host.split("fun HermesConnectedChatHost(", 1)[1]
        self.assertIn("connectionHost.attach { holder = it }", connected)
        admitted, fallback = connected.split("if (current != null) {", 1)[1].split("} else {", 1)
        self.assertIn("HermesChatHost(", admitted)
        self.assertIn("ChatStartupNotice(connectionHost.startupStatus)", fallback)
        notice = host.split("private fun ChatStartupNotice(", 1)[1].split("\n}", 1)[0]
        self.assertIn("text = status.message", notice)
        self.assertIn("?: stringResource(R.string.startup_checking_runtime)", notice)
        self.assertIn("liveRegion = LiveRegionMode.Polite", notice)
        self.assertIn("status.installPercent?.let", notice)
        self.assertNotIn("liveRegion", notice.split("status.installPercent?.let", 1)[1])
        self.assertNotRegex(notice, r"HermesChatHost\(|BasicTextField|ConnectionStatus|HermesRuntime")
        # A null default means the composable resolves the localized default prompt;
        # the host must not carry a hard-coded English default message that masks it.
        declaration = host.split("data class ChatStartupStatus(", 1)[1].split(")", 1)[0]
        self.assertIn("message: String? = null", declaration)
        self.assertNotIn("Checking the local Hermes runtime", host)

    def test_progress_and_failure_are_observable_even_when_holder_stays_null(self):
        connection = source("NativeChatConnection.kt")
        self.assertIn("override var startupStatus by mutableStateOf(", connection)
        reconcile = connection.split("fun reconcile() {", 1)[1].split("\n    }", 1)[0]
        update = reconcile.index("if (identity == null) startupStatus = snapshot.chatStartupStatus()")
        self.assertLess(reconcile.index("val snapshot = runtime()"), update)
        self.assertLess(update, reconcile.index("if (active == null && identity == null) return"))
        self.assertIn("if (identity != null) open(snapshot, identity)", reconcile)
        status = connection.split("fun HermesRuntime.Snapshot.chatStartupStatus()", 1)[1].split("\n}", 1)[0]
        for phase in ("IDLE", "INSTALLING", "STARTING", "ERROR", "STOPPED", "STOPPING", "RUNNING"):
            self.assertIn(f"HermesRuntime.Phase.{phase}", status)
        self.assertNotRegex(status, r"\b(?:Ready|Connected|token|webCookie|runtimeJobId|payloadId)\b")

    def test_runtime_work_and_health_admission_stay_off_the_activity(self):
        activity = source("MainActivity.kt")
        self.assertNotRegex(activity, r"PayloadInstaller|waitHealthy\(|Thread\.sleep|\.join\(\)|AgentJobCoordinator\.initialize")
        service = source("HermesService.kt")
        create = service.split("override fun onCreate()", 1)[1].split("private fun launch()", 1)[0]
        self.assertLess(create.index("lifecycleCommands.execute"), create.index("AgentJobCoordinator.initialize(this)"))
        self.assertIn('thread(name = "hermes-runtime") { runRuntime() }', service)
        run = service.split("private fun runRuntime()", 1)[1].split("private fun publishRuntimeJob", 1)[0]
        self.assertNotIn("首次运行", run)
        order = [run.index(marker) for marker in (
            "installer.needsInstall(manifest)", "HermesRuntime.Phase.INSTALLING", "installer.install(",
            "it.copy(progress = p, message = label)", "shouldContinue = { isWorkerActive() }",
            "waitHealthy(port, proc, ready)", "runtimeJobs.markRunning()", "HermesRuntime.Phase.RUNNING",
        )]
        self.assertEqual(order, sorted(order))


if __name__ == "__main__":
    unittest.main()
