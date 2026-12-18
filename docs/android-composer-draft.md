# Native composer draft persistence

An unsent plain-text draft typed into the native Compose composer survives
Activity/process recreation, including force-stop and relaunch, without being
sent automatically.

## Draft policy

- The native composer has one draft owned by the current composer owner (the
  selected session's owner or the unbound pre-session composer).
- Accepted edits are written synchronously to an app-private, non-backed-up
  file (`noBackupFilesDir`) through a staged `fsync` and atomic rename. Only
  the draft text is stored; no URI, file bytes, cookie, token, or credential is
  persisted. The persistence seam returns STORED, REJECTED (oversized) or
  FAILED instead of silently swallowing write failures.
- A process-wide `ComposerDraftSession` is the authoritative handoff copy for all
  composer owners. An accepted edit's newest value is retained in that session
  even when the durable write failed, so a non-destructive owner release cannot
  lose it or fall back to an older disk value. A failed durable write also erases
  stale older bytes best-effort so a later process cannot restore them.
- A non-empty draft is restored into the existing composer after recreation.
  Restoration only sets the composer value; it never calls Send, upload, or
  replay a message.
- An explicit empty edit clears the stored draft, so empty drafts stay empty
  after relaunch.
- A confirmed cleared send clears the stored draft; retained/uncertain sends
  keep it, unchanged from the attachment delivery contract.
- A clear whose durable write fails is fail-closed: the process-level session
  records a cleared tombstone and every successor still reads empty rather than
  the stale persisted draft. The native store also verifies an atomic empty
  publication and falls back to unlinking stale state, so a relaunch does not
  restore sent text or a previous session's draft when the filesystem allows
  cleanup.
- Replacing the session or adopting a created session hands the composer owner to
  the successor owner without erasing the process-level draft. The successor
  adopts the persisted pre-session/first-admission draft, so it is never lost
  during owner replacement and is never carried into a different existing session.
- Switching from one known session to another, or explicitly replacing the
  session, clears the prior stored draft before the successor owner reads it. A
  draft is never carried into a different session.
- Drafts larger than the 1 MiB UTF-8 custody bound are rejected and not retained;
  the previously stored value is cleared atomically instead of restoring stale
  text. Persistence failures never block typing or send behavior.

## Verification boundary

`scripts/test_issue123_composer_draft_persistence.py` is a source/contract
regression with a small lifecycle model. Kotlin/Gradle compilation, Actions,
APK packaging, ADB/device force-stop acceptance, and live provider turns are
not run by this slice and remain unverified.
