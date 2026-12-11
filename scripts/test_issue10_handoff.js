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
const restoreStart = source.indexOf('  function restoreQueuedDraft(');
const restoreEnd = source.indexOf('\n  function queueNextTurn(', restoreStart);
assert.ok(restoreStart >= 0 && restoreEnd > restoreStart, 'restore boundaries must be present');
const restoreHandler = source.slice(restoreStart, restoreEnd);
const clearStart = source.indexOf('  function clearQueuedDraft(');
const clearEnd = source.indexOf('\n  function restoreQueuedDraft(', clearStart);
assert.ok(clearStart >= 0 && clearEnd > clearStart, 'clear boundaries must be present');
const clearHandler = source.slice(clearStart, clearEnd);

test('attachment envelope source binds decoded bytes and preserves exact custody fields', () => {
  assert.match(source, /schema_version:\s*1/);
  assert.match(source, /attachment_id:\s*sha256/);
  assert.match(source, /size:\s*bytes\.length/);
  assert.match(source, /operation_token:\s*operationToken/);
  assert.match(source, /uploaded\.attachment_id\s*!==\s*envelope\.attachment_id/);
  assert.match(source, /uploaded\.sha256\s*!==\s*envelope\.sha256/);
  assert.match(source, /uploaded\.size\s*!==\s*envelope\.size/);
});

test('attachment queue custody does not auto-upload or auto-submit uncertain rows', () => {
  assert.match(source, /if \(item\.delivery_uncertain === true\)/);
  assert.match(source, /已暂停自动重发/);
  assert.match(source, /const upload = queueItem\s*\n\s*\? \{ refs: \[\], attachments: savedAttachments \}/);
  assert.match(source, /gw\.request\('attachment\.preflight'/);
  assert.match(source, /if \(queueItem && hasAttachmentSubmission && !text\)/);
  assert.match(source, /if \(!sid \|\| \(!exactText && \(!Array\.isArray\(attachments\) \|\| !attachments\.length\)\)\) return null;/);
  assert.match(source, /const hasAttachmentSubmission = files\.length > 0 \|\| savedAttachments\.length > 0/);
});

function fixture(result, overrides = {}) {
  const calls = { bind: [], cancel: [], reconcile: [], messages: [], errors: [], running: [], requests: [], drafts: [], draftClears: [], uncertain: [], journalOwners: [], sequence: [], registration: null };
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
      if (method === 'session.draft.save') {
        calls.sequence.push('draft');
        calls.drafts.push(params);
        return { ok: true };
      }
      calls.sequence.push(method);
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
    persistQueuedDraft: async (sessionId, item) => {
      calls.sequence.push('draft');
      calls.drafts.push(Object.assign({ session_id: sessionId }, item || { text: '', files: [], goal_continuation_id: '', operation_token: '' }));
      return true;
    },
    clearQueuedDraft: async (sessionId, operationToken) => {
      if (typeof bridge.clearQueuedDraft === 'function') {
        return bridge.clearQueuedDraft(sessionId, operationToken);
      }
      calls.draftClears.push({ session_id: sessionId, operation_token: operationToken });
      return { cleared: true, cleanup_verified: true };
    },
    autosize() {}, renderAttachments() {},
    addUser() { return { remove() {} }; },
    toast() {}, updateSendButton() {},
    sessionOpenGeneration: 0,
    openSession: async () => true,
    recoverSessionFromStream() {},
    adoptJournalOwner(payload) { calls.journalOwners.push(payload); },
    showUncertainSubmission() {},
    queueUncertainSubmission(...args) {
      calls.uncertain.push(args);
      const [sessionId, text, goalContinuationId, operationToken, submittedText, attachments] = args;
      const item = {
        session_id: sessionId,
        text,
        submitted_text: submittedText || text,
        goal_continuation_id: goalContinuationId || '',
        operation_token: operationToken,
        attachments: Array.isArray(attachments) ? attachments : [],
        delivery_uncertain: true,
      };
      context.chat.queuedMessages.push(item);
      return item;
    },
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
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-nonce-test', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  const accepted = await f.run();
  assert.equal(accepted, true, 'an admitted handoff must report success to queue draining');
  assert.deepEqual(f.calls.bind, [['local-job', 'new-stream', 'run-1', 'mirror-1', 'generation-1']]);
  assert.deepEqual(f.calls.cancel, []);
  assert.deepEqual(f.calls.errors, []);
  assert.equal(f.calls.drafts[0].operation_token, 'ui-nonce-test');
  assert.deepEqual(f.calls.draftClears, [{ session_id: 'session-owner', operation_token: 'ui-nonce-test' }]);
});

