# Issue #5 Android toolchain foundation

This document defines the small, side-effect-free foundation for versioned Android toolchain selection. It is a contract surface, not a shipping toolchain manager.

## Included foundation

- `ToolchainSelectionPolicy.java` validates values decoded from selection JSON without depending on Android classes. It accepts only the exact canonical schema-version text token `"1"` (never numeric `1`, `1.0`, booleans, whitespace, other text, or coercions), canonical non-empty text without whitespace or control characters, and lowercase 64-character SHA-256 values.
- `scripts/toolchain_source_lock.py` validates an already-observed source-lock snapshot offline. It checks the lock shape, signed-source observation, fingerprint, source sizes and hashes, repository identity, package artifact identity, package sizes and hashes, dependency closure, and cycles. It returns typed values on success and deterministic typed diagnostics with locked/observed values where applicable on failure. It does not fetch, invoke a verifier, generate a catalog, or replace output.
- `scripts/toolchain_transaction_contract.py` models the in-memory versioned phase contract: `validate -> stage -> verify -> prepare -> commit -> complete -> cleanup`. It preserves the prior-selection snapshot on failures and marks `recovery_required` when rollback cannot establish that prior state. It has no Android, process, network, or real-filesystem dependency.
- `docs/android-toolchain-selection.schema.json` records the canonical selection envelope for future adapters.

## Explicitly deferred

This foundation does **not** ship or claim a catalog/source lock, package installation, update, removal, rollback, runtime `PATH`/library environment, artifact fetching, Android runtime integration, or device acceptance. Those require separately reviewed contracts and verified source/artifact inputs. No reported stale hash is treated as a current fact here.

The foundation also does not import or port a toolchain manager, generated `catalog.json`, fetch scripts, payload/smoke integration, JobLedger, HermesService, HermesRuntime, RuntimeEnv, AssetServer, or current-main scheduler/device contracts.

## Workflow boundary

The build workflow registers only the offline Python source-lock and transaction-contract tests plus the dependency-free `javac` selection-policy test. It does not generate a live catalog, download an artifact, install a tool, or run an install smoke test.

## Future adapter obligations

A later implementation may bind these pure contracts to Android storage and source/artifact systems, but must preserve the exact identity checks, phase ordering, prior-state custody, fail-closed diagnostics, and explicit recovery-required outcome. Such work is outside this foundation and must not be inferred from the test fixtures.
