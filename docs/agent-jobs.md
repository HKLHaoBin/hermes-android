# Durable Agent jobs

Issue #10 adds a durable Agent-job layer without creating a second ledger. `JobLedger` remains the only SQLite state machine. Runtime lifecycle records use profile `android-runtime`; Agent jobs use profile `default` and are owned by `AgentJobCoordinator`.

## Ownership

- `HermesService` owns the long-lived Hermes runtime process and its runtime lifecycle record.
- `AgentJobCoordinator` owns Agent queue selection, schedule alarms, worker lease, heartbeat, cancellation, pause/resume, and recovery.
- The coordinator worker is single-threaded and has a durable `worker_id`. Running jobs refresh `heartbeat_at` through the revision-guarded `JobLedger.heartbeat()` API.
- Agent prompt payloads are stored as app-private JSON files under `files/agent-jobs/`; the ledger stores only metadata and the payload reference.
- Local ledger/payload/alarm mutations and worker-generation invalidation share the coordinator gate. HTTP work uses a captured runtime snapshot without holding that gate.
- STOP, RESTART, job wakeups and destruction use a process-wide serial service command executor. A successor does not start until its predecessor worker and process cleanup finish.
- Only explicit START/STOP/RESTART advance the lifecycle command generation. A passive job wake cannot clear a pending stop, and stop completion accounts for later passive start IDs. Process teardown cancels persisted outstanding runtime-profile rows even when the recreated service has no in-memory runtime job.

## Scheduling and recovery

- Job metadata and its enabled schedule are created in one SQLite transaction. A UI handoff is not allowed to claim a session merely because it is running: it must first durably bind the unique stream returned by this admitted submission.
- Queued, steered, redirected, recovered, uncertain and uncorrelated submissions do not take over the currently running stream. An admitted message remains admitted even when local tracking fails.
- Session/submission ownership is checked again after native registration/activation. An uncertain native bind response is not proof that binding failed: the job remains durably reconciled rather than cancelling a potentially bound, already admitted turn.
- The pinned `/api/chat/stream/status` journal, bound to both session and run ID, owns the outcome. A completed handoff can be claimed after its active-session pointer disappears; session idleness alone never means success. Provider errors, user cancellation, crash interruption and tool limits retain distinct non-success outcomes. Missing/unknown outcomes pause rather than advancing periodic work.
- A bound queued handoff already owns a remote execution. Its pause/cancel control runs off the shared mutation gate against that immutable stream, then generation/revision-checks the result before changing metadata; it is not treated as an unbound local tracking row.
- Periodic success plus its enabled schedule is a recovery marker. The deterministic successor and schedule advance commit atomically; old payload deletion happens only after that commit, and orphan files are reconciled on startup/ticks.
- Native jobs may be one-shot or periodic. Periods shorter than 60 seconds are rejected by the ledger.
- `AlarmManager` wakes the foreground service for future schedules. Due schedules are dispatched only after the Hermes runtime reports `RUNNING`.
- Process start and boot/package-replacement receivers mark missing running workers stale, surface paused/failed notifications, and re-arm future alarms.
- Queue claims use the ledger state plus `updated_at` revision. Late completion from an older worker cannot overwrite a newer state.
- Teardown clears pending pause/cancel actions and invalidates the old worker before changing records. Pause/cancel uses only the immutable attempt stream, never a later session stream.
- Recovery scans all relevant metadata, not the newest-200 UI window. Malformed payloads fail and have their schedules disabled; non-running transitions preserve the last actual worker heartbeat.
- `JobLedger.resume()` is the only retry path and enforces the maximum of three recovery retries.
- Each admitted attempt persists the exact stream/run/mirror/generation tuple in the payload. A process restart queries that tuple's journal first; a new `/api/chat/start` is allowed only after the prior admission is conclusively terminal.
- Remote cancel is modeled as confirmed, not-active, or delivery-uncertain. False/unknown cancellation leaves a durable recovery marker instead of publishing FAILED while the remote run may still be active.
- The recovery marker is durable in `JobLedger.recovery_needed`; stale RUNNING rows are requeued by the next generation instead of becoming invisible to the QUEUED-only tick.
- UI handoff registration carries the exact continuation ID and a deterministic caller operation token. Native registration and read-back are idempotent, and repeated `createWithSchedule(job_id, ...)` calls return the existing schedule instead of creating duplicate alarms.

## Notifications and diagnostics

- The runtime foreground notification remains separate from task-level notifications.
- Each Agent job gets a stable notification tag/id, a MainActivity content intent, and pause/resume/cancel actions appropriate to its state.
- The notification channel, notification permission availability, battery-optimization state, power-save mode, worker lease, heartbeat, runtime job and Agent job state are exposed through `job-diagnostics.json`.
- Notification content opens the status view and highlights the selected job when the app receives a job id intent.

## Validation boundary

The local contract tests validate the schema, state transitions, source seams, JavaScript syntax, and workflow registration. Android compilation, APK packaging, instrumentation, notification permission behavior, process death, Doze, lock-screen, and OEM battery-policy behavior remain CI/device acceptance work.

## Production WebUI/gateway integration contract

The workflow pins public WebUI `21426ee7ffcd620f5e9d53401ee21c4c6dbb9c9d`, stages its real REST/SSE server, applies the Android-only CORS/frame policy, and bundles `android_gateway_bridge.py` beside that staged server. The mobile shell speaks JSON-RPC over `/api/ws`; the adapter maps it to the pinned session, chat, approval, clarification, upload, and SSE stream routes without putting a bearer token in the WebSocket URL. Upgrade handling preserves the production dispatcher's per-request trusted-auth cache reset before invoking its real authentication guard; missing guards fail closed.

The shell is served from fixed `http://hermes.localhost:19123/__android/` and the authenticated dashboard remains on the runtime port of the same host. Cookies are installed for both ports, the server allowlist accepts only the fixed shell origin when `HERMES_ANDROID_WEBVIEW=1`, and the shell's metadata endpoints require the fixed shell Referer. The native WebMessage bridge requires the exact shell origin, main-frame delivery, and the per-activity nonce; dashboard frames cannot invoke it. Main-frame navigation leaves the shell only through the external handler, while non-main-frame shell navigation and shell entry aliases are rejected.

Dashboard history is reported through an origin-checked `postMessage` document-start hook rather than cross-origin DOM access. The pinned dashboard's locale is selected through the existing `hermes-lang` storage/message path, and the bundled Chinese fallback table is injected into the dashboard's own document-start context for labels not covered by the pinned locale. Cold attachment renders the snapshot that owns the journal cursor, failed event consumers block later cumulative ACKs until replay, pending-GET recovery cannot retire newer live questions, and delayed interrupt replies cannot mutate another view/turn. Prompt correlation is bound to the server-owned `(run_id, mirror_token, stream_id, execution_generation)` tuple, not only a reused approval/clarification ID. Queue draining schedules a follow-up when completion occurs during an awaited admission/native reply. Closing the shell rejects pending RPCs immediately and marks prompt/interrupt delivery uncertain while retaining stream recovery state. The mock gateway and smoke client use the same cookie/origin handshake rather than a WebSocket query token. These prompt, stream, recovery, authentication, origin, navigation, localization, and mock-handshake contracts are covered by the Python/JavaScript static and socket-boundary tests registered in the APK workflow.
