"""Source contracts for the pre-admission chat route, not launch-time evidence."""
from pathlib import Path
import unittest


JAVA = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid"


def source(name):
    return (JAVA / name).read_text(encoding="utf-8")


class StartupFeedbackTest(unittest.TestCase):
    def test_unadmitted_chat_has_an_accessible_fallback_not_an_editor(self):
        host = source("ui/chat/HermesChatHost.kt")
        connected = host.split("fun HermesConnectedChatHost(", 1)[1]
        self.assertIn("connectionHost.attach { holder = it }", connected)
        admitted, fallback = connected.split("if (current != null) {", 1)[1].split("} else {", 1)
        self.assertIn("HermesChatHost(", admitted)
        self.assertIn("ChatStartupNotice(connectionHost.startupStatus)", fallback)
        notice = host.split("private fun ChatStartupNotice(", 1)[1].split("\n}", 1)[0]
        self.assertIn("text = status.message", notice)
        self.assertIn("liveRegion = LiveRegionMode.Polite", notice)
        self.assertIn("status.installPercent?.let", notice)
        self.assertNotIn("liveRegion", notice.split("status.installPercent?.let", 1)[1])
        self.assertNotRegex(notice, r"HermesChatHost\(|BasicTextField|ConnectionStatus|HermesRuntime")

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
