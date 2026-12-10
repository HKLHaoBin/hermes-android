# Hermes selective transfer contract

This document defines the foundation-only file contract for Issue #11. It is pure data and orchestration code: it does not read live WebUI state, credentials, workspaces, cloud storage, the JobLedger, or an Android device.

## Package shape

A package is canonical UTF-8 JSON with exactly two top-level members: `manifest` and `sections`. Object keys are sorted and JSON uses compact separators. The canonical bytes are the bytes hashed by the manifest.

The manifest contains:

- `format`: `{ "name": "hermes-selective-transfer", "version": 1 }`.
- `producer`: product, producer version, and build identity.
- `runtime`: runtime ID, runtime version, and platform.
- `capabilities`: sorted capability strings.
- `selection`: requested section IDs, selected section IDs, and the dependency closure.
- `sections`: one entry per selected section, with independent schema version, dependencies, byte size, and SHA-256 of canonical section data.
- `payload`: canonical payload byte size and SHA-256.
- `secret_policy`: `encrypted` is always false in this slice; the policy is `strip` or `reject`, with deterministic paths stripped during export.

The format version and each section schema version are independent. Unknown future versions are rejected; downgrades are rejected unless a later contract explicitly adds a migration.

## Stable section registry

The registry currently defines schema version 1 for:

- `profiles`
- `provider_model_settings` (depends on `profiles`; values may contain secret references only)
- `sessions` (depends on `profiles`)
- `drafts` (depends on `profiles`)
- `memory` (depends on `profiles`)
- `user_project_config` (depends on `profiles`)
- `skills_plugins_mcp` (depends on `profiles`)
- `workspace_metadata` (depends on `user_project_config`)
- `attachment_references` (depends on `workspace_metadata`)

Selection is deterministic. Requested IDs are sorted, dependencies are visited in sorted order, and the resulting selected list is topological. Missing IDs and dependency cycles produce an unsupported plan; no adapter is called.

## Secret boundary

Secret export is excluded by default. Keys and values matching API keys, tokens, cookies, authorization/auth headers, passwords, credentials, private/signing keys, keystore values, and `.env`/keystore paths are stripped by the default `strip` policy. `reject` raises a contract error instead. A secret reference is the only retained representation, for example:

```json
{"api_key": {"secret_ref": "profile/default/provider/openai"}}
```

The reference itself is not a credential. Encrypted secret export is not implemented by this foundation slice and `encrypted: true` is invalid.

## Conflict preview

`preview_conflicts` is pure and read-only. It compares stable record IDs and returns only these outcomes:

- `create`: incoming record is absent locally;
- `unchanged`: canonical records are identical;
- `skip`: caller explicitly skipped the section;
- `conflict`: records differ; replacement is never implicit;
- `unsupported`: no compatible store or schema is available;
- `invalid`: package or record data is invalid.

The preview never mutates input mappings or stores. Restore must receive a non-blocking preview before staging.

## Restore transaction and recovery

The generic store contract is:

`validate -> stage -> verify -> prepare -> commit -> complete -> cleanup`

Each selected section is snapshotted before staging. A failure invokes rollback with the previous snapshot and reports whether the previous state was preserved. If rollback cannot establish the previous state, the result is `recovery_required` and a recovery record remains available. `FakeSectionStore` and `FailureInjector` provide deterministic contract fixtures; they are not live Android adapters.

## Migration registry

`MigrationRegistry` registers explicit adjacent forward migrations for the format and for each section. A migration receives JSON data and must return JSON data. Missing steps, unknown future versions, unsupported sections, and downgrades fail explicitly. No implicit shape conversion is performed.

## Scope boundary

This contract does not implement live profile/session/memory/workspace adapters, credentials, cloud backup, network upload, payload updates, JobLedger export, scheduler integration, Gradle/Kotlin changes, APK generation, ADB, or device acceptance.
