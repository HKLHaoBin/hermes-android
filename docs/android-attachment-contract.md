# Android attachment contract foundation

Issue #12 is a narrow WebUI gateway contract. This slice adds no provider,
native URI store, background uploader, job ledger, cloud migration, or device
acceptance path.

## Canonical envelope

The gateway and Android WebUI use schema version `1`. Every attachment-bearing
operation is bound to nonblank `session_id` and `operation_token` values. The
canonical metadata envelope is:

```json
{
  "schema_version": 1,
  "attachment_id": "<lowercase sha256 hex>",
  "session_id": "<nonblank session id>",
  "operation_token": "<nonblank operation token>",
  "filename": "<filename>",
  "mime": "<mime type>",
  "size": 0,
  "sha256": "<lowercase sha256 hex>"
}
```

`attachment_id` is the exact lowercase SHA-256 digest of the decoded
attachment bytes. `size` is the decoded byte length, not the base64 string
length or the browser-reported file size. `attachment_id` and `sha256` must be
the same 64-character lowercase hexadecimal value. The envelope's session and
operation values must exactly match the surrounding operation.

The gateway rejects malformed envelopes, cross-session or cross-operation
reuse, and duplicate `(session_id, operation_token, attachment_id)` identities
before chat admission. Draft readback compares the complete canonical file
metadata and operation token with what was saved.

## Admission and custody

Attachment capability is checked before upload and checked again immediately
before `/api/chat/start` or `/api/chat/steer`. The current pinned WebUI source
has no authoritative attachment capability/upload response contract: its legacy
`/api/upload` response contains only path/filename/mime/size metadata. The
adapter therefore does **not** infer support from that response and fails
closed with `attachment_capability_unavailable`, `delivery_uncertain: false`.
The draft remains authoritative and is not cleared on this rejection. The
server owner must define the exact capability preflight and upload response
before the guard can be replaced with a successful upload path.

An attachment-bearing active-stream conflict is not converted into a text-only
steer. The gateway rejects the conflict without attempting `/api/chat/steer`.

The WebUI persists the same envelope in the draft and local uncertain queue.
Reconnect/restoration marks the exact-token row uncertain; it does not
automatically upload, submit, or retry it. A user-visible explicit retry is a
separate action after the server state has been checked.

## Verification boundary

The permitted evidence for this foundation is source/contract evidence only:
Python gateway tests and compilation, the focused Issue #10 handoff Node tests
and syntax check, and `git diff --check`. Gradle/Kotlin/Android/APK/CI/ADB,
emulator, device, provider, and browser acceptance tests are outside this
slice.
