"""Focused source and fake-runtime checks for the Issue #36 attachment port.

This suite intentionally does not invoke Gradle, Android, an APK, a live
gateway, a provider, or a device.  The fake runtime models only the durable
state transitions promised by the typed Kotlin port; source assertions keep
the production boundary fail-closed and prevent an empty-success placeholder.
"""
from __future__ import annotations

import hashlib
import unittest
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "android/app/src/main/java/io/github/hermesandroid/AttachmentCapabilityAdapter.kt"
DOC = ROOT / "docs/android-attachment-adapter.md"


@dataclass(frozen=True)
class FakeIdentity:
    session_id: str
    operation_token: str
    attachment_id: str


@dataclass(frozen=True)
class FakeDraft:
    identity: FakeIdentity
    text: str


class FakeAttachmentRuntime:
    """A tiny deterministic oracle for the adapter's custody rules."""

    def __init__(self, capability="supported", upload="confirmed", turn="confirmed"):
        self.capability = capability
        self.upload = upload
        self.turn = turn
        self.saved_draft = None
        self.delivery = None
        self.upload_calls = 0
        self.turn_calls = 0

    def deliver(self, draft: FakeDraft):
        if self.delivery is not None:
            return self.delivery
        self.saved_draft = draft
        if self.capability != "supported":
            self.delivery = self.capability
            return self.delivery
        self.upload_calls += 1
        if self.upload != "confirmed":
            self.delivery = self.upload
            return self.delivery
        self.turn_calls += 1
        self.delivery = self.turn
        return self.delivery


class AndroidAttachmentAdapterContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.doc = DOC.read_text(encoding="utf-8")

    def test_typed_contract_has_uri_metadata_bytes_hash_receipt_and_turn_port(self):
        for symbol in (
            "AttachmentOperation",
            "AttachmentIdentity",
            "AttachmentIdentityKey",
            "ContentUriMetadata",
            "ContentUriReader",
            "AndroidContentUriReader",
            "ContentUriAttachmentSource",
            "AttachmentEnvelope",
            "AttachmentUploadReceipt",
            "AttachmentTurnReference",
            "AttachmentCapabilityAdapter",
            "AttachmentTransport",
            "AndroidAttachmentCapabilityAdapter",
            "NativeAttachmentCapabilityAdapterPort",
        ):
            with self.subTest(symbol=symbol):
                self.assertIn(symbol, self.source)
        self.assertIn("ContentResolver", self.source)
        self.assertIn("OpenableColumns.DISPLAY_NAME", self.source)
        self.assertIn("OpenableColumns.SIZE", self.source)
        self.assertIn("openAssetFileDescriptor", self.source)
        self.assertIn('MessageDigest.getInstance("SHA-256")', self.source)
        self.assertIn('"attachment_id"', self.source)
        self.assertIn('"operation_token"', self.source)

    def test_exact_hash_and_size_are_derived_from_read_bytes(self):
        payload = b"Hello attachment\x00"
        digest = hashlib.sha256(payload).hexdigest()
        self.assertEqual(len(payload), 17)
        self.assertEqual(digest, "fcf4b7f2a2efa4809b858dfc0c84e15fa3ef2f333b4839dd6fff0d12069094d6")
        source_body = self.source[self.source.index("private fun readBytes"):]
        self.assertIn("total += read.toLong()", source_body)
        self.assertIn("declaredSize != total", source_body)
        self.assertIn("val digest = sha256Hex(bytes)", self.source)
        self.assertIn("size = bytes.size.toLong()", self.source)

    def test_duplicate_identity_is_rejected_and_bound_to_session_and_operation(self):
        self.assertIn("data class AttachmentIdentityKey(", self.source)
        self.assertIn("sessionId = operation.sessionId", self.source)
        self.assertIn("operationToken = operation.operationToken", self.source)
        self.assertGreaterEqual(self.source.count("distinct().size"), 3)
        self.assertIn("AttachmentFailureCode.DUPLICATE_IDENTITY", self.source)
        self.assertIn("require(identity.operation == operation)", self.source)

    def test_draft_failure_is_not_a_success_and_draft_is_only_cleared_after_confirmed_turn(self):
        self.assertIn("AttachmentFailureCode.DRAFT_SAVE_FAILED", self.source)
        self.assertIn("draftStore.save(draft)", self.source)
        self.assertIn("draftStore.clearIfMatches(draft)", self.source)
        self.assertIn("AttachmentDraftRetention.PRESERVED", self.source)
        clear = self.source.index("draftStore.clearIfMatches(draft)")
        confirmed = self.source.index("AttachmentDeliveryState.CONFIRMED")
        self.assertGreater(clear, confirmed)
        persisted = self.source.index("val persisted = remember(confirmedRecord, claimToken)")
        self.assertGreater(clear, persisted)
        confirmed_record = self.source.index("val confirmedRecord = record(")
        self.assertLess(confirmed_record, persisted)
        self.assertIn("draftRetention = AttachmentDraftRetention.PRESERVED", self.source[confirmed_record:persisted])
        self.assertIn("if (persisted !is AttachmentDeliveryResult.Confirmed) return persisted", self.source)
        self.assertIn("draftRetention = if (record.draftRetention == AttachmentDraftRetention.CLEARED)", self.source)
        retention_update = self.source.index("deliveryStore.markConfirmedDraftRetentionCleared(confirmedRecord)")
        self.assertGreater(retention_update, clear)
        confirmed_flow = self.source[
            self.source.index("val persisted = remember(confirmedRecord, claimToken)"):
            self.source.index("    private fun validatePrepared")
        ]
        self.assertIn("val draftCleared = try {", confirmed_flow)
        self.assertIn("if (!draftCleared) return persisted", confirmed_flow)
        self.assertIn("val retentionUpdated = try {", confirmed_flow)
        self.assertIn("if (!retentionUpdated) return persisted", confirmed_flow)
        self.assertIn("draftRetention = AttachmentDraftRetention.CLEARED", confirmed_flow)
        self.assertLess(
            confirmed_flow.index("if (!draftCleared) return persisted"),
            confirmed_flow.index("deliveryStore.markConfirmedDraftRetentionCleared(confirmedRecord)"),
        )
        self.assertIn(
            "fun markConfirmedDraftRetentionCleared(record: AttachmentDeliveryRecord): Boolean",
            self.source,
        )
        self.assertIn(
            "@Synchronized\n    override fun markConfirmedDraftRetentionCleared",
            self.source,
        )
        self.assertIn("existing.draftRetention != AttachmentDraftRetention.PRESERVED", self.source)
        self.assertIn("sameTurnReference(existing.turnReference, record.turnReference)", self.source)

        runtime = FakeAttachmentRuntime(capability="rejected")
        draft = FakeDraft(FakeIdentity("sid", "op", "a" * 64), "keep me")
        self.assertEqual(runtime.deliver(draft), "rejected")
        self.assertEqual(runtime.saved_draft, draft)

    def test_uncertain_delivery_is_durable_and_never_automatically_resent(self):
        self.assertIn("AttachmentDeliveryClaim.Existing", self.source)
        self.assertIn("AttachmentDeliveryState.UNCERTAIN", self.source)
        self.assertIn("AttachmentFailureCode.UPLOAD_UNCERTAIN", self.source)
        self.assertIn("AttachmentFailureCode.TURN_UNCERTAIN", self.source)
        self.assertIn("deliveryStore.save(record, claimToken)", self.source)

        runtime = FakeAttachmentRuntime(upload="uncertain")
        draft = FakeDraft(FakeIdentity("sid", "op", "b" * 64), "do not duplicate")
        self.assertEqual(runtime.deliver(draft), "uncertain")
        self.assertEqual(runtime.deliver(draft), "uncertain")
        self.assertEqual(runtime.upload_calls, 1)
        self.assertEqual(runtime.turn_calls, 0)

    def test_fail_closed_states_and_no_empty_success_placeholder(self):
        for state in ("UNSUPPORTED", "REJECTED", "UNCERTAIN", "CONFIRMED"):
            self.assertIn(f"AttachmentDeliveryState.{state}", self.source)
        self.assertIn("sealed interface AttachmentDeliveryResult", self.source)
        self.assertIn("return AttachmentDeliveryResult.Confirmed(", self.source)
        self.assertIn("val persisted = remember(confirmedRecord, claimToken)", self.source)
        self.assertIn("turnReference != null", self.source)
        self.assertIn("confirmed delivery needs every upload receipt", self.source)

    def test_document_and_scope_guards_are_explicit(self):
        for phrase in (
            "content://",
            "SHA-256",
            "operation_token",
            "UploadReceipt",
            "turn reference",
            "unsupported",
            "rejected",
            "uncertain",
            "confirmed",
            "draft",
            "not automatically resent",
            "Compose",
            "Gradle",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.doc)


if __name__ == "__main__":
    unittest.main()