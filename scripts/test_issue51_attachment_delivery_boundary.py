"""Focused source/fake-runtime checks for Issue #51's single-submit seam.

This intentionally does not run Kotlin, Gradle, Android, a gateway, or a
device.  The fake models the externally observable custody and submit-count
rules while source assertions pin the typed production boundary.
"""
from __future__ import annotations

import unittest
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "android/app/src/main/java/io/github/hermesandroid/AttachmentCapabilityAdapter.kt"
PORT = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/HermesFeaturePort.kt"
STATE = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/HermesUiState.kt"


@dataclass(frozen=True)
class FakeAttachment:
    identity: str
    remote_reference: str


@dataclass(frozen=True)
class FakeSendRequest:
    session_id: str
    operation_token: str
    text: str
    attachments: tuple[FakeAttachment, ...] = ()


class FakeSingleSubmitRuntime:
    """Oracle for picker preparation, send ownership, and durable custody."""

    def __init__(self, outcome="confirmed"):
        self.outcome = outcome
        self.prepared: list[FakeAttachment] = []
        self.saved_draft: FakeSendRequest | None = None
        self.recorded: str | None = None
        self.upload_calls = 0
        self.submit_calls = 0

    def prepare(self, attachment: FakeAttachment) -> None:
        self.prepared.append(attachment)

    def send(self, request: FakeSendRequest) -> str:
        if self.recorded is not None:
            return self.recorded
        if request.attachments != tuple(self.prepared):
            self.recorded = "rejected"
            return self.recorded
        self.saved_draft = request
        if not request.attachments:
            self.submit_calls += 1
            self.recorded = self.outcome
            return self.recorded
        self.upload_calls += len(request.attachments)
        if self.outcome in {"rejected", "uncertain"}:
            self.recorded = self.outcome
            return self.recorded
        self.submit_calls += 1
        self.recorded = "confirmed"
        return self.recorded


class Issue51AttachmentDeliveryBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.adapter = ADAPTER.read_text(encoding="utf-8")
        cls.port = PORT.read_text(encoding="utf-8")
        cls.state = STATE.read_text(encoding="utf-8")

    def test_picker_preparation_has_no_turn_submission(self):
        prepare = self.adapter[self.adapter.index("fun prepare(operation"):self.adapter.index("sealed interface AttachmentPreparationResult")]
        self.assertNotIn("submitTurn", prepare)
        self.assertIn("fun send(request: AttachmentSendRequest)", self.adapter)
        self.assertNotIn("fun deliver(", self.adapter)

        runtime = FakeSingleSubmitRuntime()
        runtime.prepare(FakeAttachment("a", "remote-a"))
        self.assertEqual((0, 0), (runtime.upload_calls, runtime.submit_calls))

    def test_single_and_multiple_attachment_send_submit_once_with_receipts(self):
        self.assertIn("fun send(request: AttachmentSendRequest)", self.adapter)
        self.assertIn("transport.submitTurn(AttachmentTurnRequest(draft.operation, draft.text, receipts))", self.adapter)
        self.assertIn("AttachmentUploadReceipt", self.adapter)
        self.assertIn("remoteReference", self.adapter)
        self.assertIn("AttachmentDeliveryState.CONFIRMED", self.adapter)

        one = FakeSingleSubmitRuntime()
        a = FakeAttachment("a", "remote-a")
        one.prepare(a)
        request = FakeSendRequest("session", "op", "text", (a,))
        self.assertEqual("confirmed", one.send(request))
        self.assertEqual((1, 1), (one.upload_calls, one.submit_calls))
        self.assertEqual("remote-a", a.remote_reference)
        self.assertEqual("confirmed", one.send(request))
        self.assertEqual((1, 1), (one.upload_calls, one.submit_calls))

        many = FakeSingleSubmitRuntime()
        attachments = (FakeAttachment("a", "remote-a"), FakeAttachment("b", "remote-b"))
        for attachment in attachments:
            many.prepare(attachment)
        self.assertEqual("confirmed", many.send(FakeSendRequest("session", "op", "text", attachments)))
        self.assertEqual((2, 1), (many.upload_calls, many.submit_calls))

    def test_zero_attachment_send_has_one_owner_and_one_submit(self):
        self.assertIn("val attachmentSendRequest: AttachmentSendRequest? = null", self.port)
        self.assertIn("fun send(intent: SendMessageIntent): SendResult", self.port)
        runtime = FakeSingleSubmitRuntime()
        request = FakeSendRequest("session", "op", "text")
        self.assertEqual("confirmed", runtime.send(request))
        self.assertEqual((0, 1), (runtime.upload_calls, runtime.submit_calls))
        self.assertEqual("confirmed", runtime.send(request))
        self.assertEqual((0, 1), (runtime.upload_calls, runtime.submit_calls))

    def test_fencing_rejects_stale_and_mismatched_delivery(self):
        self.assertIn("return ApplyResult.STALE_SESSION", self.port)
        self.assertIn("if (!owns(result))", self.port)
        self.assertIn("attachment send request operation does not match the intent", self.port)
        self.assertIn("sent attachment delivery operation does not match the result", self.port)
        self.assertIn("remote attachment references require confirmed delivery", self.port)

    def test_duplicate_custody_and_draft_uncertainty_are_fail_closed(self):
        self.assertIn("AttachmentFailureCode.DUPLICATE_IDENTITY", self.adapter)
        self.assertIn("if (existing != null) return recordResult(existing)", self.adapter)
        self.assertIn("synchronized(sendClaimLock)", self.adapter)
        self.assertIn("private fun sendLocked(request: AttachmentSendRequest)", self.adapter)
        self.assertIn("AttachmentFailureCode.UPLOAD_UNCERTAIN", self.adapter)
        self.assertIn("AttachmentFailureCode.TURN_UNCERTAIN", self.adapter)
        self.assertIn("draftStore.save(draft)", self.adapter)
        self.assertIn("draftStore.clearIfMatches(draft)", self.adapter)
        self.assertIn("AttachmentDraftRetention.PRESERVED", self.adapter)

        runtime = FakeSingleSubmitRuntime(outcome="uncertain")
        attachment = FakeAttachment("a", "remote-a")
        runtime.prepare(attachment)
        request = FakeSendRequest("session", "op", "keep this", (attachment,))
        self.assertEqual("uncertain", runtime.send(request))
        self.assertEqual(request, runtime.saved_draft)
        self.assertEqual("uncertain", runtime.send(request))
        self.assertEqual((1, 0), (runtime.upload_calls, runtime.submit_calls))

    def test_state_carries_multiple_operation_bindings_without_fabricating_reference(self):
        self.assertIn("val attachmentOperations: List<AttachmentOperationBinding>", self.state)
        self.assertIn("remoteReference requires attachmentId", self.state)
        self.assertIn("sent message must carry every confirmed attachment binding", self.port)
        self.assertIn("sent attachment bindings must carry confirmed receipt references", self.port)
        self.assertIn("zero-attachment send cannot carry attachment delivery", self.port)
        self.assertIn("val clearPreparedAttachments = result.message.attachmentBindings.isEmpty()", self.port)
        self.assertIn("attachmentOperation = currentState.composer.attachmentOperation", self.port)


if __name__ == "__main__":
    unittest.main()