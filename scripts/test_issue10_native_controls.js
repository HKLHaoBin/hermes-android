'use strict';
// Source-contract execution only: mechanically project bounded Kotlin branches
// into JS with synthetic HTTP/storage seams. No Kotlin/Android compilation or
// runtime execution, and no device/process-death/CI acceptance is implied.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const root = path.resolve(__dirname, '..');
function source(name) {
  const relative = `android/app/src/main/java/io/github/hermesandroid/${name}.kt`;
  return (process.env.ISSUE10_BASELINE_REF
    ? execFileSync('git', ['-C', root, 'show', `${process.env.ISSUE10_BASELINE_REF}:${relative}`], {encoding: 'utf8'})
    : fs.readFileSync(path.join(root, relative), 'utf8')).replace(/\r\n/g, '\n');
}
const client = source('AgentJobClient');
const coordinator = source('AgentJobCoordinator');
function between(text, start, end) {
  const a = text.indexOf(start);
  const b = text.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, `missing source boundary ${start}`);
  return text.slice(a + start.length, b);
}
function expression(text) {
  return text.replace(/"([^"\n]*\$\w+[^"\n]*)"/g, (_all, value) =>
    '`' + value.replace(/\$(\w+)/g, '${$1}') + '`').replace(/\?:/g, '??')
    .replace(/([\w.]+)\.isNotBlank\(\)/g, '(typeof $1 === "string" && $1.trim().length > 0)')
    .replace(/([\w.]+)\.isNullOrBlank\(\)/g, '($1 == null || $1.trim().length === 0)');
}
function statements(text) {
  return expression(text.replace(/\/\/[^\n]*/g, '')
    .replace(/\bval\b|\bvar\b/g, 'let')
    .replace(/\b(check|require)\(([\s\S]*?)\)\s*\{\s*("[^"\n]*")\s*\}/g,
      (_all, fn, args, message) => `${fn}(${args.replace(/,\s*$/, '')}, ${message})`)
    .replace(/for \((\w+) in ([^\n]+)\)/g, 'for (const $1 of $2)')
    .replace(/RunIdentity\(([\s\S]*?)\n        \)/g, (_all, fields) =>
      `new RunIdentity({${fields.replace(/\b(\w+)\s*=\s*/g, '$1: ')}})`)
    .replace(/return StreamStatus\(/g, 'return new StreamStatus('));
}
class JsonObject {
  constructor(data) { this.data = data; }
  nonBlank(key) {
    const value = this.data[key];
    if (typeof value === 'string') return value.trim() && value !== 'null' ? value : null;
    return typeof value === 'number' ? String(value) : null;
  }
  optJSONObject(key) {
    const value = this.data[key];
    return value && typeof value === 'object' && !Array.isArray(value) ? new JsonObject(value) : null;
  }
  optBoolean(key, fallback) { return typeof this.data[key] === 'boolean' ? this.data[key] : fallback; }
}
class RunIdentity { constructor(fields) { Object.assign(this, fields); } }
class StreamStatus {
  constructor(active, terminal, terminalState, identity) { Object.assign(this, {active, terminal, terminalState, identity}); }
}
function check(value, message) { if (!value) throw new Error(message); }
const statusBody = between(client, 'fun streamStatus(sessionId: String, expected: RunIdentity): StreamStatus {', '\n    fun cancel(')
  .trim().replace(/\}\s*$/, '');
// Syntax errors or unsupported source changes fail the harness, not the oracle.
const projectStatus = new Function('sessionId', 'expected', 'request', 'URLEncoder', 'StandardCharsets',
  'check', 'require', 'RunIdentity', 'StreamStatus', 'listOfNotNull', statements(statusBody));
function status(payload, expected = {}) {
  const owner = {streamId: 'stream-1', runId: 'run-1', mirrorToken: null, executionGeneration: null, ...expected};
  return projectStatus('sid-1', owner, (method, url) => {
    assert.equal(method, 'GET');
    assert.equal(url, '/api/chat/stream/status?stream_id=stream-1');
    return new JsonObject(payload);
  }, {encode: value => value}, {UTF_8: {name: () => 'UTF-8'}}, check, check,
  RunIdentity, StreamStatus, (...values) => values.filter(value => value != null));
}
function terminal(journal = {}) {
  return {stream_id: 'stream-1', active: false, terminal: true, terminal_state: 'completed', journal: {
    session_id: 'sid-1', run_id: 'run-1', terminal: true, terminal_state: 'completed', ...journal,
  }};
}

const resume = between(coordinator, '    fun resumeJob(', '\n    fun pauseJob(');
const queuedAction = between(coordinator, '    private fun requestQueuedBoundActionLocked(', '\n    fun onAlarm(');
const AgentJobMode = {NATIVE: 'native', UI_HANDOFF: 'ui'};
const JobState = {QUEUED: 'queued', RUNNING: 'running', PAUSED: 'paused', FAILED: 'failed',
  SUCCEEDED: 'succeeded', CANCELLED: 'cancelled'};
function evaluate(expr, bindings) {
  return new Function(...Object.keys(bindings), `return (${expression(expr)});`)(...Object.values(bindings));
}
function resumeOwner(payload) {
  const selected = between(resume, 'val remoteIdentity = candidate.remoteIdentity', '\n        val remoteCancellation');
  const predicate = selected.match(/^\.takeIf\s*\{([\s\S]*)\}\s*$/);
  assert.ok(predicate || selected.trim() === '', 'unrecognized resume owner projection');
  const remoteIdentity = payload.streamId == null ? null : {streamId: payload.streamId, runId: payload.runId};
  return !predicate || evaluate(predicate[1], {candidate: {payload, remoteIdentity}, AgentJobMode})
    ? remoteIdentity : null;
}
function resumeReset(payload) {
  const reset = between(resume, 'val resetPayload = ', '\n            val resumed =');
  const copies = [...reset.matchAll(/(?:([^\n]+?)\s*->\s*)?latestPayload\.copy\(([\s\S]*?)\)/g)];
  assert.ok(copies.length > 0, 'missing resume payload projection');
  for (const [, predicate, fields] of copies) {
    if (predicate && !evaluate(predicate.trim(), {latestPayload: payload, AgentJobMode})) continue;
    const next = {...payload};
    for (const entry of fields.split(',').map(item => item.trim()).filter(Boolean)) {
      const match = entry.match(/^(\w+)\s*=\s*(.*)$/);
      assert.ok(match, `unrecognized payload field ${entry}`);
      next[match[1]] = evaluate(match[2], {AgentJobMode});
    }
    return next;
  }
  assert.match(reset, /else\s*->\s*null/, 'unrecognized no-reset branch');
  return payload;
}
function resumeSettlesTerminal(payload, outcome) {
  // Execute the actual condition enclosing the existing exact-terminal return.
  const prefix = resume.slice(0, resume.indexOf('remoteCancellation?.second?.let { outcome ->'));
  const condition = prefix.match(/if \(([^{}]+)\) \{\s*$/);
  return !condition || evaluate(condition[1], {
    remoteCancellation: {second: outcome}, latestPayload: payload, JobState, AgentJobMode,
  });
}
function nativeStartSelected(payload) {
  const execute = between(coordinator, '    private fun execute(', '\n    private fun recoverNativeAdmissionIdentity(');
  const predicate = execute.match(/if \((boundPayload\.mode == AgentJobMode\.NATIVE && identity == null)\) \{/);
  assert.ok(predicate, 'missing real native admission predicate');
  return evaluate(predicate[1], {boundPayload: payload, identity: payload.streamId == null ? null : payload, AgentJobMode});
}
function nativePayload(overrides = {}) {
  return {mode: 'native', sessionId: 'sid-1', prompt: 'retry this work',
    streamId: 'stream-1', runId: 'run-1', mirrorToken: 'mirror-1', executionGeneration: 'gen-1',
    admissionPending: false, pendingAction: null, preAdmissionSnapshot: null, ...overrides};
}

function resumeCandidateAllowed(payload, state) {
  const admission = resume.slice(0, resume.indexOf('ResumeCandidate(record, schedule, payload'));
  const guards = [...admission.matchAll(/if \(([\s\S]*?)\)\s*(?:\{\s*)?return@synchronized null/g)];
  assert.equal(guards.length, 3, 'state, unknown-admission and unsafe-owner guards must remain explicit');
  const remoteIdentity = payload.streamId == null ? null : {
    hasSafeOwnerTuple: Boolean(payload.streamId && payload.runId),
  };
  return !guards.some(([, guard]) => evaluate(guard.replace(/([\w.]+) !in setOf\(([^)]*)\)/g,
    '![$2].includes($1)'), {payload, record: {state}, remoteIdentity, AgentJobMode, JobState}));
}

test('native resume selects the persisted attempt for exact offlock proof', () => {
  for (const state of ['paused', 'failed']) {
    const payload = nativePayload();
    assert.equal(resumeCandidateAllowed(payload, state), true);
    assert.deepEqual(resumeOwner(payload), {streamId: 'stream-1', runId: 'run-1'}, state);
  }
});

test('resume preserves custody for missing or unsafe admission owners in both modes', () => {
  for (const mode of ['native', 'ui']) {
    for (const state of ['paused', 'failed']) {
      assert.equal(resumeCandidateAllowed(nativePayload({mode, runId: null}), state), false);
      assert.equal(resumeCandidateAllowed(nativePayload({mode, streamId: null, runId: null,
        admissionPending: true}), state), false);
    }
  }
  for (const state of ['queued', 'running', 'succeeded', 'cancelled']) {
    assert.equal(resumeCandidateAllowed(nativePayload(), state), false);
  }
});

test('queued cancellation preserves admission custody before local terminal cleanup', () => {
  const unresolved = queuedAction.match(
    /val expectedIdentity = payload\.runIdentity\(\)\s*([\s\S]*?)\n\s*if \(actions\[record\.jobId\] != JobAction\.CANCEL\)/,
  );
  assert.ok(unresolved, 'queued action must inspect unresolved admission before normal bound cancellation');
  const branch = unresolved[1];
  assert.match(branch, /payload\.admissionPending/);
  assert.match(branch, /action == JobAction\.CANCEL/);
  assert.match(branch, /payloadStore!!\.save\([\s\S]*?pendingAction = "cancel"/);
  assert.match(branch, /markRecoveryNeeded\([\s\S]*?cancel requested before exact stream identity was recovered/);
  assert.ok(branch.indexOf('enableScheduleLocked') >= 0);
  assert.ok(branch.indexOf('wakeService()') >= 0);
  const successReturn = branch.search(/return(?:@synchronized)? true/);
  assert.ok(successReturn >= 0);
  assert.ok(branch.indexOf('payloadStore!!.save') < branch.indexOf('markRecoveryNeeded'));
  assert.ok(branch.indexOf('markRecoveryNeeded') < successReturn);
});

test('inactive or uncertain cancellation without an exact terminal proof cannot authorize native retry', () => {
  const predicate = between(resume, 'val remoteSettled = ', '\n        if (!remoteSettled) return false');
  assert.ok(resume.indexOf('if (!remoteSettled) return false') < resume.indexOf('payloadStore!!.save'));
  for (const first of ['NOT_ACTIVE', 'DELIVERY_UNCERTAIN']) {
    assert.equal(evaluate(predicate, {remoteIdentity: resumeOwner(nativePayload()),
      remoteCancellation: {first, second: null}, AgentJobClient: {CancelResult: {CONFIRMED: 'CONFIRMED'}}}), false);
  }
  for (const reply of [{first: 'CONFIRMED', second: null}, {first: 'NOT_ACTIVE', second: 'failed'}]) {
    assert.equal(evaluate(predicate, {remoteIdentity: resumeOwner(nativePayload()),
      remoteCancellation: reply, AgentJobClient: {CancelResult: {CONFIRMED: 'CONFIRMED'}}}), true);
  }
});

test('native resume clears every stale attempt field so execute selects a fresh start', () => {
  for (const pendingAction of [null, 'pause', 'cancel']) {
    const reset = resumeReset(nativePayload({pendingAction}));
    for (const field of ['streamId', 'runId', 'mirrorToken', 'executionGeneration',
      'pendingAction', 'preAdmissionSnapshot']) assert.equal(reset[field], null, field);
    assert.equal(reset.admissionPending, false);
    assert.equal(reset.prompt, 'retry this work');
    assert.equal(nativeStartSelected(reset), true, 'must not poll the retired stream');
  }
});

test('explicit native retry retires failed or cancelled attempts but preserves completed proof', () => {
  const payload = nativePayload();
  assert.equal(resumeSettlesTerminal(payload, 'failed'), false);
  assert.equal(resumeSettlesTerminal(payload, 'cancelled'), false);
  assert.equal(resumeSettlesTerminal(payload, 'succeeded'), true);
  for (const outcome of ['failed', 'cancelled', 'succeeded']) {
    assert.equal(resumeSettlesTerminal({...payload, mode: 'ui'}, outcome), true,
      'UI admission reconciliation must not create a duplicate native turn');
  }
});

const lateCancel = between(coordinator, '    private fun requestLateBoundCancellationLocked(', '\n    /** Bound jobs');
const settleTerminal = between(coordinator, '    private fun settleTerminalOutcomeLocked(', '\n    private fun isGenerationActive(');
const clearCancel = between(coordinator, '    private fun clearPendingCancellationLocked(', '\n    /** Finish a late');
function lateJournalSelected(state, outcome) {
  const condition = lateCancel.match(/if \((settled != null[^)]*)\) \{/);
  assert.ok(condition, 'missing late cancellation terminal decision');
  return evaluate(condition[1], {settled: outcome, latest: {state: {
    isTerminal: state === 'cancelled' || state === 'succeeded',
  }}});
}
function settledPayload(state, outcome) {
  const payload = nativePayload({mode: 'ui', pendingAction: 'cancel', admissionPending: true});
  const predicate = settleTerminal.match(/if \(([\s\S]*?)\) \{\s*enableScheduleLocked/);
  assert.ok(predicate, 'missing source cleanup decision');
  // The first source if guards the revision. Start at the cancellation-marker if.
  const start = predicate[1].lastIndexOf('\n        if (');
  const expr = start >= 0 ? predicate[1].slice(start + '\n        if ('.length) : predicate[1];
  let cleared = false;
  evaluate(expr, {outcome, JobState, markerSchedule: {}, markerPayload: payload,
    latest: {state}, clearPendingCancellationLocked: () => { cleared = true; return true; }});
  if (cleared) {
    const fields = between(clearCancel, 'payload.copy(', '\n                ),');
    for (const entry of fields.split(',').map(item => item.trim()).filter(Boolean)) {
      const [key, value] = entry.split(/\s*=\s*/);
      payload[key] = evaluate(value, {});
    }
  }
  return payload;
}

test('late cancellation consumes exact terminal journals even for an already cancelled local row', () => {
  for (const outcome of ['succeeded', 'cancelled', 'failed']) {
    assert.equal(lateJournalSelected('cancelled', outcome), true, outcome);
  }
  assert.equal(lateJournalSelected('cancelled', null), false, 'NOT_ACTIVE alone is not terminal proof');
});

test('every exact late terminal outcome retires the cancel marker and admission custody', () => {
  for (const state of ['paused', 'failed', 'cancelled']) {
    for (const outcome of ['succeeded', 'cancelled', 'failed']) {
      const payload = settledPayload(state, outcome);
      assert.equal(payload.pendingAction, null, `${state}/${outcome}`);
      assert.equal(payload.admissionPending, false, `${state}/${outcome}`);
      assert.equal(payload.preAdmissionSnapshot, null);
      assert.equal(payload.streamId, 'stream-1', 'retain exact failed-attempt identity until explicit retry');
    }
  }
});

test('confirmed pause clears its durable pause marker before local PAUSED settles', () => {
  assert.match(clearCancel,
    /pendingAction != "cancel" && payload\.pendingAction != "pause"/,
    'cleanup must accept both durable action markers');
  const finish = between(coordinator, '    private fun finish(generation:',
    '\n    private fun finishLocked(');
  assert.match(finish, /target == JobState\.CANCELLED \|\| target == JobState\.PAUSED/);
  const execute = between(coordinator, '    private fun execute(',
    '\n    private fun recoverNativeAdmissionIdentity(');
  assert.match(execute, /clearCancellationMarker = true/,
    'a confirmed pause must clear its durable action marker');
  const settle = between(coordinator, '    private fun settleTerminalOutcomeLocked(',
    '\n    private fun isGenerationActive(');
  assert.match(settle, /markerPayload\?\.pendingAction == "cancel" \|\| markerPayload\?\.pendingAction == "pause"/,
    'journal settlement must also retire a confirmed pause marker');
});

test('paused or failed late-cancel payload cleanup has an explicit reconciliation retry path', () => {
  const recovery = between(coordinator, '    private fun reconcileSchedules()', '\n    private fun failMalformedLocked(');
  const recoveryBranch = recovery.match(/if \(record\.state in setOf\(JobState\.PAUSED, JobState\.FAILED\) && schedule != null\) \{([\s\S]*?)\n\s*\}\n\s*if \(record\.recoveryNeeded &&/);
  assert.ok(recoveryBranch, 'paused/failed recovery branch must run before ordinary job recovery or schedule disable');
  const retryBody = recoveryBranch[1];
  assert.match(retryBody, /val admissionRecovery = payload\?\.admissionPending == true/);
  assert.match(retryBody, /payload\?\.pendingAction == "cancel"/);
  assert.ok(retryBody.indexOf('requestLateBoundCancellationLocked') < retryBody.indexOf('return@forEach'));
  const predicate = "['paused', 'failed'].includes(record.state) && schedule != null && "
    + '(payload?.pendingAction == "cancel" || payload?.admissionPending == true)';
  for (const state of ['paused', 'failed']) {
    assert.equal(evaluate(predicate, {record: {state}, schedule: {}, payload: {pendingAction: 'cancel'}, JobState}), true);
    assert.equal(evaluate(predicate, {record: {state}, schedule: {}, payload: {admissionPending: true}, JobState}), true);
    assert.equal(evaluate(predicate, {record: {state}, schedule: {}, payload: {pendingAction: null}, JobState}), false);
    assert.equal(evaluate(predicate, {record: {state}, schedule: null, payload: {pendingAction: 'cancel'}, JobState}), false);
  }
});

test('late journal settlement preserves immutable cancelled history while retiring remote custody', () => {
  const assignment = settleTerminal.match(/val target = (if \([^\n]+)\n/);
  if (!assignment) assert.match(settleTerminal, /finishLocked\(latest, outcome, error/);
  const target = assignment ? assignment[1].replace(/if \(([^)]+)\) (\S+) else (\S+)/, '($1 ? $2 : $3)') : 'outcome';
  const cancelled = {isTerminal: true};
  assert.equal(evaluate(target, {latest: {state: cancelled}, outcome: 'succeeded'}), cancelled);
  assert.equal(evaluate(target, {latest: {state: 'failed'}, outcome: 'succeeded'}), 'succeeded');
});

test('same-state failed journal settlement clears recovery instead of requeueing the job', () => {
  const ledger = source('JobLedger');
  const settle = between(ledger, '    fun settleTerminal(', '\n    /**');
  const guard = settle.match(/if \((current\.state == next[\s\S]*?)\) return current/);
  assert.ok(guard, 'missing ledger same-state guard');
  for (const [state, recoveryNeeded, expectedEarlyReturn] of [
    ['failed', true, false], ['failed', false, true], ['cancelled', true, true],
  ]) {
    const value = {isTerminal: state === 'cancelled', valueOf: () => state};
    assert.equal(evaluate(guard[1], {current: {state: value, recoveryNeeded}, next: state}),
      expectedEarlyReturn, `${state}/${recoveryNeeded}`);
  }
});

test('streamStatus accepts the pinned journal owner without optional extensions', () => {
  const projected = status(terminal());
  assert.equal(projected.terminal, true);
  assert.equal(projected.identity.streamId, 'stream-1');
  assert.equal(projected.identity.runId, 'run-1');
  const recovered = status(terminal(), {runId: null});
  assert.equal(recovered.identity.runId, 'run-1', 'start may learn run_id from the journal');
});

test('streamStatus cannot manufacture missing terminal ownership from the expected tuple', () => {
  for (const payload of [
    {stream_id: 'stream-1', terminal: true, terminal_state: 'completed'},
    {...terminal(), stream_id: undefined},
    terminal({session_id: undefined}),
    terminal({run_id: undefined}),
    {...terminal(), journal: null},
  ]) {
    assert.throws(() => status(payload), /identity|journal/i, JSON.stringify(payload));
  }
});

test('streamStatus rejects conflicting journal identities even when the top-level stream matches', () => {
  for (const payload of [
    terminal({stream_id: 'other-stream'}),
    terminal({session_id: 'other-session'}),
    terminal({run_id: 'other-run'}),
    terminal({identity: {stream_id: 'other-stream', session_id: 'sid-1', run_id: 'run-1'}}),
    terminal({identity: {stream_id: 'stream-1', session_id: 'other-session', run_id: 'other-run'}}),
    terminal({anchor_activity_scene: {identity: {stream_id: 'other-stream', run_id: 'other-run'}}}),
    {...terminal(), run_id: 'other-run'},
    terminal({mirror_token: 'mirror-1', identity: {mirror_token: 'other-mirror'}}),
    terminal({execution_generation: '0', identity: {execution_generation: 'other-generation'}}),
  ]) {
    assert.throws(() => status(payload), /identity|journal/i, JSON.stringify(payload));
  }
});

test('streamStatus retains optional identity mismatch and numeric generation controls', () => {
  assert.throws(() => status(terminal({mirror_token: 'other'}), {mirrorToken: 'mirror-1'}), /mirror/i);
  assert.throws(() => status(terminal({execution_generation: 1}), {executionGeneration: '0'}), /generation/i);
  assert.equal(status(terminal({execution_generation: 0}), {executionGeneration: '0'}).identity.executionGeneration, '0');
});

test('notification pause and cancel apply durably instead of an in-memory deferral', () => {
  // Source-contract check only: the service executor is inspected, not executed.
  // A pause/cancel is a durable ledger operation, so it must not depend on the
  // volatile pendingJobControls map, whose entries are dropped when a STOP or
  // RESTART advances lifecycleGeneration or the process dies.
  const service = source('HermesService');
  const onStart = between(service, 'override fun onStartCommand(',
    '\n    private fun deferJobControlUntilRuntimeReady(');
  assert.ok(!/jobControl\s*&&/.test(onStart),
    'no action-class check may route every job control through the volatile deferral');
  assert.match(onStart,
    /if \(action == ACTION_RESUME_JOB && HermesRuntime\.snapshot\.phase != HermesRuntime\.Phase\.RUNNING\) \{\s*\n\s*deferJobControlUntilRuntimeReady\(action, jobId, generation\)/,
    'only resume, which reconciles the exact remote owner over HTTP, may be deferred');
  assert.equal((onStart.match(/deferJobControlUntilRuntimeReady\(/g) || []).length, 1);
  assert.match(onStart, /ACTION_PAUSE_JOB -> jobId\?\.let \{ AgentJobCoordinator\.pauseJob\(it\) \}/);
  assert.match(onStart, /ACTION_CANCEL_JOB -> jobId\?\.let \{ AgentJobCoordinator\.cancelJob\(it\) \}/);
  const dispatched = onStart.indexOf('AgentJobCoordinator.cancelJob');
  const launchGate = onStart.indexOf('launch()', dispatched);
  assert.ok(dispatched >= 0 && launchGate > dispatched,
    'the durable cancel must be applied before any runtime launch decision');
  assert.match(onStart.slice(dispatched, launchGate),
    /action == ACTION_PAUSE_JOB \|\| action == ACTION_CANCEL_JOB\)\s*\n\s*&& HermesRuntime\.snapshot\.phase != HermesRuntime\.Phase\.RUNNING\) return@execute/,
    'an already-applied pause/cancel must not launch a stopped runtime');
});

test('newer pause or cancel invalidates a deferred resume before replay', () => {
  const service = source('HermesService');
  assert.match(service,
    /PendingJobControl\(val action: String, val jobId: String, val generation: Long, val sequence: Long\)/);
  assert.match(service, /latestJobControlSequences = mutableMapOf<String, Long>\(\)/);
  const onStart = between(service, 'override fun onStartCommand(',
    '\n    private fun deferJobControlUntilRuntimeReady(');
  assert.match(onStart,
    /if \(\(action == ACTION_PAUSE_JOB \|\| action == ACTION_CANCEL_JOB\) && !jobId\.isNullOrBlank\(\)\) \{[\s\S]*?latestJobControlSequences\[controlJobId\] = \+\+nextJobControlSequence[\s\S]*?pendingJobControls\.remove\(controlJobId\)/,
    'a durable pause/cancel must supersede the stale in-memory resume');
  const defer = between(service, 'private fun deferJobControlUntilRuntimeReady(',
    '\n    override fun onDestroy(');
  assert.match(defer,
    /val sequence = \+\+nextJobControlSequence[\s\S]*?latestJobControlSequences\[jobId\] = sequence[\s\S]*?PendingJobControl\(action, jobId, generation, sequence\)/);
  const replay = between(service, 'private fun replayDeferredJobControls()', '\n    private fun fail(');
  assert.match(replay,
    /val currentSequence = synchronized\(this\)[\s\S]*?if \(currentSequence != control\.sequence\) return@execute/,
    'replay must reject a control superseded after the map snapshot');
});

test('native admission uncertainty retains custody without a safe owner', () => {
  // The predicate is evaluated as-is: its Kotlin expression body is also valid
  // JavaScript, so this checks the real source logic, not a rewritten copy.
  const body = between(coordinator,
    'private fun admissionOutcomeUncertain(payload: AgentJobPayload?): Boolean =',
    '\n\n    private fun retainAdmissionRecoveryLocked(').trim();
  const uncertain = new Function('payload', 'AgentJobMode', `return (${body});`);
  const AgentJobMode = {UI_HANDOFF: 'ui', NATIVE: 'native'};
  const payload = (fields) => Object.assign({
    mode: 'native', admissionPending: false, pendingAction: null,
    runIdentity: () => null,
  }, fields);
  const safe = {hasSafeOwnerTuple: true};
  assert.equal(uncertain(payload({admissionPending: true}), AgentJobMode), true,
    'a native admission marker without an exact owner must stay in custody');
  assert.equal(uncertain(payload({admissionPending: true, mode: 'ui'}), AgentJobMode), true);
  assert.equal(uncertain(payload({admissionPending: false, pendingAction: 'cancel', mode: 'ui'}), AgentJobMode), true);
  assert.equal(uncertain(payload({admissionPending: true, runIdentity: () => safe}), AgentJobMode), false,
    'a recovered exact owner wins over the admission marker');
  assert.equal(uncertain(payload({admissionPending: false, pendingAction: 'cancel'}), AgentJobMode), false,
    'a cancel marker alone is not a UI handoff admission receipt');
  assert.equal(uncertain(null, AgentJobMode), false);
});

test('pausing an ownerless admission keeps a durable pause marker', () => {
  const pause = between(coordinator, 'fun pauseJob(jobId: String, profileId: String = AGENT_PROFILE): Boolean = synchronized(lock) {',
    '\n    fun cancelJob(');
  assert.match(pause, /if \(current\.state == JobState\.QUEUED\) \{/);
  assert.match(pause, /payload\.pendingAction == null && admissionOutcomeUncertain\(payload\)/,
    'only ownerless rows without an existing marker may take the durable pause path');
  assert.match(pause, /payload\.copy\(pendingAction = "pause"\)/);
  assert.match(pause, /markRecoveryNeeded\(\s*\n\s*profileId, jobId, JobState\.QUEUED, current\.updatedAt,/);
  assert.ok(pause.indexOf('pendingAction = "pause"') < pause.indexOf('finishLocked(current, JobState.PAUSED'),
    'the durable pause must be decided before the local PAUSED transition');
});

test('UI handoff registration refuses a missing exact operation token', () => {
  const register = between(coordinator, 'fun registerUiJob(', '\n    fun activateJob(');
  assert.match(register, /require\(!operationToken\.isNullOrBlank\(\)\)/,
    'an untokened handoff can never be bound or cancelled after a reconnect');
  assert.ok(register.indexOf('require(!operationToken.isNullOrBlank())') < register.indexOf('return createJob('));
});

test('a durable pause survives owner recovery like a cancel', () => {
  // Projected predicate: the Kotlin expression body is valid JavaScript.
  const body = between(coordinator,
    'private fun pendingActionSurvivesRecovery(payload: AgentJobPayload): Boolean =',
    '\n\n    private fun adoptUiHandoffIdentityLocked(').trim();
  const allows = new Function('payload', `return (${body});`);
  for (const action of [null, 'cancel', 'pause']) {
    assert.equal(allows({pendingAction: action}), true, String(action));
  }
  assert.equal(allows({pendingAction: 'unknown'}), false);
  // Both identity-adoption gates must use it instead of a cancel-only literal.
  for (const fn of ['adoptUiHandoffIdentityLocked', 'persistIdentity']) {
    const start = coordinator.indexOf(`private fun ${fn}(`);
    assert.ok(start >= 0, `${fn} must exist`);
    const slice = coordinator.slice(start, coordinator.indexOf('\n    private fun ', start + 10));
    assert.match(slice, /pendingActionSurvivesRecovery\(latestPayload\)/,
      `${fn} must admit a durable pause as well as a cancel`);
    assert.ok(!/pendingAction != "cancel"/.test(slice),
      `${fn} must not keep a cancel-only gate`);
  }
});

test('a durable pause keeps a terminal UI handoff payload in custody', () => {
  const retain = between(coordinator, 'private fun retainLateUiBinding(', '\n\n    private fun admissionOutcomeUncertain(');
  assert.match(retain, /payload\.pendingAction == "cancel" \|\|\s*\n\s*payload\.pendingAction == "pause"/,
    'a proven pause marker must retain the payload like a cancel marker');
});

test('a repeated pause keeps its own marker through admission recovery', () => {
  const retain = between(coordinator, 'private fun retainAdmissionRecoveryLocked(', '\n\n    private fun tick(');
  assert.match(retain, /pendingAction: String = "cancel"/,
    'the recovery marker must be an explicit choice, not a hardcoded cancel');
  assert.match(retain, /payload\.copy\(pendingAction = pendingAction, admissionPending = true\)/);
  const finish = between(coordinator, 'private fun finishLocked(', '\n    private fun ');
  assert.match(finish, /pendingAction = finishedPayload\.pendingAction \?: "cancel"/,
    'finishing an uncertain admission must preserve the requested action');
});

test('a durable pause re-enters worker delivery instead of late-bound cancellation', () => {
  const reconcile = between(coordinator, 'private fun reconcileSchedules()', '\n    private fun ');
  assert.match(reconcile, /payload\?\.pendingAction == "pause" \|\| admissionOutcomeUncertain\(payload\)/,
    'a stranded pause marker must keep admission recovery alive');
  assert.match(reconcile, /payload\?\.pendingAction != "pause" && identity\?\.hasSafeOwnerTuple == true/,
    'a pause must be delivered by the worker action loop, not settled as a cancellation');
});

test('a safe-owner pause requeues for worker delivery after recovery exhaustion', () => {
  const reconcile = between(coordinator, 'private fun reconcileSchedules()', '\n    private fun ');
  assert.match(reconcile, /payload\?\.pendingAction == "pause" \|\| admissionOutcomeUncertain\(payload\)/);
  assert.match(reconcile, /else if \(payload\?\.pendingAction == "pause" && identity\?\.hasSafeOwnerTuple == true\)/);
  const start = reconcile.indexOf('else if (payload?.pendingAction == "pause"');
  const end = reconcile.indexOf('} else {', start);
  const pauseBranch = reconcile.slice(start, end);
  assert.match(pauseBranch, /requeueAdmissionRecovery\(/);
  assert.match(pauseBranch, /enableScheduleLocked\(/);
  assert.doesNotMatch(pauseBranch, /requestLateBoundCancellationLocked/);
});

test('late binding preserves a paused action instead of cancelling it', () => {
  const bind = between(coordinator, 'fun bindUiStream(', '\n    fun scheduleNativeJob(');
  assert.match(bind, /pendingAction = if \(payload\.pendingAction == "pause"\) "pause" else "cancel"/);
  assert.match(bind, /if \(boundPayload\.pendingAction == "pause"\)/);
  const start = bind.indexOf('if (boundPayload.pendingAction == "pause")');
  const end = bind.indexOf('requestLateBoundCancellationLocked');
  const pauseBranch = bind.slice(start, end);
  assert.match(pauseBranch, /requeueAdmissionRecovery\(/);
  assert.doesNotMatch(pauseBranch, /requestLateBoundCancellationLocked/);
});
