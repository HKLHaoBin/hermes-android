"""Focused source and store-boundary checks for Issue #51.

This intentionally does not run Kotlin, Gradle, Android, a gateway, or a
device.  The production Kotlin symbols are read directly, while the small
store model below checks only the atomic claim protocol exposed by that
production boundary; it is not presented as Kotlin runtime execution.
"""
from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "android/app/src/main/java/io/github/hermesandroid/AttachmentCapabilityAdapter.kt"
PORT = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/HermesFeaturePort.kt"
STATE = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/HermesUiState.kt"


class StoreBoundaryModel:
    """Model only the production AttachmentDeliveryStore claim protocol."""

    def __init__(self):
        self.records: dict[tuple[str, str, tuple[str, ...]], object] = {}
        self.claims: dict[tuple[str, str, tuple[str, ...]], str] = {}
        self.retention_update_error = None

    @staticmethod
    def key(session_id, operation_token, identities):
        return session_id, operation_token, tuple(sorted(identities))

    def claim(self, key, token):
        if key in self.records:
            return "existing"
        if key in self.claims:
            return "in_flight"
        self.claims[key] = token
        return "acquired"

    def save(self, key, token, record):
        if self.claims.get(key) != token:
            raise ValueError("claim is not owned")
        self.records[key] = record
        del self.claims[key]

    def load(self, key):
        return self.records.get(key)

    def mark_confirmed_draft_retention_cleared(self, key, record):
        if self.retention_update_error is not None:
            raise self.retention_update_error
        existing = self.records.get(key)
        if not isinstance(existing, dict) or existing != record:
            return False
        if (
            existing.get("state") != "CONFIRMED"
            or existing.get("failureCode") is not None
            or existing.get("draftRetention") != "PRESERVED"
        ):
            return False
        updated = dict(existing)
        updated["draftRetention"] = "CLEARED"
        self.records[key] = updated
        return True

    def complete_confirmed_delivery(self, key, record, draft_cleared):
        persisted = self.records.get(key)
        if not isinstance(persisted, dict) or persisted.get("state") != "CONFIRMED":
            return "UNCERTAIN", "UNKNOWN"
        if not draft_cleared:
            return "CONFIRMED", persisted.get("draftRetention", "PRESERVED")
        try:
            updated = self.mark_confirmed_draft_retention_cleared(key, record)
        except Exception:
            updated = False
        return "CONFIRMED", "CLEARED" if updated else "PRESERVED"

    def release(self, key, token):
        if self.claims.get(key) != token:
            return False
        del self.claims[key]
        return True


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

        self.assertIn("ContentUriAttachmentSource", self.adapter)

    def test_send_request_snapshots_prepared_in_a_plain_class(self):
        start = self.adapter.index("class AttachmentSendRequest(")
        request = self.adapter[self.adapter.rindex("\n", 0, start) + 1:self.adapter.index("\n}", start)]
        self.assertTrue(request.startswith("class AttachmentSendRequest("))
        self.assertIn("    val draft: AttachmentDraft,", request)
        self.assertIn("\n    prepared: List<PreparedAttachment>,", request)
        self.assertIn(
            "val prepared: List<PreparedAttachment> = Collections.unmodifiableList(prepared.toList())",
            request,
        )
        self.assertIn("require(draft.attachments.isNotEmpty())", request)
        self.assertIn("require(this.prepared.size == draft.attachments.size)", request)
        self.assertIn("require(this.prepared.map { it.envelope } == draft.attachments)", request)

    def test_single_and_multiple_attachment_send_submit_once_with_receipts(self):
        send = self.adapter[self.adapter.index("private fun sendClaimed"):self.adapter.index("    private fun validatePrepared")]
        self.assertIn("fun send(request: AttachmentSendRequest)", self.adapter)
        self.assertEqual(1, send.count("transport.submitTurn(AttachmentTurnRequest(draft.operation, draft.text, receipts))"))
        self.assertIn("for (attachment in prepared)", send)
        self.assertIn("receipts += receipt", send)
        self.assertIn("this.uploadReceipts.size == this.identities.size", self.adapter)
        self.assertIn("sameIdentityKeys(identities, reference.identities)", send)
        self.assertNotIn("deliveryStore.clear", send)
        self.assertLess(
            self.adapter.index("deliveryStore.release(draft.operation, identities, claimToken)"),
            self.adapter.index("transport.preflight(draft.operation, draft.attachments)"),
        )
        self.assertIn("AttachmentUploadReceipt", self.adapter)
        self.assertIn("remoteReference", self.adapter)
        self.assertIn("AttachmentDeliveryState.CONFIRMED", self.adapter)
        self.assertIn("require(draft.attachments.isNotEmpty())", self.adapter)
        self.assertIn("require(this.prepared.size == draft.attachments.size)", self.adapter)

    def test_zero_attachment_send_is_owned_at_the_feature_port(self):
        draft = self.adapter[self.adapter.index("data class AttachmentDraft"):self.adapter.index("enum class AttachmentFailureCode")]
        self.assertIn("validateEnvelopeSet(operation, attachments, allowEmpty = true)", draft)
        self.assertIn('require(draft.attachments.isNotEmpty()) { "attachment send requires attachments" }', self.adapter)
        self.assertIn("val attachmentSendRequest: AttachmentSendRequest? = null", self.port)
        self.assertIn("fun send(intent: SendMessageIntent): SendResult", self.port)
        apply = self.port[self.port.index("override fun apply(result: HermesFeatureResult)"):self.port.index("currentState = when (result)")]
        self.assertIn("if (result is SendSucceeded &&", apply)
        self.assertIn("!isSafeAttachmentSendSuccess(result)", apply)
        self.assertIn("result.message.attachmentBindings.isEmpty() && hasAttachmentCustody()", apply)
        self.assertIn("return ApplyResult.REJECTED", apply)
        safe_success = self.port[self.port.index("private fun isSafeAttachmentSendSuccess"):]
        self.assertIn("if (result.message.attachmentBindings.isEmpty())", safe_success)
        self.assertIn("result.attachmentDelivery == null", safe_success)
        self.assertIn("confirmedAttachmentDeliveryMatches(", safe_success)

    def test_confirmed_attachment_success_clears_prepared_state_only_after_matching_delivery(self):
        self.assertIn("val clearPreparedAttachments = result.message.attachmentBindings.isEmpty() ||", self.port)
        self.assertIn("confirmedAttachmentDeliveryMatches(", self.port)
        self.assertIn(
            """val retainUnconfirmedAttachmentState = result.message.attachmentBindings.isEmpty() &&
                    (currentState.composer.attachmentOperation != null ||
                        currentState.composer.attachmentOperations.isNotEmpty())""",
            self.port,
        )
        self.assertIn("val shouldClearPreparedAttachments = clearPreparedAttachments &&", self.port)
        self.assertIn("val retainMismatchedAttachmentState = result.message.attachmentBindings.isNotEmpty()", self.port)
        self.assertIn("confirmedAttachmentDeliveryMatchesRetainedAttachmentState(", self.port)
        self.assertIn("AttachmentIdentityKey(binding.sessionId, binding.operationToken, attachmentId)", self.port)
        self.assertIn("retainedKeys.toSet() == messageKeys.toSet()", self.port)
        self.assertIn("attachmentOperation = if (shouldClearPreparedAttachments)", self.port)
        self.assertIn("attachmentOperations = if (shouldClearPreparedAttachments)", self.port)
        self.assertIn("currentState.composer.attachmentOperation", self.port)
        self.assertIn("currentState.composer.attachmentOperations", self.port)
        self.assertLess(
            self.port.index("val shouldClearPreparedAttachments"),
            self.port.index("attachmentOperation = if (shouldClearPreparedAttachments)"),
        )
        self.assertIn("AttachmentDeliveryState.CONFIRMED", self.port)
        self.assertIn("result.attachmentDelivery?.draftRetention == AttachmentDraftRetention.CLEARED", self.port)
        self.assertIn("remoteReference == binding.remoteReference", self.port)

    def test_receipt_and_reference_invariants_reject_missing_duplicate_or_mismatched_data(self):
        self.assertIn('require(this.receipts.isNotEmpty()) { "attachment turn requires receipts" }', self.adapter)
        self.assertIn('"duplicate attachment identity in turn"', self.adapter)
        self.assertIn('"upload receipt operation mismatch"', self.adapter)
        self.assertIn('"upload receipt size mismatch"', self.adapter)
        self.assertIn('"upload receipt hash mismatch"', self.adapter)
        self.assertIn('"duplicate upload receipt identity"', self.adapter)
        self.assertIn('"upload receipt is not owned by delivery record"', self.adapter)
        self.assertIn('"turn reference operation mismatch"', self.adapter)
        self.assertIn('"turn reference identity mismatch"', self.adapter)
        self.assertIn('"confirmed delivery needs every upload receipt"', self.adapter)
        self.assertIn('"upload_receipt_invalid"', self.adapter)

    def test_fencing_rejects_stale_and_mismatched_delivery(self):
        self.assertIn("return ApplyResult.STALE_SESSION", self.port)
        self.assertIn("if (!owns(result))", self.port)
        self.assertIn("attachment send request operation does not match the intent", self.port)
        apply = self.port[self.port.index("override fun apply(result: HermesFeatureResult)"):self.port.index("currentState = when (result)")]
        self.assertIn("if (result is SendSucceeded &&", apply)
        self.assertIn("!isSafeAttachmentSendSuccess(result)", apply)
        self.assertIn("result.message.attachmentBindings.isEmpty() && hasAttachmentCustody()", apply)
        self.assertIn("return ApplyResult.REJECTED", apply)
        matches = self.port[
            self.port.index("private fun confirmedAttachmentDeliveryMatches"):
            self.port.index("private fun isSafeAttachmentSendSuccess")
        ]
        for invariant in (
            "delivery.operation != AttachmentOperation(fence.sessionId, operationToken)",
            "delivery.identities.size != message.attachmentBindings.size",
            "delivery.uploadReceipts.size != delivery.identities.size",
            "delivery.identities.map { it.key }.distinct().size",
            "delivery.uploadReceipts.map { it.identity.key }.distinct().size",
            "binding.attachmentId.isNullOrBlank() || binding.remoteReference.isNullOrBlank()",
            "receipt.remoteReference == binding.remoteReference",
        ):
            self.assertIn(invariant, matches)

    def test_duplicate_custody_and_draft_uncertainty_are_fail_closed(self):
        self.assertIn("AttachmentFailureCode.DUPLICATE_IDENTITY", self.adapter)
        self.assertIn("AttachmentDeliveryClaim.Existing", self.adapter)
        self.assertIn("deliveryStore.claim(draft.operation, identities, requestedClaimToken)", self.adapter)
        self.assertIn("deliveryStore.save(record, claimToken)", self.adapter)
        self.assertNotIn("sendClaimLock", self.adapter)
        self.assertIn("private fun sendLocked(request: AttachmentSendRequest)", self.adapter)
        self.assertIn("AttachmentFailureCode.UPLOAD_UNCERTAIN", self.adapter)
        self.assertIn("AttachmentFailureCode.TURN_UNCERTAIN", self.adapter)
        self.assertIn("draftStore.save(draft)", self.adapter)
        self.assertIn("draftStore.clearIfMatches(draft)", self.adapter)
        self.assertIn("AttachmentDraftRetention.PRESERVED", self.adapter)
        self.assertIn("AttachmentDraftRetention.CLEARED", self.adapter)

        self.assertIn("AttachmentFailureCode.DELIVERY_IN_FLIGHT", self.adapter)
        self.assertIn("draftRetention = AttachmentDraftRetention.UNKNOWN", self.adapter)
        self.assertIn("deliveryStore.release(draft.operation, identities, claimToken)", self.adapter)

    def test_store_claim_is_atomic_across_two_adapter_owners(self):
        self.assertIn("interface AttachmentDeliveryStore", self.adapter)
        self.assertIn("fun claim(", self.adapter)
        self.assertIn("sealed interface AttachmentDeliveryClaim", self.adapter)
        self.assertIn("private val claims = mutableMapOf<Key, String>()", self.adapter)
        self.assertIn("@Synchronized\n    override fun claim", self.adapter)
        self.assertIn("@Synchronized\n    override fun save", self.adapter)
        self.assertIn("@Synchronized\n    override fun release", self.adapter)

        store = StoreBoundaryModel()
        key = store.key("session", "operation", ("attachment",))
        self.assertEqual("acquired", store.claim(key, "adapter-a"))
        self.assertEqual("in_flight", store.claim(key, "adapter-b"))
        self.assertFalse(store.release(key, "adapter-b"))
        self.assertEqual("in_flight", store.claim(key, "adapter-b"))
        with self.assertRaises(ValueError):
            store.save(key, "adapter-b", "confirmed")
        store.save(key, "adapter-a", "uncertain")
        self.assertEqual("existing", store.claim(key, "adapter-b"))

    def test_confirmed_retention_update_is_durable_and_fail_closed(self):
        self.assertIn(
            "fun markConfirmedDraftRetentionCleared(record: AttachmentDeliveryRecord): Boolean",
            self.adapter,
        )
        self.assertIn(
            "@Synchronized\n    override fun markConfirmedDraftRetentionCleared",
            self.adapter,
        )
        self.assertIn("deliveryStore.markConfirmedDraftRetentionCleared(confirmedRecord)", self.adapter)
        self.assertIn("if (!draftCleared) return persisted", self.adapter)
        self.assertIn("if (!retentionUpdated) return persisted", self.adapter)
        self.assertIn("sameTurnReference(existing.turnReference, record.turnReference)", self.adapter)
        self.assertIn("existing.draftRetention != AttachmentDraftRetention.PRESERVED", self.adapter)

        store = StoreBoundaryModel()
        key = store.key("session", "operation", ("attachment",))
        record = {
            "operation": "operation",
            "identities": ("attachment",),
            "state": "CONFIRMED",
            "failureCode": None,
            "uploadReceipts": ("receipt",),
            "turnReference": "turn",
            "draftRetention": "PRESERVED",
        }
        self.assertEqual("acquired", store.claim(key, "adapter-a"))
        store.save(key, "adapter-a", record)

        self.assertEqual(
            ("CONFIRMED", "PRESERVED"),
            store.complete_confirmed_delivery(key, record, draft_cleared=False),
        )
        self.assertEqual("PRESERVED", store.load(key)["draftRetention"])

        store.retention_update_error = RuntimeError("retention update failed")
        self.assertEqual(
            ("CONFIRMED", "PRESERVED"),
            store.complete_confirmed_delivery(key, record, draft_cleared=True),
        )
        self.assertEqual("PRESERVED", store.load(key)["draftRetention"])
        store.retention_update_error = None

        mismatched = dict(record)
        mismatched["turnReference"] = "different-turn"
        self.assertEqual(
            ("CONFIRMED", "PRESERVED"),
            store.complete_confirmed_delivery(key, mismatched, draft_cleared=True),
        )
        self.assertEqual("PRESERVED", store.load(key)["draftRetention"])

        self.assertEqual(
            ("CONFIRMED", "CLEARED"),
            store.complete_confirmed_delivery(key, record, draft_cleared=True),
        )
        self.assertEqual("CLEARED", store.load(key)["draftRetention"])
        self.assertEqual("existing", store.claim(key, "adapter-b"))
        self.assertEqual("CLEARED", store.load(key)["draftRetention"])

    def test_state_carries_multiple_operation_bindings_without_fabricating_reference(self):
        self.assertIn("val attachmentOperations: List<AttachmentOperationBinding>", self.state)
        self.assertIn("remoteReference requires attachmentId", self.state)
        self.assertIn("val clearPreparedAttachments = result.message.attachmentBindings.isEmpty() ||", self.port)
        self.assertIn("val shouldClearPreparedAttachments = clearPreparedAttachments &&", self.port)
        self.assertIn("if (result is SendSucceeded &&", self.port)
        self.assertIn("!isSafeAttachmentSendSuccess(result)", self.port)
        self.assertIn("result.message.attachmentBindings.isEmpty() && hasAttachmentCustody()", self.port)
        self.assertIn("return ApplyResult.REJECTED", self.port)
        self.assertIn("private fun confirmedAttachmentDeliveryMatches", self.port)
        self.assertIn("private fun isSafeAttachmentSendSuccess", self.port)
        self.assertIn("attachmentOperation = currentState.composer.attachmentOperation", self.port)
        self.assertIn("attachmentOperations = currentState.composer.attachmentOperations", self.port)


if __name__ == "__main__":
    unittest.main()