test('whitespace-only stream identity preserves custody and cannot bind', async () => {
  const f = fixture({ status: 'streaming', stream_id: '   ', operation_token: 'ui-nonce-test', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.chat.streamId = 'existing-stream';
  f.context.chat.retiredStreamId = '   ';
  f.context.chat.retiredStreamIds = new Set(['   ']);
  f.context.chat.streamFenceGenerations = new Map([['   ', 7]]);
  await f.run();
  assert.deepEqual(f.calls.bind, []);
  assert.deepEqual(f.calls.draftClears, []);
  assert.deepEqual(f.calls.cancel, []);
  assert.equal(f.context.chat.streamId, 'existing-stream');
  assert.equal(f.context.chat.retiredStreamId, '   ');
  assert.deepEqual([...f.context.chat.retiredStreamIds], ['   ']);
  assert.deepEqual([...f.context.chat.streamFenceGenerations], [['   ', 7]]);
  assert.ok(f.context.chat.queuedMessages.some(item => item.delivery_uncertain === true));
});

test('accepted response without the exact admission token preserves uncertain queue custody', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.chat.streamId = 'existing-stream';
  f.context.chat.retiredStreamId = 'new-stream';
  f.context.chat.retiredStreamIds = new Set(['new-stream']);
  f.context.chat.streamFenceGenerations = new Map([['new-stream', 7]]);
  await f.run();
  assert.equal(f.calls.uncertain.length, 1);
  assert.equal(f.calls.uncertain[0][0], 'session-owner');
  assert.deepEqual(f.calls.cancel, []);
  assert.equal(f.context.chat.streamId, 'existing-stream');
  assert.equal(f.context.chat.retiredStreamId, 'new-stream');
  assert.deepEqual([...f.context.chat.retiredStreamIds], ['new-stream']);
  assert.deepEqual([...f.context.chat.streamFenceGenerations], [['new-stream', 7]]);
  assert.deepEqual(f.calls.journalOwners, []);
  assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
});

test('draft cleanup uncertainty keeps the bound handoff in custody without cancelling it', async () => {
  const item = {
    session_id: 'session-owner',
    text: 'this submission',
    submitted_text: 'this submission',
    goal_continuation_id: 'goal-1',
    operation_token: 'ui-nonce-test',
    delivery_uncertain: false,
  };
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-nonce-test', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' }, {
    clearQueuedDraft: async () => { throw new Error('cleanup unavailable'); },
  });
  f.context.chat.queuedMessages.push(item);
  await f.run({ queueItem: item, goal_continuation_id: 'goal-1' });
  assert.equal(item.delivery_uncertain, true);
  assert.equal(item.draft_cleanup_unconfirmed, true);
  assert.deepEqual(f.calls.cancel, []);
  assert.ok(f.calls.messages.some(text => text.includes('草稿清理结果尚未确认')));
});

test('a streaming response with only stream_id keeps custody until run_id recovery', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream' });
  await f.run();
  assert.deepEqual(f.calls.bind, []);
  assert.deepEqual(f.calls.cancel, []);
  assert.deepEqual(f.calls.errors, []);
  assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
});

test('an admitted streaming response without stream_id keeps immediate custody', async () => {
  const f = fixture({ status: 'streaming', operation_token: 'ui-nonce-test', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run();
  assert.deepEqual(f.calls.bind, []);
  assert.deepEqual(f.calls.cancel, []);
  assert.equal(f.calls.uncertain.length, 1);
  assert.equal(f.calls.uncertain[0][3], 'ui-nonce-test');
  assert.ok(f.context.chat.queuedMessages.some(item => item.delivery_uncertain === true));
});

test('goal continuation and idempotent registration token survive native handoff', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-nonce-test', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run({goal_continuation_id: 'goal-1'});
  assert.equal(f.calls.registration.goalContinuationId, 'goal-1');
  assert.match(f.calls.registration.operationToken, /^ui-/);
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(submit[1].goal_continuation_id, 'goal-1');
  assert.equal(f.calls.drafts[0].operation_token, f.calls.registration.operationToken);
});

test('ordinary turns explicitly clear a server-side pending continuation', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-nonce-test', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run();
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(submit[1].goal_continuation_id, '');
});

