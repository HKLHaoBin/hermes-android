# Issue #36 native attachment capability adapter

This slice defines the typed native port for a later Compose composer. It does
not add a Compose screen, an import button, model picker, sidebar, dashboard,
provider credentials, or live runtime wiring.

## Typed contract

`AttachmentOperation` retains the exact nonblank `sessionId` and
`operationToken`. `AndroidContentUriReader` reads metadata and bytes only from
an Android `content://` URI; it never guesses a filesystem path. The byte
stream, not a provider-reported size, determines the canonical size and
lowercase SHA-256. A declared provider size must agree with the bytes.

`AttachmentEnvelope` is schema version 1 and contains `attachment_id`,
`session_id`, `operation_token`, filename, MIME, size, and SHA-256.
`attachment_id` is the SHA-256 digest. `AttachmentIdentityKey` is the exact
duplicate key `(session_id, operation_token, attachment_id)`.

`AttachmentTransport` is deliberately typed and has three separate gates:

1. capability preflight;
2. upload with an `AttachmentUploadReceipt` containing the exact identity,
   confirmed size, digest, and remote reference;
3. turn submission with an `AttachmentTurnReference`.

No method returns success without these receipts. The adapter does not infer
capability from an old upload response and has no empty-success fallback.

## Delivery and draft custody

Delivery is one of `unsupported`, `rejected`, `uncertain`, or `confirmed`.
Unsupported and rejected outcomes preserve the draft. A failed draft save is a
rejection with `draft_save_failed`; it is never reported as delivered. The
draft is compare-and-cleared only after a confirmed turn reference, and a clear
failure leaves it preserved.

The `AttachmentDeliveryStore` is the durable custody boundary. Existing
records are returned before preflight or upload. Therefore an `uncertain`
record is not automatically resent after reconnect or a repeated composer
call. Explicit reconciliation may inspect the exact operation and identity;
this adapter does not invent that action.

## Verification boundary

`scripts/test_android_attachment_adapter_contract.py` performs source checks and
a deterministic fake-runtime test for exact hash/size rules, duplicate
identity, draft preservation, and no automatic resend after uncertainty.
It does not run Gradle, Kotlin/Android runtime, live gateway upload, model
consumption, Actions/APK, or device acceptance. Those layers remain
unverified.