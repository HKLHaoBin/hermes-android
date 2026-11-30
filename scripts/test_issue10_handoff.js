'use strict';
// Execute the real submit handler with synthetic gateway/native boundaries only.
// This does not execute Android, Kotlin, a provider or a runtime/container.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { execFileSync } = require('node:child_process');
const root = path.resolve(__dirname, '..');
const relative = 'android/app/src/main/assets/ui/app.js';
const source = (process.env.ISSUE10_BASELINE_REF
  ? execFileSync('git', ['-C', root, 'show', `${process.env.ISSUE10_BASELINE_REF}:${relative}`], { encoding: 'utf8' })
  : fs.readFileSync(path.join(root, relative), 'utf8')).replace(/\r\n/g, '\n');
const start = source.indexOf('  async function submit(');
const end = source.indexOf('\n  function autosize() {', start);
assert.ok(start >= 0 && end > start, 'submit boundaries must be present');
const handler = source.slice(start, end);

function fixture(result, overrides = {}) {
  const calls = { bind: [], cancel: [], reconcile: [], messages: [], errors: [], running: [], requests: [], registration: null };
  const bridge = {
    registerAgentJob(sid, prompt, goalContinuationId, operationToken) {
      assert.equal(sid, 'session-owner');
      assert.equal(prompt, 'this submission');
      calls.registration = { sid, prompt, goalContinuationId, operationToken };
      return 'local-job';
    },
    activateAgentJob: () => true,
    reconcileAgentJob(operationToken) { calls.reconcile.push(operationToken); return ''; },
    bindAgentJob(...args) {
      calls.bind.push(args);
      return args.length === 5 && args.slice(2).every(value => typeof value === 'string' && value);
    },
    cancelAgentJob(id) { calls.cancel.push(id); return true; },
    ...overrides,
  };
  const context = {
    ui: { input: { value: 'this submission' } },
    chat: {
      sid: 'session-owner', attachments: [], running: false, runningRevision: 0,
      submissionToken: 0, activeSubmissionToken: 0, submitting: false,
      storedId: 'session-owner', queuedMessages: [],
    },
    gw: { open: true, async request(method, params) {
      calls.requests.push([method, params]);
      if (result instanceof Error) throw result;
      return result;
    } },
    bridge,
    native: async (method, ...args) => {
      const fn = bridge[method];
      return typeof fn === 'function' ? fn(...args) : null;
    },
    ensureSession: async () => 'session-owner',
    adoptCompressionContinuation: async () => true,
    uploadAttachments: async () => ({ refs: [], attachments: [] }),
    newOperationNonce: () => 'nonce-test',
    autosize() {}, renderAttachments() {},
    addUser() { return { remove() {} }; },
    toast() {}, updateSendButton() {},
    sessionOpenGeneration: 0,
    openSession: async () => true,
    recoverSessionFromStream() {},
    queueUncertainSubmission() {},
    saveQueuedMessages() {},
    addSystem: text => calls.messages.push(text),
    addError: text => calls.errors.push(text),
    setRunning(value) {
      context.chat.running = value;
      context.chat.runningRevision += 1;
      calls.running.push(value);
    },
  };
  vm.createContext(context);
  vm.runInContext(handler + '\nthis.invoke = submit;', context);
  return { calls, context, run: options => context.invoke(undefined, options) };
}

test('only this admitted streaming response can bind its unique stream', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run();
  assert.deepEqual(f.calls.bind, [['local-job', 'new-stream', 'run-1', 'mirror-1', 'generation-1']]);
  assert.deepEqual(f.calls.cancel, []);
  assert.deepEqual(f.calls.errors, []);
});

test('a streaming response with only stream_id keeps custody until run_id recovery', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream' });
  await f.run();
  assert.deepEqual(f.calls.bind, []);
  assert.deepEqual(f.calls.cancel, []);
  assert.deepEqual(f.calls.errors, []);
  assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
});

test('goal continuation and idempotent registration token survive native handoff', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run({goal_continuation_id: 'goal-1'});
  assert.equal(f.calls.registration.goalContinuationId, 'goal-1');
  assert.match(f.calls.registration.operationToken, /^ui-/);
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(submit[1].goal_continuation_id, 'goal-1');
});

test('ordinary turns explicitly clear a server-side pending continuation', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run();
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(submit[1].goal_continuation_id, '');
});

for (const status of ['queued', 'steered', 'redirected']) {
  test(`${status} must not claim an unrelated active stream`, async () => {
    const f = fixture({ status, stream_id: 'unrelated-active-stream' });
    await f.run();
    assert.deepEqual(f.calls.bind, []);
    assert.deepEqual(f.calls.cancel, ['local-job']);
    assert.deepEqual(f.calls.errors, []);
    assert.deepEqual(f.calls.running, [true]);
    assert.equal(f.calls.requests.length, 1, 'no cancellation of an unknown remote stream');
  });
}