for (const status of ['queued', 'steered', 'redirected']) {
  test(`${status} preserves durable custody without claiming an unrelated active stream`, async () => {
    const f = fixture({ status, stream_id: 'unrelated-active-stream', operation_token: 'ui-nonce-test' });
    await f.run();
    assert.deepEqual(f.calls.bind, []);
    assert.deepEqual(f.calls.cancel, []);
    assert.deepEqual(f.calls.errors, []);
    assert.deepEqual(f.calls.running, [true]);
    assert.equal(f.calls.requests.length, 1, 'no cancellation of an unknown remote stream');
    assert.ok(f.context.chat.queuedMessages.some(item => item.delivery_uncertain === true));
  });
}

test('non-native admission persists its exact operation token before prompt delivery', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'web-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.bridge = null;
  await f.run();
  const draftIndex = f.calls.sequence.indexOf('draft');
  const promptIndex = f.calls.sequence.indexOf('prompt.submit');
  assert.ok(draftIndex >= 0 && draftIndex < promptIndex);
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(f.calls.drafts[draftIndex].operation_token, submit[1].operation_token);
});

test('non-native admission generates its token before the first draft save', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'web-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.newOperationNonce = () => 'generated-before-save';
  f.context.bridge = null;
  await f.run();
  assert.equal(f.calls.drafts[0].operation_token, 'ui-generated-before-save');
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(submit[1].operation_token, 'ui-generated-before-save');
});

test('non-native admitted response clears the exact persisted draft', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'web-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.bridge = null;
  const accepted = await f.run();
  assert.equal(accepted, true, 'confirmed non-native admission must report success to queue draining');
  assert.deepEqual(f.calls.draftClears, [{
    session_id: 'session-owner', operation_token: 'ui-nonce-test',
  }]);
});

test('non-native cleanup failure keeps the exact token and blocks automatic redelivery', async () => {
  // A queue row persisted by an older build has no operation token; normalizeQueuedMessage
  // keeps it empty. The admitted token must still be written back so the custody marker
  // matches this row instead of forking a second one.
  const item = {
    session_id: 'session-owner',
    text: 'this submission',
    goal_continuation_id: '',
    operation_token: '',
    delivery_uncertain: false,
  };
  const f = fixture({ status: 'streaming', stream_id: 'web-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' }, {
    clearQueuedDraft: async () => { throw new Error('cleanup unavailable'); },
  });
  f.context.bridge = null;
  f.context.chat.queuedMessages.push(item);
  f.context.queueUncertainSubmission = (sessionId, text, goalContinuationId, operationToken, submittedText) => {
    // Production custody lookup: exact operation token, never text alone.
    let row = f.context.chat.queuedMessages.find(entry => entry.operation_token === operationToken);
    if (!row) {
      row = {
        session_id: sessionId,
        text,
        submitted_text: submittedText || text,
        goal_continuation_id: goalContinuationId || '',
        operation_token: operationToken,
        delivery_uncertain: true,
      };
      f.context.chat.queuedMessages.push(row);
      return row;
    }
    row.delivery_uncertain = true;
    return row;
  };
  const accepted = await f.run({ queueItem: item });
  const submitted = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(accepted, false, 'unverified draft cleanup must not report success to queue draining');
  assert.equal(f.context.chat.queuedMessages.length, 1, 'custody must not fork into a second queue row');
  assert.equal(item.operation_token, submitted[1].operation_token,
    'the queued row must carry the exact token the prompt was admitted with');
  assert.equal(item.delivery_uncertain, true, 'cleanup failure must block automatic redelivery');
});

