"""Focused source guards for repository-owned initial session admission."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
PORT = (JAVA / "ui/HermesFeaturePort.kt").read_text(encoding="utf-8")
ATTACH = (JAVA / "ui/chat/HermesChatAttachments.kt").read_text(encoding="utf-8")


class NativeInitialAdmissionSourceTests(unittest.TestCase):
    def test_opt_in_nullable_checkpoint_is_before_inventory_lane(self):
        api, inventory = PORT.split("/** Optional model-only lane.", 1)
        self.assertIn("interface ConditionalSessionRepository : HermesUiRepository", api)
        self.assertIn("original: SessionFence?", api)
        self.assertIn("fun prepareInitialAdmission(", api)
        self.assertIn("interface InitialAdmission", api)
        self.assertLess(api.index("prepareInitialAdmission"), PORT.index("interface ModelInventoryRepository"))
        self.assertNotIn("prepareInitialAdmission", inventory.split("class InMemoryHermesUiRepository", 1)[0])

    def test_checkpoint_binds_exact_repository_send_generation_owner_and_custody(self):
        checkpoint = PORT.split("override fun prepareInitialAdmission(", 1)[1].split("private fun rotateSession", 1)[0]
        for marker in (
            "currentState.sessionFence != original",
            "nextGeneration == originalGeneration",
            "lastOperationSequence[OperationKind.SEND] == sendSequence",
            "OperationKind.SEND in activeOperations",
            "currentState.composer.isSending",
            "currentState.composer.activeOperationToken",
            "val owner = attachmentOwner",
            "val custodyRevision = owner.coordinator.custodyRevision",
            "attachmentOwner === owner",
            "owner.coordinator.custodyRevision == custodyRevision",
            "initialAdmission === this",
        ):
            self.assertIn(marker, checkpoint)

    def test_external_read_handle_has_invalidate_and_atomic_exact_commit(self):
        checkpoint = PORT.split("override fun prepareInitialAdmission(", 1)[1].split("private fun rotateSession", 1)[0]
        self.assertIn("fun invalidate()", checkpoint)
        self.assertIn("initialAdmission?.invalidate()", checkpoint)
        commit = checkpoint.split("override fun commit(", 1)[1]
        for marker in (
            "!proofIsCurrent()",
            "result.fence != intent.fence",
            "result.operationToken != intent.operationToken",
            "result.snapshot.session.fence != intent.fence",
            "consumed = true",
            "initialAdmission === this",
            "nextGeneration = intent.fence.generation",
            "rotateSession(custody, clearDraft = false)",
            "currentState = ready",
        ):
            self.assertIn(marker, commit)
        self.assertLess(commit.index("rotateSession(custody, clearDraft = false)"), commit.index("currentState = ready"))

    def test_custody_revision_covers_edits_picks_settlement_removal_and_release(self):
        self.assertIn("private var custodyRevisionValue = 0L", ATTACH)
        self.assertIn("internal val custodyRevision", ATTACH)
        for region in (
            "set(value) {\n            advanceCustodyRevision()",
            "if (delivery.draftRetention == AttachmentDraftRetention.CLEARED) {\n            advanceCustodyRevision()",
            "if (releasedBatch(composer) == null)",
            "nonReplayable.add(batch)",
            "if (canRemove(item, composer)) {\n            advanceCustodyRevision()",
            "// Fence the preparation window before any adapter/external work begins.\n        advanceCustodyRevision()",
            "advanceCustodyRevision()\n        val envelope = envelopeOf(attachment)",
            "fun release(clearPersistedDraft: Boolean = false) {\n        advanceCustodyRevision()",
            "internal fun finish(result: SendResult, clearDraft: Boolean, admittedText: String?) {\n        advanceCustodyRevision()",
        ):
            self.assertIn(region, ATTACH)

    def test_existing_candidate_and_ordinary_paths_remain(self):
        self.assertIn("fun prepareCandidate(original: SessionFence, candidateId: String, token: String)", PORT)
        self.assertIn("override fun prepareCandidate(", PORT)
        self.assertIn("override fun replaceSession(", PORT)
        self.assertIn("override fun begin(", PORT)
        self.assertIn("override fun apply(", PORT)
        self.assertIn("private fun rotateSession(custody: ComposerAttachmentOwner, clearDraft: Boolean)", PORT)
        self.assertIn("rotateSession(custody, clearDraft = false)", PORT)
        self.assertIn("rotateSession(custody, clearDraft = true)", PORT)
        self.assertIn("currentState = ready", PORT)


if __name__ == "__main__":
    unittest.main()
