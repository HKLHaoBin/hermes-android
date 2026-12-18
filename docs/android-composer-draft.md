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
  persisted.
- A non-empty draft is restored into the existing composer after recreation.
  Restoration only sets the composer value; it never calls Send, upload, or
  replay a message.
- An explicit empty edit clears the stored draft, so empty drafts stay empty
  after relaunch.
- A confirmed cleared send clears the stored draft; retained/uncertain sends
  keep it, unchanged from the attachment delivery contract.
- Replacing the session or adopting a created session hands the composer owner to
  the successor owner without erasing the process-level draft. The successor
  adopts the persisted pre-session/first-admission draft, so it is never lost
  during owner replacement and is never carried into a different existing session.
- Switching from one known session to another, or explicitly replacing the
  session, clears the prior stored draft before the successor owner reads it. A
  draft is never carried into a different session.
- Drafts larger than the 1 MiB UTF-8 custody bound are not retained; the
  previously stored value is cleared atomically instead of restoring stale
  text. Persistence failures never block typing or send behavior.

## Verification boundary

`scripts/test_issue123_composer_draft_persistence.py` is a source/contract
regression with a small lifecycle model. Kotlin/Gradle compilation, Actions,
APK packaging, ADB/device force-stop acceptance, and live provider turns are
not run by this slice and remain unverified.