test('non-native uncertain admission preserves exact draft custody', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'web-stream', operation_token: 'ui-nonce-test',
    delivery_uncertain: true, run_id: 'run-1', mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.bridge = null;
  await f.run();
  assert.deepEqual(f.calls.draftClears, []);
  assert.equal(f.calls.uncertain.length, 1);
  assert.equal(f.calls.uncertain[0][3], 'ui-nonce-test');
  assert.ok(f.context.chat.queuedMessages.some(item => item.delivery_uncertain === true));
});

test('admitted native bind failure preserves uncertain custody without cancelling locally', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-nonce-test',
    run_id: 'run-1', mirror_token: 'mirror-1', execution_generation: 'generation-1' }, {
    bindAgentJob() { return false; },
  });
  await f.run();
  assert.deepEqual(f.calls.cancel, []);
  assert.equal(f.calls.uncertain.length, 1);
  assert.equal(f.calls.uncertain[0][3], 'ui-nonce-test');
});

test('restored operation-token draft is uncertain and cannot auto-drain', () => {
  const restored = {chat: {queuedMessages: []}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: 'this submission', goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test',
  }}, 'session-owner');
  assert.equal(restored.chat.queuedMessages.length, 1);
  assert.equal(restored.chat.queuedMessages[0].delivery_uncertain, true);
});

test('restoring an attachment-only draft retains its exact envelope in uncertain custody', () => {
  const envelope = {
    schema_version: 1,
    attachment_id: '2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824',
    session_id: 'session-owner', operation_token: 'ui-attachment',
    filename: 'hello.txt', mime: 'text/plain', size: 5,
    sha256: '2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824',
  };
  const restored = {chat: {queuedMessages: []}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: '', goal_continuation_id: '', operation_token: 'ui-attachment', files: [envelope],
  }}, 'session-owner');
  assert.equal(restored.chat.queuedMessages.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(restored.chat.queuedMessages[0].attachments)), [envelope]);
  assert.equal(restored.chat.queuedMessages[0].delivery_uncertain, true);
});

test('explicit retry of an attachment-only row keeps its envelope for admission', async () => {
  const envelope = {
    schema_version: 1,
    attachment_id: '2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824',
    session_id: 'session-owner', operation_token: 'ui-attachment',
    filename: 'hello.txt', mime: 'text/plain', size: 5,
    sha256: '2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824',
  };
  const item = {
    session_id: 'session-owner', text: '', submitted_text: '', attachments: [envelope],
    goal_continuation_id: '', operation_token: 'ui-attachment', delivery_uncertain: false,
  };
  const f = fixture({status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-attachment',
    run_id: 'run-1', mirror_token: 'mirror-1', execution_generation: 'generation-1'});
  f.context.bridge = null;
  const accepted = await f.run({queueItem: item});
  assert.equal(accepted, true);
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.deepEqual(JSON.parse(JSON.stringify(submit[1].attachments)), [envelope]);
});

test('restoring a token-matched draft never forks custody when the draft text differs', () => {
  const row = {
    session_id: 'session-owner', text: 'this submission', submitted_text: 'this submission',
    goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test', delivery_uncertain: false,
  };
  const restored = {chat: {queuedMessages: [row]}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: 'this submission\n\n[file: report.pdf]',
    goal_continuation_id: 'goal-1',
    operation_token: 'ui-nonce-test',
    files: [{ref_text: 'file: report.pdf'}],
  }}, 'session-owner');
  assert.equal(restored.chat.queuedMessages.length, 1, 'one admitted operation keeps one custody row');
  assert.equal(row.delivery_uncertain, true, 'a surviving server draft blocks automatic redelivery');
  assert.equal(row.submitted_text, 'this submission\n\n[file: report.pdf]');
});

test('a restored token draft marks a matching local row uncertain instead of draining it', () => {
  const row = {
    session_id: 'session-owner', text: 'this submission', submitted_text: 'this submission',
    goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test', delivery_uncertain: false,
  };
  const restored = {chat: {queuedMessages: [row]}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: 'this submission', goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test',
  }}, 'session-owner');
  assert.equal(restored.chat.queuedMessages.length, 1);
  assert.equal(row.delivery_uncertain, true, 'an exact token match must not leave the row drain-eligible');
});

