"""Source guards only. Runtime behavior belongs to NativeModelPreferencesTest."""
from pathlib import Path
import re
import unittest


SRC = Path(__file__).resolve().parents[1] / "android/app/src"
PKG = "java/io/github/hermesandroid"
ADAPTER = (SRC / "main" / PKG / "NativeModelPreferences.kt").read_text(encoding="utf-8")
FIXTURE = (SRC / "test" / PKG / "NativeModelPreferencesTest.kt").read_text(encoding="utf-8")


class PreferenceBoundary(unittest.TestCase):
    def test_worker_binding_reuses_closed_transport(self):
        for name in ("refresh", "selectModel", "setDefaultModel", "setThinkingLength"):
            self.assertRegex(ADAPTER, rf"@WorkerThread\s+fun {name}\(")
        for binding in ("NativeModelReader(NativeSessionReader(admitted))", "NativeModelExchange(admitted)",
                        "reader::readModels", "exchange::updateSessionModel", "exchange::updateDefaultModel",
                        "exchange::readEffort", "exchange::writeEffort", "exchange::isCurrent"):
            self.assertIn(binding, ADAPTER)
        self.assertNotRegex(ADAPTER, r"/api/|java\.net|@Composable|WebView|Log\.|println\(|\.apply\(result|ModelRef\(")
        self.assertEqual(ADAPTER.count("reply.document"), 1)
        self.assertEqual(ADAPTER.count("!owns(reply, operation)"), 2)

    def test_write_then_independent_confirmation(self):
        cases = {
            "selectModel": ("updateSession(", "load()", "installed.currentModel", "selected != intent.model", "ModelSelectionSucceeded("),
            "setDefaultModel": ("updateDefault(", "val inventory = load()", "inventory.defaultModel",
                                "installed != intent.model", "DefaultModelSucceeded("),
            "setThinkingLength": ("NativeReasoningOptions.resolve(", "writeEffort(", "request.effort", "load()",
                                  "effort(installed, target)", "NativeReasoningOptions.confirm(", "ThinkingLengthSucceeded("),
        }
        for name, markers in cases.items():
            body = ADAPTER.split(f"fun {name}(", 1)[1].split("\n        }\n", 1)[0]
            self.assertEqual(body.count("post {"), 1)
            for marker in markers:
                self.assertIn(marker, body)
            offsets = [body.index(marker) for marker in markers]
            self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(ADAPTER.count("send(operation)"), 1)
        self.assertNotRegex(ADAPTER, r"\b(repeat|while|retry)\s*\(")

    def test_subject_evidence_precedes_post_write_classification(self):
        cases = {
            "selectModel": ("installed.currentModel ?: reject(Problem.UNKNOWN)",
                            "selected.modelId == intent.model.modelId && selected.providerId == null) reject(Problem.UNKNOWN)",
                            "selected != intent.model) reject(Problem.MISMATCH)",
                            "!installed.contains(intent.model)) reject(Problem.UNKNOWN)"),
            "setDefaultModel": ("inventory.defaultModel ?: reject(Problem.UNKNOWN)",
                                "!inventory.contains(installed)) reject(Problem.UNKNOWN)",
                                "installed != intent.model) reject(Problem.MISMATCH)"),
            "setThinkingLength": ("installed.currentModel != target || !installed.contains(target)) reject(Problem.UNKNOWN)",
                                  "effort(installed, target)"),
        }
        for name, markers in cases.items():
            with self.subTest(operation=name):
                body = ADAPTER.split(f"fun {name}(", 1)[1].split("confirmed(", 1)[0].split("post {", 1)[1]
                for marker in markers:
                    self.assertIn(marker, body)
                    body = body.split(marker, 1)[1]

    def test_subject_readback_fixtures(self):
        for name, problem in (("missingSessionSelectionIsUnknown", "UNKNOWN"),
                              ("requestedIdWithoutProviderIsUnknown", "UNKNOWN"),
                              ("requestedPairDroppedFromCatalogCannotConfirmSelection", "UNKNOWN"),
                              ("knownOtherSessionProviderIsMismatch", "MISMATCH"),
                              ("missingDefaultCannotBeInferredFromCurrent", "UNKNOWN"),
                              ("foreignReadPrecedesMissingDefault", "STALE_SESSION"),
                              ("changedSelectionCannotDisproveOriginalEffort", "UNKNOWN"),
                              ("missingSelectionCannotDisproveOriginalEffort", "UNKNOWN")):
            case = FIXTURE.split(f"fun {name}()", 1)[1].split("\n    }", 1)[0]
            self.assertIn("val outcome = adapter.", case)
            self.assertIn(f"assertEquals(Problem.{problem}, outcome.problem)", case)
            self.assertIn("assertEquals(Write.UNCONFIRMED, outcome.write)", case)

    def test_effort_readback_requires_known_value_before_mismatch(self):
        body = ADAPTER.split("val after = effort(installed, target)", 1)[1].split("ThinkingLengthSucceeded(", 1)[0]
        guard = "if (after.current !is NativeReasoningOptions.Current.Known) reject(Problem.UNKNOWN)"
        self.assertIn(guard, body)
        self.assertLess(body.index(guard), body.index("NativeReasoningOptions.confirm(request, after)"))
        self.assertIn("!= NativeReasoningOptions.Confirmation.MATCH", body)
        self.assertIn("reject(Problem.MISMATCH)", body)
        for name, problem in (("retainedThinkingValueIsNotReadback", "UNKNOWN"),
                              ("missingEffortCannotConfirmClear", "UNKNOWN"),
                              ("unusableCapabilitiesCannotProveMismatch", "UNKNOWN"),
                              ("knownDifferentEffortIsMismatch", "MISMATCH")):
            case = FIXTURE.split(f"fun {name}()", 1)[1].split("\n    }", 1)[0]
            self.assertIn("adapter.setThinkingLength(", case)
            self.assertIn(f"assertEquals(Problem.{problem}, outcome.problem)", case)
            self.assertIn("assertEquals(Write.UNCONFIRMED, outcome.write)", case)

    def test_admission_and_uncertainty(self):
        for marker in ("!onWorker()", "!runtimeCurrent()", "session.fence != request.fence",
                       "reply.operationToken != request.operationToken", "state.composer.isSending",
                       "state.composer.activeOperationToken != null", "access.providerRejected",
                       "ticket.sequence <= lastSequence", "needsRefresh", "Write.UNCERTAIN",
                       "Write.UNCONFIRMED", "Wire.NotDispatched", "Problem.UNKNOWN"):
            self.assertIn(marker, ADAPTER)
        self.assertNotRegex(ADAPTER, r'\.(lowercase|substringAfter|trim|split)\(')

    def test_reconciliation_is_subject_bound(self):
        refresh = ADAPTER.split("fun refresh(", 1)[1].split("fun selectModel(", 1)[0]
        for marker in ("Pending.Session", "intent.sessionId == pending.sessionId", "Pending.Default",
                       "inventory.defaultModel", "Pending.Effort", "current == pending.target",
                       "NativeReasoningOptions.Current.Known"):
            self.assertTrue(marker in refresh, marker)

    def test_default_reconciliation_is_independent_of_refresh_diagnostics(self):
        refresh = ADAPTER.split("fun refresh(", 1)[1].split("fun selectModel(", 1)[0]
        for marker in ("guard()", "val reconciled = when (val pending = needsRefresh)",
                       "is Pending.Session -> problem == null && intent.sessionId == pending.sessionId",
                       "Pending.Default -> inventory.defaultModel?.let { inventory.contains(it) } == true",
                       "is Pending.Effort -> problem == null && current == pending.target &&",
                       "projection?.current is NativeReasoningOptions.Current.Known",
                       "if (reconciled) needsRefresh = null", "Write.NONE, problem, projection"):
            self.assertIn(marker, refresh)
            refresh = refresh.split(marker, 1)[1]

    def test_replay_keys_survive_intervening_writes(self):
        self.assertTrue("in posted" in ADAPTER and "posted.size >=" in ADAPTER)
        self.assertLess(ADAPTER.index("posted.add("), ADAPTER.index("send(operation)"))
        self.assertNotRegex(ADAPTER, r"posted\.(clear|remove)|lastWrite")

    def test_fixtures_call_the_adapter(self):
        self.assertIn("adapter = NativeModelPreferences(", FIXTURE)
        for name in ("sessionSelectionRecoversMissingCurrentWithoutWritingDefault",
                     "verifiedDefaultAllowsSelectionRecoveryDespiteMissingCurrent",
                     "verifiedDefaultDoesNotHideFailedEffortRead", "absentUnlistedOrStaleDefaultCannotUnlockSelection",
                     "installedDefaultRequiresIndependentExactPair", "sessionMatchAndSameModelIdDoNotProveDefault",
                     "onlyAdvertisedChoicesAndExplicitClearWithFreshConfirmation", "retainedThinkingValueIsNotReadback",
                     "rejectsLoadingSendingStaleAndKnownConfigurationBeforeIo", "supersededSelectionAndForeignReadNeverWrite",
                     "uncertainDispatchRequiresRefreshAndNeverReplaysTicket", "failedReadbackIsNotConfigurationOrNoDispatch",
                     "effortRequiresKnownReadOfOriginalPairAndOldWriteCannotFollowNewWrite",
                     "selectionNeedsOriginalSessionAndDefaultNeedsInstalledPair", "fullReplayLedgerRefusesNewWritesWithoutEviction",
                     "runtimeReplacementAfterPostCannotSucceed", "foreignWriteAcknowledgementCannotAuthorizeReadback"):
            body = re.search(rf"@Test\s+fun {name}\(\) \{{(.*?)\n    \}}", FIXTURE, re.S)
            if body is None:
                self.fail(f"Missing fixture: {name}")
            self.assertIn("adapter.", body.group(1))
            self.assertIn("assertEquals(", body.group(1))


if __name__ == "__main__":
    unittest.main()
