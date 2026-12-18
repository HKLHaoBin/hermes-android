"""Focused source guards only. Behavioral scheduling cases live in NativeSessionOwnerTest."""
from pathlib import Path
import unittest


SRC = Path(__file__).resolve().parents[1] / "android/app/src"
PACKAGE = Path("java/io/github/hermesandroid")
OWNER = (SRC / "main" / PACKAGE / "NativeSessionOwner.kt").read_text(encoding="utf-8")
PORT = (SRC / "main" / PACKAGE / "ui/HermesFeaturePort.kt").read_text(encoding="utf-8")
FIXTURES = (SRC / "test" / PACKAGE / "NativeSessionOwnerTest.kt").read_text(encoding="utf-8")


class NativeSessionOwnerSourceTests(unittest.TestCase):
    def test_production_binding_and_runtime_lifetime(self):
        binding = OWNER.split("fun bind(repository: HermesUiRepository)", 1)[1]
        for marker in ("val admitted = HermesRuntime.snapshot", "NativeSessionReader(admitted)",
                       "NativeSessionOwner(repository, workers,", "reader::listSessions, reader::readSession",
                       "HermesRuntime.addListener(listener)", "HermesRuntime.removeListener(listener)"):
            self.assertIn(marker, binding)
        self.assertIn("admitted.phase == HermesRuntime.Phase.RUNNING", binding)
        for field in ("phase", "startedAt", "runtimeJobId", "pid", "port", "payloadId", "webCookie", "token"):
            self.assertIn(f"live.{field} == admitted.{field}", binding)
        for forbidden in ("@Composable", "WebView", "HttpURLConnection", "/api/", "MessageState",
                          "InMemoryHermesUiRepository", "appendLog(", "printStackTrace("):
            self.assertNotIn(forbidden, OWNER)

    def test_both_blocking_reads_use_bounded_worker(self):
        self.assertIn("private val workers = ThreadPoolExecutor(", OWNER)
        self.assertIn("ArrayBlockingQueue<Runnable>", OWNER)
        self.assertNotIn("CallerRunsPolicy", OWNER)
        self.assertIn("submit({ ticket == listGeneration }, listSessions,", OWNER)
        self.assertIn("submitHistory(intent, { ticket == readGeneration })", OWNER)
        self.assertEqual(OWNER.count("submitHistory("), 3)  # manual, conditional and declaration
        shared = OWNER.split("private fun submitHistory(", 1)[1].split("private fun <T> submit(", 1)[0]
        self.assertIn("submit(owns, { readSession(intent) }, failure, finish)", shared)
        self.assertNotIn("listSessions()", OWNER)
        self.assertEqual(OWNER.count("readSession("), 1)
        dispatch = OWNER.split("private fun <T> submit(", 1)[1].split("private fun change(", 1)[0]
        worker = dispatch.split("worker.execute {", 1)[1]
        self.assertLess(worker.index("if (!admitted) return@execute"), worker.index("read()"))
        self.assertLess(worker.index("read()"), worker.index("change { if (owns()) finish(reply) }"))
        self.assertIn("finish(failure)", worker)

    def test_selection_is_fenced_before_loading_and_observation(self):
        admission = OWNER.split("fun refreshList(", 1)[1].split("submit(", 1)[0]
        self.assertIn("snapshot.selected != null && snapshot.selected != repository.state.sessionFence", OWNER)
        self.assertLess(admission.index("if (selectionIsStale()) forgetSelection()"),
                        admission.index("val selection = readGeneration"))
        self.assertIn("if (selectionIsStale()) snapshot.copy(selected = null, history = Phase.Idle)", OWNER)
        self.assertIn("listener?.invoke(state)", OWNER)
        self.assertIn("notify?.invoke(state)", OWNER)

    def test_failed_listing_reconciles_the_selection_at_completion(self):
        failure = OWNER.split("is NativeSessionListResult.Failed ->", 1)[1].split(
            "is NativeSessionListResult.Loaded ->", 1)[0]
        self.assertIn("val selected = snapshot.selected", failure)
        self.assertIn("if (selected != null && selected != repository.state.sessionFence) forgetSelection()", failure)
        self.assertLess(failure.index("forgetSelection()"), failure.index("listing = Phase.Failed(result.error.code)"))

    def test_serialized_repository_and_fences(self):
        self.assertIn("private fun change(action: () -> Unit): Unit = synchronized(repository)", OWNER)
        self.assertIn("if (current()) action() else invalidate()", OWNER)
        self.assertIn("repository.replaceSession(row.sessionId, row.title)", OWNER)
        history = OWNER.split("private fun startRead(", 1)[1].split("private fun submitHistory(", 1)[0]
        self.assertLess(history.index("repository.begin(intent)"), history.index("submitHistory(intent,"))
        for check in ("repository.state.sessionFence != fence", "reply.fence == fence",
                      "reply.operationToken == intent.operationToken"):
            self.assertLess(history.index(check), history.index("repository.apply(result)"))
        self.assertIn("Collections.unmodifiableList(ArrayList(rows))", OWNER)
        self.assertIn("private val owner = NativeSessionOwner(", FIXTURES)
        self.assertIn("private val repository = InMemoryHermesUiRepository()", FIXTURES)

    def test_candidate_has_no_early_swap_or_second_read(self):
        candidate = OWNER.split("fun admitListedCandidate(", 1)[1].split("fun refreshHistory(", 1)[0]
        for forbidden in ("replaceSession(", "selectAdmitted(", "startRead(", "repository.begin(", "repository.apply("):
            self.assertNotIn(forbidden, candidate)
        self.assertEqual(candidate.count("submitHistory("), 1)
        for guard in ("repository as? ConditionalSessionRepository", "listing == listGeneration",
                      "selection == readGeneration", "snapshot.selected == expectedSelection",
                      "repository.state.sessionFence == expectedSelection", "it.sessionId == candidateId",
                      "choiceStillCurrent()", "ticket == candidateGeneration && eligible() && candidate.isCurrent()",
                      "reply.fence != intent.fence", "reply.operationToken != token"):
            self.assertLess(candidate.index(guard), candidate.index("candidate.commit(reply)"))
        self.assertLess(candidate.index("reply is SessionReadSucceeded && candidate.commit(reply)"),
                        candidate.index("snapshot = snapshot.copy(selected = intent.fence"))
        commit = PORT.split("override fun prepareCandidate(", 1)[1].split("private fun rotateSession(", 1)[0]
        for guard in ("currentState.sessionFence == original", "nextGeneration == target.generation - 1",
                      "lastOperationSequence[OperationKind.SEND] == sendSequence", "OperationKind.SEND !in activeOperations",
                      "!isCurrent()", "result.operationToken != token", "result.snapshot.session.fence != target",
                      "messages = history.messages"):
            self.assertLess(commit.index(guard), commit.index("rotateSession(custody, clearDraft = true)"))
        self.assertNotIn("replaceSession(", commit)
        self.assertIn("currentState = ready", commit)


if __name__ == "__main__":
    unittest.main()