test('a token match survives a stale local session id without forking custody', () => {
  const row = {
    session_id: 'session-stale', text: 'this submission', submitted_text: 'this submission',
    goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test', delivery_uncertain: false,
  };
  const restored = {chat: {queuedMessages: [row]}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: 'this submission', goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test',
  }}, 'session-owner');
  assert.equal(restored.chat.queuedMessages.length, 1);
  assert.equal(row.session_id, 'session-owner');
  assert.equal(row.delivery_uncertain, true);
});

test('restoring a draft never relabels a row that carries a different token', () => {
  const other = {
    session_id: 'session-owner', text: 'this submission', submitted_text: 'this submission',
    goal_continuation_id: 'goal-1', operation_token: 'ui-other-operation', delivery_uncertain: false,
  };
  const restored = {chat: {queuedMessages: [other]}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: 'this submission', goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test',
  }}, 'session-owner');
  assert.equal(other.operation_token, 'ui-other-operation', 'another operation keeps its own token');
  assert.equal(restored.chat.queuedMessages.length, 2, 'the restored operation gets its own custody row');
  const restoredRow = restored.chat.queuedMessages[1];
  assert.equal(restoredRow.operation_token, 'ui-nonce-test');
  assert.equal(restoredRow.delivery_uncertain, true);
});

test('restoring a tokenless same-text row keeps it separate from the server token', () => {
  const legacy = {
    session_id: 'session-owner', text: 'this submission', submitted_text: 'this submission',
    goal_continuation_id: 'goal-1', operation_token: '', delivery_uncertain: false,
  };
  const restored = {chat: {queuedMessages: [legacy]}, saveQueuedMessages() {}, addSystem() {}};
  vm.createContext(restored);
  vm.runInContext(restoreHandler + '\nthis.restore = restoreQueuedDraft;', restored);
  restored.restore({composer_draft: {
    text: 'this submission', goal_continuation_id: 'goal-1', operation_token: 'ui-nonce-test',
  }}, 'session-owner');
  assert.equal(restored.chat.queuedMessages.length, 2);
  assert.equal(legacy.operation_token, '');
  assert.equal(legacy.delivery_uncertain, true);
  assert.equal(restored.chat.queuedMessages[1].operation_token, 'ui-nonce-test');
  assert.equal(restored.chat.queuedMessages[1].delivery_uncertain, true);
});

test('clearQueuedDraft rejects a resolved but unverified RPC result', async () => {
  const ctx = {
    queuedDraftSaves: new Map(),
    gw: {open: true, request: async () => ({cleared: false})},
  };
  vm.createContext(ctx);
  vm.runInContext(clearHandler + '\nthis.clear = clearQueuedDraft;', ctx);
  await assert.rejects(ctx.clear('session-owner', 'ui-nonce-test', true), /尚未确认/);
});

test('clearQueuedDraft requires explicit verified fields before cleanup success', async () => {
  const ctx = {
    queuedDraftSaves: new Map(),
    gw: {open: true, request: async () => ({cleared: true, cleanup_verified: true})},
  };
  vm.createContext(ctx);
  vm.runInContext(clearHandler + '\nthis.clear = clearQueuedDraft;', ctx);
  const result = await ctx.clear('session-owner', 'ui-nonce-test', true);
  assert.deepEqual(result, {cleared: true, cleanup_verified: true});
});

