"""Focused source contracts for #104 native first-use admission."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"
TEST = ROOT / "android/app/src/test/java/io/github/hermesandroid"


def read(path):
    return path.read_text(encoding="utf-8")


class NativeSessionFirstUseSourceTests(unittest.TestCase):
    def test_actions_capture_creation_proof_and_use_one_initial_path(self):
        actions = read(MAIN / "NativeSessionActions.kt")
        for marker in (
            "creatorTicket: Long?",
            "createdResult: Result.Created?",
            "custodyRevision: Long?",
            "historyAttempted: Boolean",
            "pending.created && pending.initialAdmission",
            "admitInitialCreated(pending, original)",
            "owner.admitInitialCandidate",
            "owner.invalidateInitialAdmission()",
            "priorSelection != owner.state.selected",
            "write.custodyRevision != repository.attachmentOwner.coordinator.custodyRevision",
        ):
            self.assertIn(marker, actions)
        self.assertEqual(actions.count("startCreate("), 2)
        self.assertNotIn("replaceSession(", actions)

    def test_owner_initial_read_is_bounded_exact_and_atomic(self):
        owner = read(MAIN / "NativeSessionOwner.kt")
        initial = owner.split("fun admitInitialCandidate(", 1)[1].split(
            "fun invalidateInitialAdmission", 1
        )[0]
        for marker in (
            "expectedSelection: SessionFence?",
            "listing == listGeneration",
            "selection == readGeneration",
            "snapshot.selected == expectedSelection",
            "repository.state.sessionFence == expectedSelection",
            "prepareInitialAdmission(expectedSelection, candidateId, token)",
            "reply.fence != intent.fence",
            "reply.operationToken != token",
            "admission.commit(reply)",
            "++readGeneration",
            "snapshot = snapshot.copy(selected = intent.fence, history = phase)",
        ):
            self.assertIn(marker, initial)
        self.assertIn("submit(::admissionIsCurrent, { readSession.invoke(intent) }, failure)", initial)
        self.assertEqual(owner.count("submitHistory("), 3)

    def test_focused_fixtures_cover_null_prior_failure_and_custody(self):
        actions_test = read(TEST / "NativeSessionActionsTest.kt")
        first_use_test = read(TEST / "NativeSessionFirstUseTest.kt")
        for marker in (
            "firstUseWithNullSelectionReadsOnce",
            "firstUseReadFailurePreservesNullSelection",
            "priorSelectionRetainsCustody",
            "custodyMutationInvalidates",
            "assertEquals(listOf(1L), writes)",
            "assertNull(repository.state.sessionFence)",
            "assertFalse(handle.commit",
        ):
            self.assertIn(marker, actions_test + first_use_test)


if __name__ == "__main__":
    unittest.main()