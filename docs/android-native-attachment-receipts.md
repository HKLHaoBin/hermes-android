# Android native attachment receipts (v1)

This is the **upload** boundary for a future `AttachmentTransport`, not turn
admission. `stage_android_webui.py` inserts two exact POST cases into the
archived WebUI before staging the existing import patch. The hook pins the
unmodified server and routes at `21426ee7ffcd620f5e9d53401ee21c4c6dbb9c9d`;
update these pins only after checking auth, CSRF, dispatch and storage again.
The later Android security patch remains separate. No WebSocket gateway,
legacy upload, workspace import, chat route or launcher is enabled by this.

## Bindings for the later native caller

Use the existing authenticated Android loopback server, its exact Host and
HTTP Origin (127.0.0.1 with the actual port), session cookie, active profile
and X-Hermes-CSRF-Token, as for native authenticated writes. Use one exact
Content-Length, one Content-Type, no transfer or content encoding, no query,
redirects or retries. Never log headers, operation tokens or file contents.
The server requires Android mode, real session CSRF verification even for
non-browser clients, an existing session visible to the active profile and
anchored storage. A different cookie cannot spend an admission.

1. `AttachmentTransport.preflight(operation, attachments)` → POST
   `/api/android/attachments/preflight`, UTF-8 `application/json` (optional
   literal `; charset=utf-8`), at most 65,536 bytes and within MAX_UPLOAD_BYTES.
   Exactly `session_id`, `operation_token`, `attachments` (ordered array of
   1–20 distinct canonical envelopes). HTTP 200 adds `status: supported` to
   those fields. Compare the entire operation and ordered list, not just the
   status. Admission is in memory for 300 seconds, up to 128 operations,
   including consumed entries until expiry. No files written by preflight.
2. `AttachmentTransport.upload(operation, prepared)` → POST
   `/api/android/attachments/upload` once per admitted member. Use
   `multipart/form-data; boundary=B` with an unquoted 16–70 character ASCII
   alphanumeric, underscore or hyphen boundary. Choose B so `--B` occurs
   nowhere in the parts. CRLF throughout, no preamble or epilogue. In order:
   `session_id`, `operation_token` (raw UTF-8), `envelope` (UTF-8 JSON of the
   matching `PreparedAttachment.envelope`), `file` (`PreparedAttachment.bytes()`
   unchanged). Each part starts with `--B` and a CRLF, then exactly
   `Content-Disposition: form-data; name="FIELD"`. Only the file appends
   `; filename="attachment"` and a second header `Content-Type: application/octet-stream`.
   End headers with a blank line; terminate each part with CRLF; finish with
   `--B--` and CRLF. Non-file parts at most 6,144 bytes each including headers
   and framing between markers. Total overhead at most 8,192 bytes.
3. HTTP 200 `status: confirmed` carries `session_id`, `operation_token`,
   `envelope`, `confirmed_size`, `confirmed_sha256`, `remote_reference`.
   Require exact echo and equality to the prepared identity, size and hash;
   map to `AttachmentUploadReceipt(operation, identity, remoteReference,
   confirmedSize, confirmedSha256)`. The opaque reference is `a1-` followed
   by 64 lowercase hex characters. It is not a path, bearer grant or turn ID.
   Never synthesize it, accept a legacy response, or send it to chat as a path.

## Admission and custody

Each envelope contains only integer `schema_version` 1, exact `session_id`
(up to 120 ASCII letters, digits, hyphens or underscores, also subject to
WebUI session rules), exact `operation_token` (up to 256 UTF-8 bytes),
`filename` and `mime` (each up to 255 UTF-8 bytes), integer `size` from zero
through min(20,000,000, MAX_UPLOAD_BYTES minus 8,192), and `attachment_id`
equal to `sha256` (64 lowercase hex of decoded bytes). Strings are printable,
nonempty, without edge whitespace. No path separators, colon or dot segments
in filenames. No duplicate JSON keys, coerced numbers, extra fields, repeated
identities or truncated lists. The caller must use a fresh operation per send.

The server consumes each admitted member under lock before exclusive create
in the default session inbox under the trusted WebUI state directory. The
leaf is derived from session, operation and digest, never the display name.
No directory override, alias, archive expansion, collision suffix or overwrite.
Confirmation requires matching incoming bytes and an anchored same-file
readback after flush and sync, with scope rechecked. This proves bytes at
verification time only. It does not guarantee later retention or consumption.

Service denials are `rejected` (400/403/404/409/413) or `unsupported` (503).
An ambiguous write is `uncertain` (500); partial files may remain. Outer
server auth/CSRF failures retain their own response shapes. Never infer success
from an unknown response, timeout or missing receipt. Preserve draft and
uncertainty; no automatic replay, cleanup by pathname or recovery from a client
claim. Restart loses admission; existing destinations remain conflicts.
`submitTurn` still needs separate server-side resolution, byte revalidation and
proof binding the exact operation and attachment set. Upload does not clear a
draft, prove provider delivery or establish launcher reachability.

Run `python -B scripts/test_android_attachment_receipts.py` with
`HERMES_WEBUI_SOURCE` pointing to the pristine pinned source. The test stages
a disposable subset and executes its POST dispatcher and receipt module with
synthetic request, auth and profile fixtures. On Windows the positive cases
simulate availability of descriptor-relative I/O and use the pinned helpers'
portable branch in the temporary directory only. They do not establish Android
filesystem race behavior; production rejects missing anchored I/O.