test('accepted steer without the exact operation token preserves local custody', async () => {
  const f = fixture({ status: 'steered', stream_id: 'active-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run();
  const submit = f.calls.requests.find(([method]) => method === 'prompt.submit');
  assert.equal(submit[1].operation_token, f.calls.registration.operationToken);
  assert.deepEqual(f.calls.bind, []);
  assert.deepEqual(f.calls.cancel, []);
  assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
});

test('accepted start without the exact operation token cannot bind a later identical turn', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'active-stream', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  await f.run();
  assert.deepEqual(f.calls.bind, []);
  assert.deepEqual(f.calls.cancel, []);
  assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
});

for (const extra of [{}, { stream_id: null }, { stream_id: '' }, { stream_id: 42 },
  { stream_id: 'old-stream', delivery_uncertain: true }, { stream_id: 'old-stream', recovered: true }]) {
  test(`missing, malformed or uncertain correlation fails closed: ${JSON.stringify(extra)}`, async () => {
    const f = fixture({ status: 'streaming', operation_token: 'ui-nonce-test', ...extra });
    await f.run();
    const uncertain = true;
    assert.deepEqual(f.calls.bind, []);
    assert.deepEqual(f.calls.cancel, uncertain ? [] : ['local-job']);
    assert.deepEqual(f.calls.errors, [], 'an admitted message must not be reported as rejected');
    assert.deepEqual(f.calls.running, [true]);
    assert.ok(f.calls.messages.some(text => text.includes('关联结果尚未确认')));
    assert.ok(f.context.chat.queuedMessages.some(item => item.delivery_uncertain === true));
  });
}

test('uncertain native binding after admission does not cancel an already admitted remote turn', async () => {
  const f = fixture({ status: 'streaming', stream_id: 'new-stream', operation_token: 'ui-nonce-test', run_id: 'run-1',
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

test('admitted response without a stream clears the exact draft and does not cancel local tracking', async () => {
  const f = fixture({ status: 'streaming', operation_token: 'ui-nonce-test' });
  f.context.bridge = null;
  await f.run();
  assert.deepEqual(f.calls.cancel, []);
  assert.deepEqual(f.calls.draftClears, [{
    session_id: 'session-owner', operation_token: 'ui-nonce-test',
  }]);
});

test('admitted uncertain response without a stream preserves exact draft custody', async () => {
  const f = fixture({ status: 'streaming', delivery_uncertain: true, operation_token: 'ui-nonce-test' });
  f.context.bridge = null;
  await f.run();
  assert.deepEqual(f.calls.cancel, []);
  assert.deepEqual(f.calls.draftClears, []);
  assert.equal(f.calls.uncertain.length, 1);
  assert.equal(f.calls.uncertain[0][3], 'ui-nonce-test');
  assert.ok(f.context.chat.queuedMessages.some(item => item.delivery_uncertain === true));
});

test('an uncertain admission keeps a legacy tokenless row as its own custody', async () => {
  const legacy = {
    session_id: 'session-owner', text: 'this submission', submitted_text: 'this submission',
    attachments: [{ref_text: 'file: legacy.pdf'}], goal_continuation_id: '',
    operation_token: '', delivery_uncertain: false,
  };
  const f = fixture({ status: 'streaming', stream_id: 'web-stream', delivery_uncertain: true,
    run_id: 'run-1', mirror_token: 'mirror-1', execution_generation: 'generation-1' });
  f.context.bridge = null;
  f.context.chat.queuedMessages.push(legacy);
  f.context.queueUncertainSubmission = (sessionId, text, goalContinuationId, operationToken, submittedText) => {
    const token = String(operationToken || '').trim();
    let row = f.context.chat.queuedMessages.find(entry => entry.operation_token === token);
    f.context.chat.queuedMessages.forEach(entry => {
      if (entry.session_id === sessionId && !entry.operation_token && entry.text === String(text || '').trim()
          && entry.goal_continuation_id === String(goalContinuationId || '').trim()) {
        entry.delivery_uncertain = true;
      }
    });
    if (!row) {
      row = {
        session_id: sessionId, text, submitted_text: submittedText || text,
        attachments: [], goal_continuation_id: goalContinuationId || '',
        operation_token: token, delivery_uncertain: true,
      };
      f.context.chat.queuedMessages.push(row);
      return row;
    }
    row.delivery_uncertain = true;
    return row;
  };
  await f.run();
  assert.equal(f.context.chat.queuedMessages.length, 2, 'each operation keeps its own custody row');
  assert.equal(legacy.operation_token, '', 'the legacy row is never relabelled');
  assert.deepEqual(legacy.attachments, [{ref_text: 'file: legacy.pdf'}], 'legacy attachments are preserved');
  assert.equal(legacy.delivery_uncertain, true, 'the legacy row can no longer auto-drain');
  const added = f.context.chat.queuedMessages[1];
  assert.equal(added.operation_token, 'ui-nonce-test');
  assert.equal(added.delivery_uncertain, true);
});
