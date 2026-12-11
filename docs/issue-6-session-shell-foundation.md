# Issue #6 session and shell foundation

This document defines the narrow contract-only foundation for Android CLI/TUI
parity with the Hermes WebUI. It defines shared identity and ownership seams;
it does not implement a CLI, TUI, REPL, PTY, terminal API, profile/workspace
mutation, or a second runtime.

## Scope and boundary

The Android shell is a JSON-RPC adapter over the pinned WebUI REST/SSE
surface. It is not an upstream CLI/TUI transport and must not claim full CLI or
TUI parity. The current boundary is `partial`: Android exposes the WebUI-backed
session shell and its lifecycle/recovery projection, while a real Android CLI
or TUI process, PTY, resize, stdin, and terminal gateway remain future work.

The adapter consumes server-owned session and stream state. It does not invent
identity fields from local labels, prompt text, cached defaults, or a previous
request. Missing authoritative identity is represented as missing or uncertain,
not silently replaced with a guessed value.

## Canonical session identity

A session is identified by the server's exact nonblank `session_id`. The same
value is used as:

- the stored session key returned by `session.create`, `session.resume`, and
  the WebUI session API;
- the Android projection's `session_id` and `stored_session_id`;
- the profile/workspace owner for the session;
- the namespace for session SSE events, prompts, drafts, interruption, and
  recovery.

`stored_session_id` is a projection alias for the server session identifier; it
is not a second identity. A client may retain it for reconnect, but may only
resume the exact server id. A blank or absent server id is not converted into a
local id. An explicit `session_id: null` remains `null`, even when a legacy `id`
is also present; only an omitted `session_id` may use that legacy id for
compatibility.

`profile` and `workspace` are server-authoritative session fields. The gateway
forwards explicitly supplied creation values to `/api/session/new` and returns
the values observed in the server session projection. A missing `profile` is
not a request to switch profiles; the projection uses the server's documented
`default` only for the compatibility response when the server omitted the
field. A missing `workspace` remains `null`/absent and is not replaced with the
Android process directory, WebView directory, or a previous session's path.

Workspace inheritance is explicit. `workspace_inherited_from_prev_session` is
forwarded only when the caller sets it to `true`, together with the explicit
`prev_session_id`/workspace policy. No client-side inference is allowed.

The same profile/workspace/session tuple must be visible to both WebUI and
Android shell surfaces. This foundation does not add profile or workspace
mutation; future mutation routes must return a new server-authoritative
projection before a caller treats the change as committed.

## Server-authoritative missing-field semantics

The following rules apply to all projections and recovery decisions:

1. Preserve a server value exactly when present, including an explicit empty or
   `null` value where the route defines one.
2. Do not use `or`-style local fallback to turn a missing session id,
   workspace, stream owner, run owner, or recovery cursor into a different
   identity.
3. `profile` may be displayed as `default` only when the compatibility
   projection has no server profile, and that display value is not evidence of
   a profile mutation or a different profile owner.
4. `stream_id`, `run_id`, `mirror_token`, and execution generation are
   ownership material. Missing required fields make the operation unavailable
   or delivery-uncertain; they never authorize borrowing a value from a newer
   stream, another session, or a local cache.
5. An absent active stream pointer is not proof that a nonterminal journal ended.
   The existing journal and recovery checks remain authoritative for duplicate
   submission and interruption custody.

## Lifecycle, stream, SSE, and recovery ownership

The gateway has one session-wide SSE owner and one per-turn stream owner. The
session-wide owner is installed by `session.create` or `session.resume` before
the RPC result is reported. A newer session request retires the previous
session owner and its per-turn owners in one fenced ownership transaction.

Every per-turn stream is claimed by the existing stream owner map and cursor
journal. A stream event is delivered only while its subscription token and
session request fence are current. `stream.ack` advances only the currently
owned opaque event cursor. A stale worker cannot write an event, answer a
prompt, or replace a newer session owner.

SSE lifecycle behavior is therefore:

- startup: install the session SSE owner, then claim/start the active turn
  stream if the server reports one;
- interruption: cancel only the exact caller-provided `session_id` and
  `stream_id`; a lost or changed pointer remains delivery-uncertain;
- reconnect: resume the exact stored session and use the server journal cursor
  when it owns the active stream;
- recovery: re-read the server session and pending prompts, retain exact
  prompt/stream ownership, and never auto-submit an uncertain operation;
- failure: return an explicit fenced, unsupported, stale-owner, or
  delivery-uncertain result rather than reporting a clean ready/running state.

`session.create`, `session.resume`, `session.close`, `session.interrupt`,
`prompt.submit`, and `stream.ack` remain the existing gateway ownership
surface. This contract does not add another stream/recovery manager.

## Shell descriptors

Android has two distinct shell concepts and they must never be presented as
one capability:

| Shell kind | Meaning | Contract status |
|---|---|---|
| `system` | Android `/system/bin/sh` plus the device's Toybox commands, used by the existing terminal boundary. | `partial`; command availability and filesystem access are device/runtime dependent. |
| `hermes_user_space` | The bundled Hermes runtime environment with the active `HERMES_HOME`, profile state, WebUI session state, and pinned runtime payload. | `partial`; the current Android entry point is WebUI-backed and does not launch a second shell or a real TUI process. |

Any future status/descriptor row may expose only sanitized, non-secret fields:
`shell_kind`, `state`, `runtime_id`/payload id, capability state, and a stable
reason code. It must not expose cookies, authorization values, provider
secrets, command contents, full environment variables, or arbitrary user input.
A descriptor/status row is not proof that a process, PTY, CLI, or TUI is ready.

The current `HERMES_HOME` and profile state remain assembled by the existing
runtime environment. This slice does not change `RuntimeEnv`, `HermesRuntime`,
service process ownership, or launch a second shell.

## Explicit partial CLI/TUI boundary

This foundation is complete only as a source/API contract. It does not claim:

- a bundled `hermes --tui` or `hermes --cli` executable path;
- a real TTY/PTY, stdin, resize, process-group, Ctrl-C, Android Back, or
  terminal reconnect implementation;
- `/api/terminal` support or parity with desktop terminal panes;
- provider/settings/memory/skills/package/MCP/browser/migration/toolchain
  behavior;
- Android, Gradle, Kotlin, APK, CI, container, ADB, emulator, or device
  acceptance.

Those capabilities require a separately versioned toolchain/runtime contract
and a separate lifecycle implementation. Until then, `cli_tui: partial` and
`terminal: partial` are the truthful Android capability declarations.

## Verification boundary

The focused evidence for this document is the existing gateway source contract,
its focused Python tests and compilation, optional JavaScript syntax checks only
when JavaScript changes, and `git diff --check`. Android/APK/CI/device claims
are intentionally outside this foundation.