for (const extra of [{}, { stream_id: null }, { stream_id: '' }, { stream_id: 42 },
  { stream_id: 'old-stream', delivery_uncertain: true }, { stream_id: 'old-stream', recovered: true }]) {
  test(`missing, malformed or uncertain correlation fails closed: ${JSON.stringify(extra)}`, async () => {
    const f = fixture({ status: 'streaming', ...extra });
    await f.run();
    const uncertain = extra.delivery_uncertain === true || extra.recovered === true;
    assert.deepEqual(f.calls.bind, []);
    assert.deepEqual(f.calls.cancel, uncertain ? [] : ['local-job']);
    assert.deepEqual(f.calls.errors, [], 'an admitted message must not be reported as rejected');
    assert.deepEqual(f.calls.running, [true]);
    assert.ok(f.calls.messages.some(text => uncertain
      ? text.includes('关联结果尚未确认')
      : text.includes('不接管其他任务')));
  });
}

test('uncertain native binding after admission does not cancel an already admitted remote turn', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' }, {
    bindAgentJob() { throw new Error('native unavailable'); },
  });
  await f.run();
  assert.deepEqual(f.calls.errors, []);
  assert.deepEqual(f.calls.running, [true]);
  assert.deepEqual(f.calls.cancel, []);
  assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
});

test('uncertain prompt delivery preserves the durable operation instead of cancelling it', async () => {
  const error = Object.assign(new Error('socket closed after admission'), {
    data: { delivery_uncertain: true, active_stream_id: 'new-stream' },
  });
  let f;
  f = fixture(error, {
    reconcileAgentJob(operationToken) { f.calls.reconcile.push(operationToken); return 'local-job'; },
  });
  await f.run();
  assert.deepEqual(f.calls.cancel, []);
  assert.equal(f.calls.reconcile.length, 1);
  assert.deepEqual(f.calls.errors, []);
});

test('activation ambiguity reconciles before any cancellation', async () => {
  let f;
  f = fixture({ status: 'streaming', stream_id: 'new-stream' }, {
    activateAgentJob: () => false,
    reconcileAgentJob(operationToken) { f.calls.reconcile.push(operationToken); return 'local-job'; },
  });
  await f.run();
  assert.deepEqual(f.calls.cancel, []);
  assert.equal(f.calls.reconcile.length, 1);
  assert.equal(f.calls.requests.length, 0);
});

test('failed durable registration stops before submitting a prompt', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream' }, { registerAgentJob: () => '' });
  assert.equal(await f.run(), false);
  assert.equal(f.calls.requests.length, 0);
  assert.equal(f.calls.errors.length, 1);
});

test('switching session during native registration cancels only local tracking without sending', async () => {
  let release;
  let entered;
  const started = new Promise(resolve => { entered = resolve; });
  const f = fixture({ status: 'streaming', stream_id: 'new-stream' }, {
    registerAgentJob: () => new Promise(resolve => { release = resolve; entered(); }),
  });
  const pending = f.run();
  await started;
  f.context.chat.sid = 'new-session';
  f.context.chat.activeSubmissionToken = 0;
  f.context.sessionOpenGeneration += 1;
  release('local-job');
  await pending;
  assert.equal(f.calls.requests.length, 0);
  assert.deepEqual(f.calls.cancel, ['local-job']);
  assert.deepEqual(f.calls.errors, []);
});

test('cleanup failure cannot replace the real submission error or success', async () => {
  for (const result of [new Error('transport unavailable'), { status: 'streaming' }]) {
    const f = fixture(result, { cancelAgentJob() { throw new Error('cleanup unavailable'); } });
    await f.run();
    if (result instanceof Error) {
      assert.equal(f.calls.errors.length, 1);
      assert.match(f.calls.errors[0], /transport unavailable/);
      assert.deepEqual(f.calls.running, [true, false]);
    } else {
      assert.deepEqual(f.calls.errors, []);
      assert.deepEqual(f.calls.running, [true]);
    }
  }
});

test('unconfirmed gateway response never creates a successful association', async () => {
  for (const result of [undefined, {}, { status: 'unknown', stream_id: 'unrelated' }]) {
    const f = fixture(result);
    await f.run();
    assert.deepEqual(f.calls.bind, []);
    assert.equal(f.calls.errors.length, 1);
    assert.deepEqual(f.calls.cancel, ['local-job']);
  }
});
