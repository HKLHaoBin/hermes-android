# Android component manager foundation

Issue #8 foundation slice: a profile-scoped, metadata-only contract for `skill`, `plugin`, `mcp`, and `provider` components. The implementation deliberately stops before downloads, archive extraction, activation, process launch, runtime integration, UI, CLI/TUI, migration, scheduling, and device acceptance.

## Manifest

The versioned JSON contract is `docs/android-component-manifest.schema.json`. A manifest is bound to exactly one `profile_id` and declares:

- identity (`id`, semver-like `version`, `kind`) and dependencies;
- ABI, minimum API level, libc and toolchain capability requirements;
- permission and network host/port/TLS requirements;
- relative file scopes only; absolute paths, drive prefixes, traversal segments and symlink targets are rejected;
- secret references only, using `secret-ref:<name>` identifiers. Secret values never appear in manifests, metadata, diagnostics or audit events.

The schema version is `1`. Unknown or invalid values are rejected rather than silently normalized.

## Registry and lifecycle

`ComponentStore` stores only JSON metadata under:

`<app filesDir>/profiles/<profile_id>/components/components.json`

The profile directory is canonicalized below the application-private root. Every write serializes a complete document through Android `AtomicFile`. A failed write calls `failWrite` and leaves the prior committed metadata authoritative. Registration and transitions are profile-scoped.

Each record has a monotonically increasing `generation`. A transition is a compare-and-set operation: the caller supplies the generation it read, and a stale generation returns no update. Lifecycle states are:

`declared -> preflighting -> ready | blocked | failed`

`ready`, `blocked`, `failed`, and `disabled` can be explicitly re-preflighted or disabled according to the lifecycle table in `ComponentLifecycle.kt`; `removed` is terminal. No lifecycle operation activates a component.

## Dependency and preflight contract

`ComponentDependencyChecks` reports missing dependencies, incompatible version constraints, duplicate IDs/versions and dependency cycles. It does not resolve, fetch, or install dependencies.

`ComponentPreflight` consumes an `CapabilitySnapshot` supplied by the Issue #5 boundary. The snapshot is a value contract, not a capability probe. Checks cover profile identity, ABI, API level, libc, toolchain capabilities, permissions, network hosts/ports/TLS, file scopes, dependency closure, traversal and symlink policy. Unsupported outcomes use stable `ComponentReasonCode` values and bounded remediation text.

## Diagnostics and audit

`ComponentDiagnostics` is an allow-listed redacted view. `ComponentAuditLog` is bounded to 128 events by default (maximum 1024) and records only profile/component identifiers, action, outcome and stable reason codes. It excludes descriptions, paths, URLs, secret values, exception text and user payloads.

## Verification boundary

Permitted checks for this slice are Python contract/source tests, Python compilation and `git diff --check`. Android/Gradle compilation, APK creation, CI/container checks, ADB, emulator and device tests are outside this foundation contract.
