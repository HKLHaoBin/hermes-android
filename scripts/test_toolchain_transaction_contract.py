"""Offline tests for the in-memory toolchain transaction contract."""
from __future__ import annotations

import unittest

from toolchain_transaction_contract import (
    PHASE_ORDER,
    Phase,
    TransactionResult,
    VersionedSelection,
    run_transaction,
)


class ToolchainTransactionTests(unittest.TestCase):
    def setUp(self):
        self.prior = VersionedSelection(7, {"package": "bash", "sha256": "a" * 64})
        self.candidate = VersionedSelection(8, {"package": "bash", "sha256": "b" * 64})

    def test_success_runs_the_versioned_phases_in_order(self):
        result = run_transaction(self.prior, self.candidate)
        self.assertIsInstance(result, TransactionResult)
        self.assertTrue(result.success)
        self.assertFalse(result.recovery_required)
        self.assertEqual(result.selection, self.candidate)
        self.assertEqual(result.prior_selection, self.prior)
        self.assertEqual(result.phase_history, PHASE_ORDER)

    def test_validation_requires_the_next_selection_version(self):
        skipped = VersionedSelection(9, {"package": "bash"})
        result = run_transaction(self.prior, skipped)
        self.assertFalse(result.success)
        self.assertEqual(result.error.code, "version-conflict")
        self.assertEqual(result.selection, self.prior)
        self.assertFalse(result.recovery_required)
        self.assertEqual(result.phase_history, (Phase.VALIDATE, Phase.CLEANUP))

    def test_failure_before_commit_preserves_the_prior_selection(self):
        result = run_transaction(self.prior, self.candidate, fail_at=Phase.VERIFY)
        self.assertFalse(result.success)
        self.assertEqual(result.error.phase, Phase.VERIFY)
        self.assertEqual(result.selection, self.prior)
        self.assertEqual(result.prior_selection, self.prior)
        self.assertFalse(result.rollback_attempted)
        self.assertFalse(result.rollback_succeeded)
        self.assertIn(Phase.CLEANUP, result.phase_history)
        self.assertLess(
            result.phase_history.index(Phase.VERIFY),
            result.phase_history.index(Phase.CLEANUP),
        )

    def test_failure_after_commit_rolls_back_to_the_snapshot(self):
        result = run_transaction(self.prior, self.candidate, fail_at=Phase.COMPLETE)
        self.assertFalse(result.success)
        self.assertEqual(result.error.phase, Phase.COMPLETE)
        self.assertEqual(result.selection, self.prior)
        self.assertTrue(result.rollback_attempted)
        self.assertTrue(result.rollback_succeeded)
        self.assertFalse(result.recovery_required)

    def test_unavailable_rollback_requires_recovery_and_does_not_claim_prior(self):
        result = run_transaction(
            self.prior,
            self.candidate,
            fail_at=Phase.COMPLETE,
            rollback_succeeds=False,
        )
        self.assertFalse(result.success)
        self.assertTrue(result.rollback_attempted)
        self.assertFalse(result.rollback_succeeded)
        self.assertTrue(result.recovery_required)
        self.assertIsNone(result.selection)
        self.assertEqual(result.prior_selection, self.prior)
        self.assertEqual(result.error.code, "rollback-failed")

    def test_phase_names_are_stable_and_adapter_free(self):
        self.assertEqual(
            tuple(phase.value for phase in PHASE_ORDER),
            ("validate", "stage", "verify", "prepare", "commit", "complete", "cleanup"),
        )
        result = run_transaction(self.prior, self.candidate, fail_at="cleanup")
        self.assertEqual(result.error.phase, Phase.CLEANUP)
        self.assertEqual(result.selection, self.prior)
        self.assertEqual(result.phase_history.count(Phase.CLEANUP), 1)

    def test_result_does_not_expose_mutable_selection_state(self):
        candidate = VersionedSelection(8, {"package": "bash", "nested": {"x": 1}})
        result = run_transaction(self.prior, candidate)
        returned = result.selection.to_dict()
        returned["nested"]["x"] = 99
        self.assertEqual(result.selection.to_dict()["nested"]["x"], 1)
        with self.assertRaises(TypeError):
            result.selection.values["nested"]["x"] = 99


if __name__ == "__main__":
    unittest.main()
